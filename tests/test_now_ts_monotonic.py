"""Regression tests for coarse-clock supersession and closure timestamp advancement."""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from engraphis.core import engine as core_engine
from engraphis.core import store as core_store
from engraphis.core.engine import FactSpec, MemoryEngine
from engraphis.core.interfaces import MemoryType, Scope, SearchFilter
from engraphis.core.mutations import memory_version

_T0 = 2000.0
_TICK = 0.015625


class _SteppedClock:
    """Deterministic coarse wall clock: frozen at ``_T0`` and advancing one OS tick every
    ``sleeps_per_tick`` calls to ``time.sleep`` (each sleep also advances ``time.monotonic``)."""

    def __init__(self, sleeps_per_tick: int) -> None:
        self.sleeps_per_tick = sleeps_per_tick
        self.sleeps: list = []
        self.mono = 0.0
        self.sleep_in_transaction: list = []
        self.conn = None

    def now(self) -> float:
        return _T0 + _TICK * (len(self.sleeps) // self.sleeps_per_tick)

    def sleep(self, dt: float) -> None:
        self.sleeps.append(dt)
        self.mono += dt
        if self.conn is not None:
            self.sleep_in_transaction.append(bool(self.conn.in_transaction))


@pytest.fixture
def stepped_clock(monkeypatch):
    """Factory installing the stepped coarse clock for the store, the engine and ``time``."""

    def install(sleeps_per_tick: int = 2, conn=None) -> _SteppedClock:
        clock = _SteppedClock(sleeps_per_tick)
        clock.conn = conn
        now = clock.now  # one stable object: the seam checks `now_ts is _DEFAULT_NOW_TS`
        monkeypatch.setattr(core_store, "now_ts", now)
        monkeypatch.setattr(core_store, "_DEFAULT_NOW_TS", now, raising=False)
        monkeypatch.setattr(core_engine, "now_ts", now)
        monkeypatch.setattr(time, "monotonic", lambda: clock.mono)
        monkeypatch.setattr(time, "sleep", clock.sleep)
        return clock

    return install


def test_next_wall_ts_after_advances_past_current_tick_without_exceeding_wall_clock():
    floor = core_store.now_ts()
    ts = core_store.next_wall_ts_after(floor)
    assert ts > floor
    assert ts <= time.time()


def test_next_wall_ts_after_wait_loop_advances_deterministically(monkeypatch):
    """Deterministically exercise the poll/sleep loop on every OS (including Linux/macOS)."""
    ticks = iter([1000.0, 1000.0, 1000.0, 1000.015625])
    mono = iter([0.0, 0.001, 0.002, 0.003])
    sleeps: list[float] = []

    def _fake_now() -> float:
        return next(ticks)

    monkeypatch.setattr(core_store, "now_ts", _fake_now)
    monkeypatch.setattr(core_store, "_DEFAULT_NOW_TS", _fake_now)
    monkeypatch.setattr(time, "monotonic", lambda: next(mono))
    monkeypatch.setattr(time, "sleep", sleeps.append)

    result = core_store.next_wall_ts_after(1000.0, max_wait_s=0.05)
    assert result == 1000.015625
    assert sleeps == [0.001, 0.001, 0.001]


def test_next_wall_ts_after_respects_max_wait_deadline_and_final_recheck(monkeypatch):
    """Bounded deadline terminates sleep loop and performs a final now_ts() check."""
    calls = 0

    def _stalled_now() -> float:
        nonlocal calls
        calls += 1
        return 1000.0

    mono_val = {"t": 0.0}
    sleeps: list[float] = []

    def _fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        mono_val["t"] += 0.02

    monkeypatch.setattr(core_store, "now_ts", _stalled_now)
    monkeypatch.setattr(core_store, "_DEFAULT_NOW_TS", _stalled_now)
    monkeypatch.setattr(time, "monotonic", lambda: mono_val["t"])
    monkeypatch.setattr(time, "sleep", _fake_sleep)

    result = core_store.next_wall_ts_after(1000.0, max_wait_s=0.05)
    assert result == 1000.0
    assert len(sleeps) == 3
    assert calls == 4


def test_next_wall_ts_after_rejects_nonfinite_and_handles_midloop_ntp_step(monkeypatch):
    for bad_floor in (float("nan"), float("inf"), float("-inf"), True, None):
        with pytest.raises(ValueError):
            core_store.next_wall_ts_after(bad_floor)  # type: ignore[arg-type]
    for bad_wait in (float("nan"), float("inf"), -0.1, True):
        with pytest.raises(ValueError):
            core_store.next_wall_ts_after(1000.0, max_wait_s=bad_wait)  # type: ignore[arg-type]

    # Mid-loop backward NTP step exits immediately instead of spinning to deadline.
    ticks = iter([1000.0, 990.0])
    mono = iter([0.0, 0.001, 0.002])
    sleeps: list[float] = []

    def _stepping_now() -> float:
        return next(ticks)

    monkeypatch.setattr(core_store, "now_ts", _stepping_now)
    monkeypatch.setattr(core_store, "_DEFAULT_NOW_TS", _stepping_now)
    monkeypatch.setattr(time, "monotonic", lambda: next(mono))
    monkeypatch.setattr(time, "sleep", sleeps.append)

    res = core_store.next_wall_ts_after(1000.0, max_wait_s=0.05)
    assert res == 990.0
    assert sleeps == [0.001]


def test_next_wall_ts_after_does_not_sleep_for_past_future_or_mocked_clocks(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)

    # Past floor returns immediately.
    now = core_store.now_ts()
    assert core_store.next_wall_ts_after(now - 5.0) >= now
    assert sleeps == []

    # Future floor beyond max_wait_s returns immediately so callers fail closed.
    future = now + 60.0
    assert core_store.next_wall_ts_after(future) < future
    assert sleeps == []

    # Monkeypatched time.time returns verbatim without sleeping.
    frozen = 1_700_000_000.0
    monkeypatch.setattr(time, "time", lambda: frozen)
    assert core_store.next_wall_ts_after(frozen) == frozen
    assert sleeps == []


def test_next_wall_ts_after_respects_monkeypatched_store_now_ts(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(core_store, "now_ts", lambda: 500.0)
    assert core_store.next_wall_ts_after(500.0) == 500.0
    assert sleeps == []


def test_rapid_superseding_writes_align_creation_timestamps_and_as_of_recall():
    eng = MemoryEngine.create(":memory:", embed_model="")
    try:
        wid = eng.store.get_or_create_workspace("acme")
        rid = eng.store.get_or_create_repo(wid, "api")
        first = eng.remember_with_resolution(
            "Auth tokens use JWT signing.",
            workspace_id=wid,
            repo_id=rid,
            scope=Scope.REPO,
            mtype=MemoryType.SEMANTIC,
            subject_key="auth.token_format",
            claim_kind="decision",
        )
        second = eng.remember_with_resolution(
            "Auth tokens migrated from JWT to PASETO v4.",
            workspace_id=wid,
            repo_id=rid,
            scope=Scope.REPO,
            mtype=MemoryType.SEMANTIC,
            subject_key="auth.token_format",
            claim_kind="decision",
        )
        after = time.time()
        assert second["op"] == "invalidate"
        old_rec = eng.store.get_memory(first["id"])
        new_rec = eng.store.get_memory(second["id"])
        assert old_rec is not None and new_rec is not None
        assert old_rec.valid_to is not None
        assert old_rec.valid_from is not None
        assert new_rec.valid_from is not None
        assert new_rec.ingested_at is not None
        assert new_rec.last_access is not None
        assert old_rec.valid_to > old_rec.valid_from
        assert old_rec.valid_to == new_rec.valid_from
        # Single-instant creation invariant: as_of=new_rec.valid_from must see new_rec.
        assert new_rec.valid_from == new_rec.ingested_at == new_rec.last_access
        assert new_rec.valid_from <= after

        current_hits = eng.recall(
            "auth token format",
            workspace_id=wid,
            repo_id=rid,
        )
        assert [c["id"] for c in current_hits.chunks] == [second["id"]]

        exact_anchor_hits = eng.recall(
            "auth token format",
            workspace_id=wid,
            repo_id=rid,
            valid_at=new_rec.valid_from,
            known_at=new_rec.valid_from,
        )
        assert second["id"] in [c["id"] for c in exact_anchor_hits.chunks]

        # Explicit valid_from colliding with predecessor still fails closed.
        with pytest.raises(ValueError, match="valid_to cannot predate valid_from"):
            eng.remember_with_resolution(
                "Auth tokens switched to opaque tokens.",
                workspace_id=wid,
                repo_id=rid,
                scope=Scope.REPO,
                mtype=MemoryType.SEMANTIC,
                subject_key="auth.token_format",
                claim_kind="decision",
                valid_from=new_rec.valid_from,
            )
    finally:
        eng.close()


def test_frozen_store_now_ts_fails_closed_end_to_end(monkeypatch):
    eng = MemoryEngine.create(":memory:", embed_model="")
    try:
        wid = eng.store.get_or_create_workspace("acme")
        rid = eng.store.get_or_create_repo(wid, "api")

        sleeps: list[float] = []
        monkeypatch.setattr(time, "sleep", sleeps.append)
        monkeypatch.setattr(core_store, "now_ts", lambda: 500.0)
        eng.remember_with_resolution(
            "Cache backend is memcached.",
            workspace_id=wid,
            repo_id=rid,
            scope=Scope.REPO,
            mtype=MemoryType.SEMANTIC,
            subject_key="cache.backend",
            claim_kind="decision",
        )
        with pytest.raises(ValueError, match="valid_to cannot predate valid_from"):
            eng.remember_with_resolution(
                "Cache backend is redis.",
                workspace_id=wid,
                repo_id=rid,
                scope=Scope.REPO,
                mtype=MemoryType.SEMANTIC,
                subject_key="cache.backend",
                claim_kind="decision",
            )
        assert sleeps == []
    finally:
        eng.close()


def test_remember_many_and_governance_closures_never_persist_empty_intervals():
    eng = MemoryEngine.create(":memory:", embed_model="")
    try:
        wid = eng.store.get_or_create_workspace("acme")
        rid = eng.store.get_or_create_repo(wid, "api")

        # Within-batch same-key supersession in remember_many().
        batch = eng.remember_many(
            [
                FactSpec(
                    content="Queue broker is RabbitMQ.",
                    mtype=MemoryType.SEMANTIC,
                    subject_key="queue.broker",
                    claim_kind="decision",
                ),
                FactSpec(
                    content="Queue broker migrated to NATS JetStream.",
                    mtype=MemoryType.SEMANTIC,
                    subject_key="queue.broker",
                    claim_kind="decision",
                ),
            ],
            workspace_id=wid,
            repo_id=rid,
            scope=Scope.REPO,
        )
        assert batch[1]["op"] == "invalidate"
        old_b = eng.store.get_memory(batch[0]["id"])
        assert old_b is not None and old_b.valid_from is not None and old_b.valid_to is not None
        assert old_b.valid_to > old_b.valid_from

        # Immediate correct() and auto close_validity(at=None) produce non-empty intervals.
        corrected = eng.correct(
            batch[1]["id"],
            "Queue broker uses NATS JetStream v2.",
            reason="version clarification",
        )
        prev_corr = eng.store.get_memory(batch[1]["id"])
        assert prev_corr is not None and prev_corr.valid_from is not None and prev_corr.valid_to is not None
        assert prev_corr.valid_to > prev_corr.valid_from

        eng.store.close_validity(corrected["id"], reason="retired")
        closed = eng.store.get_memory(corrected["id"])
        assert closed is not None and closed.valid_from is not None and closed.valid_to is not None
        assert closed.valid_to > closed.valid_from
    finally:
        eng.close()


def test_concurrent_superseding_writes_preserve_valid_non_empty_chain():
    eng = MemoryEngine.create(":memory:", embed_model="")
    try:
        wid = eng.store.get_or_create_workspace("acme")
        rid = eng.store.get_or_create_repo(wid, "api")
        eng.remember_with_resolution(
            "Timeout is 10s.",
            workspace_id=wid,
            repo_id=rid,
            scope=Scope.REPO,
            mtype=MemoryType.SEMANTIC,
            subject_key="http.timeout",
            claim_kind="config",
        )

        def _write(i: int) -> dict:
            return eng.remember_with_resolution(
                f"Timeout is {20 + i}s.",
                workspace_id=wid,
                repo_id=rid,
                scope=Scope.REPO,
                mtype=MemoryType.SEMANTIC,
                subject_key="http.timeout",
                claim_kind="config",
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_write, range(6)))

        assert len(results) == 6
        rows = eng.store.conn.execute(
            "SELECT valid_from, valid_to FROM memories WHERE workspace_id=? AND subject_key=?",
            (wid, "http.timeout"),
        ).fetchall()
        live = [r for r in rows if r["valid_to"] is None]
        closed = [r for r in rows if r["valid_to"] is not None]
        assert len(live) == 1
        assert len(closed) == 6
        assert all(r["valid_to"] > r["valid_from"] for r in closed)
    finally:
        eng.close()


def test_promote_merge_explicit_close_and_stepped_clock_wiring(
    monkeypatch, tmp_path, stepped_clock
):
    """Covers promote/merge/retire/explicit close_validity and stepped coarse clock on every OS."""
    eng = MemoryEngine.create(str(tmp_path / "clock.db"), embed_model="")
    try:
        wid = eng.store.get_or_create_workspace("acme")
        rid = eng.store.get_or_create_repo(wid, "api")
        sid = eng.store.start_session(wid, repo_id=rid)

        # Promote from session -> repo never persists empty interval.
        s_mem = eng.remember_with_resolution(
            "Session discovery: retry jitter uses full jitter.",
            workspace_id=wid, repo_id=rid, session_id=sid,
            scope=Scope.SESSION, mtype=MemoryType.SEMANTIC,
        )
        promoted = eng.promote(s_mem["id"], Scope.REPO, reason="durable team rule")
        s_old = eng.store.get_memory(s_mem["id"])
        assert s_old is not None and s_old.valid_to is not None and s_old.valid_from is not None
        assert s_old.valid_to > s_old.valid_from

        # Merge two repo memories -> non-empty closures + aligned ingested_at == valid_from.
        m2 = eng.remember_with_resolution(
            "Retry cap is 3 attempts with exponential backoff.",
            workspace_id=wid, repo_id=rid, scope=Scope.REPO, mtype=MemoryType.SEMANTIC,
        )
        merged = eng.merge(
            [promoted["id"], m2["id"]],
            "Retry policy: 3 attempts with full-jitter exponential backoff.",
            reason="combine retry policy",
        )
        for src_id in (promoted["id"], m2["id"]):
            src = eng.store.get_memory(src_id)
            assert src is not None and src.valid_to is not None and src.valid_from is not None
            assert src.valid_to > src.valid_from
        merged_rec = eng.store.get_memory(merged["id"])
        assert merged_rec is not None and merged_rec.valid_from == merged_rec.ingested_at

        # Explicit close_validity(at=valid_from) preserves explicit caller timestamp without sleeping.
        sleeps: list[float] = []
        monkeypatch.setattr(time, "sleep", sleeps.append)
        eng.store.close_validity(merged["id"], at=merged_rec.valid_from, reason="explicit pin")
        assert sleeps == []
        explicit_closed = eng.store.get_memory(merged["id"])
        assert explicit_closed is not None and explicit_closed.valid_to == merged_rec.valid_from

        # Deterministic stepped coarse clock proves supersession wiring on Linux/macOS too.
        step_sleeps = stepped_clock(sleeps_per_tick=2).sleeps

        first = eng.remember_with_resolution(
            "Primary queue is SQS.",
            workspace_id=wid, repo_id=rid, scope=Scope.REPO,
            mtype=MemoryType.SEMANTIC, subject_key="msg.queue", claim_kind="decision",
        )
        second = eng.remember_with_resolution(
            "Primary queue migrated to Kafka.",
            workspace_id=wid, repo_id=rid, scope=Scope.REPO,
            mtype=MemoryType.SEMANTIC, subject_key="msg.queue", claim_kind="decision",
        )
        assert second["op"] == "invalidate"
        assert len(step_sleeps) >= 2
        old_q = eng.store.get_memory(first["id"])
        new_q = eng.store.get_memory(second["id"])
        assert old_q is not None and new_q is not None
        assert old_q.valid_from == 2000.0
        assert old_q.valid_to == 2000.015625
        assert old_q.valid_to_recorded_at == new_q.ingested_at == new_q.valid_from == 2000.015625

        # Auto close_validity(at=None) propagates exact at_ts to invalidated graph edges.
        edge_calls = {"n": 0}

        def _advancing_now() -> float:
            edge_calls["n"] += 1
            return 3000.0 + edge_calls["n"] * 0.5

        monkeypatch.setattr(core_store, "now_ts", _advancing_now)
        monkeypatch.setattr(core_store, "_DEFAULT_NOW_TS", _advancing_now)
        e_mem = eng.remember_with_resolution(
            "Billing service depends on Stripe.",
            workspace_id=wid, repo_id=rid, scope=Scope.REPO,
            mtype=MemoryType.SEMANTIC,
        )
        from engraphis.core.interfaces import Edge, Node

        eng.store.upsert_entity(Node(id="ent_billing", name="service:billing", ntype="service", workspace_id=wid))
        eng.store.upsert_entity(Node(id="ent_stripe", name="vendor:stripe", ntype="vendor", workspace_id=wid))
        edge_id = eng.store.upsert_edge(
            Edge(
                id="edg_billing_stripe",
                src="ent_billing",
                dst="ent_stripe",
                relation="depends_on",
                workspace_id=wid,
                valid_from=2999.0,
                provenance={"memory_id": e_mem["id"], "memory_ids": [e_mem["id"]]},
            )
        )
        eng.store.close_validity(e_mem["id"], reason="edge parity check")
        closed_mem = eng.store.get_memory(e_mem["id"])
        edge_row = eng.store.conn.execute(
            "SELECT valid_to FROM edges WHERE id=?", (edge_id,)
        ).fetchone()
        assert closed_mem is not None and closed_mem.valid_to is not None
        assert edge_row is not None and edge_row["valid_to"] == closed_mem.valid_to
    finally:
        eng.close()


# ---------------------------------------------------------------------------------------------
# Deterministic stepped-clock coverage. Every test below freezes the wall clock at ``_T0`` so
# same-tick collisions are guaranteed; without the coarse-tick wait each one either persists an
# empty ``[T, T)`` interval or fails closed.
# ---------------------------------------------------------------------------------------------

def _new_engine(tmp_path):
    eng = MemoryEngine.create(str(tmp_path / "stepped.db"), embed_model="")
    wid = eng.store.get_or_create_workspace("acme")
    rid = eng.store.get_or_create_repo(wid, "api")
    return eng, wid, rid


def _remember(eng, wid, rid, content, **kw):
    return eng.remember_with_resolution(
        content, workspace_id=wid, repo_id=rid, scope=Scope.REPO,
        mtype=MemoryType.SEMANTIC, **kw,
    )


def _assert_closed_one_tick_later(eng, memory_id):
    rec = eng.store.get_memory(memory_id)
    assert rec is not None and rec.valid_from is not None and rec.valid_to is not None
    assert rec.valid_to > rec.valid_from
    assert rec.valid_from == _T0 and rec.valid_to == _T0 + _TICK
    return rec


def test_stepped_close_validity_prewait_runs_outside_the_write_transaction(
    tmp_path, stepped_clock
):
    eng, wid, rid = _new_engine(tmp_path)
    try:
        clock = stepped_clock(sleeps_per_tick=3, conn=eng.store.conn)
        mem = _remember(eng, wid, rid, "Deploys run on Tuesdays.")
        assert eng.store.get_memory(mem["id"]).valid_from == _T0
        eng.store.close_validity(mem["id"], reason="retired")
        assert len(clock.sleeps) == 3
        # Standalone auto close waits for the next tick BEFORE taking BEGIN IMMEDIATE.
        assert clock.sleep_in_transaction == [False, False, False]
        _assert_closed_one_tick_later(eng, mem["id"])
    finally:
        eng.close()


def test_stepped_close_validity_advances_inside_an_owned_transaction(tmp_path, stepped_clock):
    eng, wid, rid = _new_engine(tmp_path)
    try:
        clock = stepped_clock(sleeps_per_tick=2, conn=eng.store.conn)
        mem = _remember(eng, wid, rid, "Backups run nightly.")
        eng.store.conn.execute("BEGIN IMMEDIATE")
        try:
            eng.store.close_validity(mem["id"], reason="retired", commit=False)
            eng.store.conn.commit()
        except BaseException:
            eng.store.conn.rollback()
            raise
        assert len(clock.sleeps) == 2
        assert all(clock.sleep_in_transaction)  # bounded wait happened inside the transaction
        rec = _assert_closed_one_tick_later(eng, mem["id"])
        assert rec.valid_to_recorded_at == rec.valid_to
    finally:
        eng.close()


def test_auto_close_never_persists_empty_interval_on_frozen_clock(tmp_path, monkeypatch):
    eng, wid, rid = _new_engine(tmp_path)
    try:
        monkeypatch.setattr(core_store, "now_ts", lambda: 500.0)
        monkeypatch.setattr(core_engine, "now_ts", lambda: 500.0)
        mem = _remember(eng, wid, rid, "Cache TTL is 60s.")
        with pytest.raises(ValueError, match="valid_to cannot predate valid_from"):
            eng.store.close_validity(mem["id"], reason="retired")
        rec = eng.store.get_memory(mem["id"])
        assert rec is not None and rec.valid_from == 500.0 and rec.valid_to is None
    finally:
        eng.close()


def test_stepped_correct_advances_past_same_tick_predecessor(tmp_path, stepped_clock):
    eng, wid, rid = _new_engine(tmp_path)
    try:
        clock = stepped_clock(sleeps_per_tick=2)
        mem = _remember(eng, wid, rid, "Retry cap is 3 attempts.")
        new = eng.correct(mem["id"], "Retry cap is 5 attempts.", reason="fix")
        assert len(clock.sleeps) >= 2
        _assert_closed_one_tick_later(eng, mem["id"])
        assert eng.store.get_memory(new["id"]).valid_from == _T0 + _TICK
    finally:
        eng.close()


@pytest.mark.parametrize("operation", ["correct", "revise"])
def test_backdated_correction_preserves_a_pre_call_snapshot(tmp_path, stepped_clock, operation):
    eng, wid, rid = _new_engine(tmp_path)
    try:
        clock = stepped_clock(sleeps_per_tick=1)
        source = _remember(eng, wid, rid, "Retry cap is 3.", valid_from=100.0)["id"]
        version = memory_version(eng.store.get_memory(source))
        clock.sleep(_TICK)
        before = clock.now()
        assert eng.store.get_memory(source).ingested_at < before

        if operation == "correct":
            successor = eng.correct(source, "Retry cap is 5.")["id"]
        else:
            successor = eng.revise_memory(source, expected_version=version, operation_id="retry-cap",
                                          content="Retry cap is 5.")["id"]
        transition = eng.store.get_memory(successor).ingested_at

        def visible_at(anchor):
            flt = SearchFilter(workspace_id=wid, repo_id=rid, valid_at=anchor, known_at=anchor)
            return [record.id for record in eng.store.list_memories(flt)]

        assert visible_at(before) == [source]
        assert before < transition <= clock.now()
        assert visible_at(transition) == [successor]
    finally:
        eng.close()


def test_stepped_promote_advances_past_same_tick_predecessor(tmp_path, stepped_clock):
    eng, wid, rid = _new_engine(tmp_path)
    try:
        sid = eng.store.start_session(wid, repo_id=rid)
        clock = stepped_clock(sleeps_per_tick=2)
        mem = eng.remember_with_resolution(
            "Session note: use full jitter.", workspace_id=wid, repo_id=rid,
            session_id=sid, scope=Scope.SESSION, mtype=MemoryType.SEMANTIC,
        )
        promoted = eng.promote(mem["id"], Scope.REPO, reason="durable")
        assert len(clock.sleeps) >= 2
        _assert_closed_one_tick_later(eng, mem["id"])
        assert eng.store.get_memory(promoted["id"]).valid_from >= _T0
    finally:
        eng.close()


def test_promotion_history_stays_visible_until_destination_is_ingested(tmp_path, monkeypatch):
    eng, wid, rid = _new_engine(tmp_path)
    try:
        sid = eng.store.start_session(wid, repo_id=rid)
        clock = _T0
        monkeypatch.setattr(core_store, "now_ts", lambda: clock)
        monkeypatch.setattr(core_engine, "now_ts", lambda: clock)
        source = eng.remember("Use full jitter.", workspace_id=wid, repo_id=rid,
                              session_id=sid, scope=Scope.SESSION)

        promotion_time = clock = _T0 + 1
        ingestion_time = promotion_time + 1
        add_memory = eng.store.add_memory

        def add_at_next_tick(record, **kwargs):
            nonlocal clock
            clock = ingestion_time
            return add_memory(record, **kwargs)

        monkeypatch.setattr(eng.store, "add_memory", add_at_next_tick)
        destination = eng.promote(source, Scope.REPO)["id"]

        def visible_at(known_at):
            flt = SearchFilter(workspace_id=wid, repo_id=rid, session_id=sid,
                               include_ancestors=True, valid_at=promotion_time, known_at=known_at)
            return [record.id for record in eng.store.list_memories(flt)]

        assert visible_at(promotion_time) == [source]
        assert visible_at(ingestion_time) == [destination]
    finally:
        eng.close()


def test_stepped_merge_advances_past_same_tick_sources(tmp_path, stepped_clock):
    eng, wid, rid = _new_engine(tmp_path)
    try:
        clock = stepped_clock(sleeps_per_tick=2)
        a = _remember(eng, wid, rid, "Cache layer is Redis.")
        b = _remember(eng, wid, rid, "Queue layer is NATS.")
        merged = eng.merge([a["id"], b["id"]], "Infra: Redis cache and NATS queue.", reason="m")
        assert len(clock.sleeps) >= 2
        for src in (a["id"], b["id"]):
            _assert_closed_one_tick_later(eng, src)
        assert eng.store.get_memory(merged["id"]).valid_from == _T0 + _TICK
    finally:
        eng.close()


_WORDS = [
    "alpha", "bravo", "cobalt", "delta", "ember", "falcon", "garnet", "harbor", "iris",
    "juniper", "krypton", "lumen", "meteor", "nimbus", "onyx", "prism", "quartz", "raven",
]


def _pairs(n: int) -> list:
    """``n`` independent subject keys, each written then superseded inside one batch.

    Every superseded fact starts on the frozen tick, so each pair needs exactly one tick wait.
    """
    specs = []
    for i in range(n):
        for verb in ("starts", "stops"):
            specs.append(
                FactSpec(
                    content=f"The {_WORDS[i]} service {verb} at {i}{_WORDS[-1 - i]} o'clock.",
                    mtype=MemoryType.SEMANTIC,
                    subject_key=f"svc.{_WORDS[i]}",
                    claim_kind="decision",
                )
            )
    return specs


def test_stepped_remember_many_waits_per_item_within_the_batch_budget(tmp_path, stepped_clock):
    eng, wid, rid = _new_engine(tmp_path)
    try:
        clock = stepped_clock(sleeps_per_tick=40)  # ~40 ms per tick, 12 waits fit in 0.5 s
        results = eng.remember_many(_pairs(3), workspace_id=wid, repo_id=rid, scope=Scope.REPO)
        assert [r["op"] for r in results] == ["add", "invalidate"] * 3
        assert len(clock.sleeps) == 3 * 40  # one 40 ms tick wait per superseding write
        rows = eng.store.conn.execute(
            "SELECT valid_from, valid_to FROM memories WHERE workspace_id=?", (wid,)
        ).fetchall()
        assert len(rows) == 6
        assert all(r["valid_to"] is None or r["valid_to"] > r["valid_from"] for r in rows)
    finally:
        eng.close()


def test_stepped_remember_many_budget_charges_only_wait_time(tmp_path, stepped_clock):
    """Slow per-item work (simulated 0.2 s) must not drain the 0.5 s wait budget."""
    eng, wid, rid = _new_engine(tmp_path)
    try:
        clock = stepped_clock(sleeps_per_tick=40)
        real_add = eng.store.add_memory

        def slow_add(*args, **kwargs):
            clock.mono += 0.2
            return real_add(*args, **kwargs)

        eng.store.add_memory = slow_add  # type: ignore[method-assign]
        results = eng.remember_many(_pairs(10), workspace_id=wid, repo_id=rid, scope=Scope.REPO)
        assert [r["op"] for r in results] == ["add", "invalidate"] * 10
        # 10 waits of 40 ms fit the 0.5 s budget; the 2 s of slow work is not charged to it.
        assert len(clock.sleeps) == 10 * 40
    finally:
        eng.close()


def test_stepped_remember_many_exhausted_budget_fails_closed_and_rolls_back(
    tmp_path, stepped_clock
):
    eng, wid, rid = _new_engine(tmp_path)
    try:
        clock = stepped_clock(sleeps_per_tick=40)
        with pytest.raises(ValueError, match="valid_to cannot predate valid_from"):
            eng.remember_many(_pairs(15), workspace_id=wid, repo_id=rid, scope=Scope.REPO)
        # 12 full 40 ms waits plus the remaining ~20 ms, then the 13th write fails closed.
        assert 12 * 40 < len(clock.sleeps) < 13 * 40
        count = eng.store.conn.execute(
            "SELECT COUNT(*) AS n FROM memories WHERE workspace_id=?", (wid,)
        ).fetchone()["n"]
        assert count == 0  # the whole batch rolled back
    finally:
        eng.close()


def test_sensitive_write_and_batch_supersession_share_the_clock(tmp_path, monkeypatch, stepped_clock):
    from types import SimpleNamespace

    from engraphis.service import MemoryService

    engine, workspace, repo = _new_engine(tmp_path)
    try:
        clock = stepped_clock()
        initial, replacement = _pairs(1)

        def unexpected_processor(*args, **kwargs):
            pytest.fail("the sensitive write invoked an optional processor")

        with monkeypatch.context() as sensitive:
            sensitive.setattr(engine.embedder, "embed", unexpected_processor)
            sensitive.setattr(engine, "retention_supervisor", SimpleNamespace(decide=unexpected_processor))
            stored = MemoryService(engine).remember(
                initial.content, workspace="acme", repo="api", scope="repo",
                subject_key=initial.subject_key, claim_kind=initial.claim_kind,
                resolve_conflicts=False, _sensitivity="sensitive", _local_cli_operator=True,
            )

        assert stored["op"] == "add"
        assert not clock.sleeps
        updated, = engine.remember_many(
            [replacement], workspace_id=workspace, repo_id=repo, scope=Scope.REPO,
        )
        assert updated["op"] == "invalidate"
        old = engine.store.get_memory(stored["id"])
        new = engine.store.get_memory(updated["id"])
        assert old is not None and new is not None
        assert old.sensitivity == "sensitive"
        assert old.valid_from is not None and old.valid_to is not None
        assert old.valid_from < old.valid_to == new.valid_from
        assert new.valid_from == new.ingested_at == clock.now()
        assert len(clock.sleeps) == clock.sleeps_per_tick
    finally:
        engine.close()
