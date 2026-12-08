"""Secret-memory hardening on the write, lifecycle, recall, and Sync paths.

One fail-closed sensitivity vocabulary (``core.interfaces``) decides what is device-local.
A device-local memory is never handed to an embedder that does not declare itself
local, and never leaves the machine through Sync. Every embedder here is an in-process
test double; nothing touches the network.
"""
from __future__ import annotations

import pytest

from engraphis.backends.embedder_deterministic import DeterministicEmbedder
from engraphis.backends.embedder_st import SentenceTransformerEmbedder
from engraphis.backends.vector_numpy import NumpyVectorIndex
from engraphis.core.engine import MemoryEngine
from engraphis.core.grounded import support_scores
from engraphis.core.interfaces import (
    FactSpec,
    MemoryRecord,
    MemoryType,
    Scope,
    canonical_sensitivity,
    effective_sensitivity,
    is_remote_embedder,
    is_secret_memory,
    metadata_sensitivity,
)
from engraphis.core.recall import _source_safety_metadata
from engraphis.core.store import Store
from engraphis.core.sync import SyncEngine


class _RecordingEmbedder:
    """Semantic double that does not declare ``is_remote`` and records every input."""

    dim = 64
    supports_semantic_search = True
    embedding_mode = "semantic"
    embedding_identity = "test_recording"
    embedding_version = "recording-v1"

    def __init__(self) -> None:
        self.seen: list[str] = []
        self._hash = DeterministicEmbedder(self.dim)

    def embed(self, texts, *, kind="text"):
        self.seen.extend(texts)
        return self._hash.embed(list(texts))

    def saw(self, marker: str) -> bool:
        # Markers are single lowercase tokens so they survive grounded's token filter.
        return any(marker in text.casefold() for text in self.seen)


class _LocalRecordingEmbedder(_RecordingEmbedder):
    is_remote = False


def _engine(embedder, path: str = ":memory:") -> MemoryEngine:
    store = Store(path)
    return MemoryEngine(store, embedder, NumpyVectorIndex(store=store, dim=embedder.dim))


def _has_vector(store: Store, memory_id: str) -> bool:
    return store.conn.execute(
        "SELECT 1 FROM mem_vectors WHERE id=?", (memory_id,)
    ).fetchone() is not None


def _column(store: Store, memory_id: str):
    return store.conn.execute(
        "SELECT sensitivity FROM memories WHERE id=?", (memory_id,)
    ).fetchone()[0]


# ── Vocabulary ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("normal", "normal"),
        ("public", "normal"),
        (" Public ", "normal"),
        ("sensitive", "sensitive"),
        ("internal", "sensitive"),
        ("secret", "secret"),
        ("confidential", "secret"),
        ("RESTRICTED", "secret"),
        ("top-secret-ish", "secret"),
        ("private", "secret"),
    ],
)
def test_sensitivity_vocabulary_maps_known_labels_and_fails_closed(label, expected):
    assert canonical_sensitivity(label, missing="normal") == expected
    assert metadata_sensitivity({"sensitivity": label}) == expected


def test_unlabelled_writes_are_normal_but_unlabelled_stored_rows_are_secret():
    assert metadata_sensitivity(None) == "normal"
    assert metadata_sensitivity({}) == "normal"
    assert metadata_sensitivity({"sensitivity": "  "}) == "secret"
    assert metadata_sensitivity({"sensitivity": None}) == "secret"
    for blank in (None, "", "   "):
        assert effective_sensitivity(blank) == "secret"
        assert is_secret_memory(blank) is True


def test_metadata_label_raises_but_never_lowers_a_stored_label():
    assert effective_sensitivity("normal", {"sensitivity": "confidential"}) == "secret"
    assert effective_sensitivity("normal", {"sensitivity": "internal"}) == "sensitive"
    assert effective_sensitivity("secret", {"sensitivity": "public"}) == "secret"
    assert effective_sensitivity("sensitive", {"sensitivity": "normal"}) == "sensitive"
    assert is_secret_memory("normal", {"sensitivity": "restricted"}) is True
    assert is_secret_memory("sensitive", None) is False


def test_remote_embedder_detection_fails_closed():
    assert is_remote_embedder(object()) is True
    assert is_remote_embedder(_RecordingEmbedder()) is True
    assert is_remote_embedder(_LocalRecordingEmbedder()) is False
    assert is_remote_embedder(DeterministicEmbedder(8)) is False
    assert SentenceTransformerEmbedder.is_remote is False


# ── Write path ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        (None, "normal"),
        ({"sensitivity": "public"}, "normal"),
        ({"sensitivity": "internal"}, "sensitive"),
        ({"sensitivity": "Sensitive"}, "sensitive"),
        ({"sensitivity": "confidential"}, "secret"),
        ({"sensitivity": "restricted"}, "secret"),
        ({"sensitivity": "need-to-know"}, "secret"),
    ],
)
def test_write_metadata_label_sets_the_stored_column(metadata, expected):
    engine = _engine(DeterministicEmbedder(64))
    try:
        wid = engine.store.get_or_create_workspace("acme")
        mid = engine.remember(
            "Quarterly vendor review lives in the finance runbook.",
            workspace_id=wid, scope=Scope.WORKSPACE, metadata=metadata,
        )
        assert _column(engine.store, mid) == expected
    finally:
        engine.close()


def test_secret_write_is_never_sent_to_a_remote_embedder():
    embedder = _RecordingEmbedder()
    engine = _engine(embedder)
    try:
        wid = engine.store.get_or_create_workspace("acme")
        secret_id = engine.remember(
            "Board merger memo zqxsecretwritemarker1 for the fourth quarter.",
            workspace_id=wid, scope=Scope.WORKSPACE,
            metadata={"sensitivity": "restricted"},
        )
        normal_id = engine.remember(
            "Public release notes zqxpublicwritemarker1 for the fourth quarter.",
            workspace_id=wid, scope=Scope.WORKSPACE,
        )
        batch = engine.remember_many(
            [
                FactSpec(
                    content="Escrow account detail zqxsecretbatchmarker2.",
                    metadata={"sensitivity": "secret"},
                ),
                FactSpec(content="Cafeteria menu zqxpublicbatchmarker2."),
            ],
            workspace_id=wid, scope=Scope.WORKSPACE,
        )
        assert not embedder.saw("zqxsecretwritemarker1")
        assert not embedder.saw("zqxsecretbatchmarker2")
        assert embedder.saw("zqxpublicwritemarker1")
        assert embedder.saw("zqxpublicbatchmarker2")
        assert _column(engine.store, secret_id) == "secret"
        assert _column(engine.store, batch[0]["id"]) == "secret"
        assert not _has_vector(engine.store, secret_id)
        assert not _has_vector(engine.store, batch[0]["id"])
        assert _has_vector(engine.store, normal_id)
        assert _has_vector(engine.store, batch[1]["id"])
    finally:
        engine.close()


def test_local_embedder_still_embeds_secret_writes():
    embedder = _LocalRecordingEmbedder()
    engine = _engine(embedder)
    try:
        wid = engine.store.get_or_create_workspace("acme")
        mid = engine.remember(
            "Local-only vault note zqxlocalsecretmarker for on-device recall.",
            workspace_id=wid, scope=Scope.WORKSPACE,
            metadata={"sensitivity": "secret"},
        )
        assert embedder.saw("zqxlocalsecretmarker")
        assert _has_vector(engine.store, mid)
        assert _column(engine.store, mid) == "secret"
    finally:
        engine.close()


def test_secret_keyed_fact_still_supersedes_under_a_remote_embedder():
    embedder = _RecordingEmbedder()
    engine = _engine(embedder)
    try:
        wid = engine.store.get_or_create_workspace("acme")
        first = engine.remember_with_resolution(
            "The vault root password rotates every 30 days.",
            workspace_id=wid, scope=Scope.WORKSPACE,
            subject_key="vault.root.rotation", claim_kind="policy",
            metadata={"sensitivity": "secret"},
        )
        second = engine.remember_with_resolution(
            "The vault root password now rotates every 7 days.",
            workspace_id=wid, scope=Scope.WORKSPACE,
            subject_key="vault.root.rotation", claim_kind="policy",
            metadata={"sensitivity": "secret"},
        )
        assert first["op"] == "add"
        assert second["op"] == "invalidate"
        assert second["superseded"] == [first["id"]]
        old = engine.store.get_memory(first["id"])
        assert old is not None and old.valid_to is not None
        assert embedder.seen == []
    finally:
        engine.close()


def test_secret_exact_restatement_deduplicates_from_lexical_evidence():
    embedder = _RecordingEmbedder()
    engine = _engine(embedder)
    try:
        wid = engine.store.get_or_create_workspace("acme")
        text = "The finance team reconciles the escrow ledger every Friday afternoon."
        first = engine.remember_with_resolution(
            text, workspace_id=wid, scope=Scope.WORKSPACE,
            metadata={"sensitivity": "secret"},
        )
        again = engine.remember_with_resolution(
            text, workspace_id=wid, scope=Scope.WORKSPACE,
            metadata={"sensitivity": "secret"},
        )
        assert again["op"] == "noop"
        assert again["id"] == first["id"]
        assert embedder.seen == []
    finally:
        engine.close()


# ── Rebuild ──────────────────────────────────────────────────────────────────


def test_secret_restatement_raises_the_retained_sensitivity():
    embedder = _RecordingEmbedder()
    engine = _engine(embedder)
    try:
        wid = engine.store.get_or_create_workspace("acme")
        text = "The escrow ledger uses Thursday reconciliation."
        initial = engine.remember(text, workspace_id=wid, scope=Scope.WORKSPACE)
        embedder.seen.clear()
        result = engine.remember_with_resolution(
            text, workspace_id=wid, scope=Scope.WORKSPACE,
            metadata={"sensitivity": "restricted"},
        )
        assert result["op"] == "noop" and result["id"] == initial
        retained = engine.store.get_memory(initial)
        assert retained is not None and retained.sensitivity == "secret"
        assert embedder.seen == []
    finally:
        engine.close()


def test_secret_ingest_and_grounding_do_not_invoke_optional_providers():
    class Provider:
        def __init__(self):
            self.calls = []

        def extract(self, text):
            self.calls.append(text)
            return []

        def decide(self, content, **kwargs):
            self.calls.append(content)
            return None

        def chat(self, messages, **kwargs):
            self.calls.append(messages)
            return ""

    provider = Provider()
    engine = _engine(_RecordingEmbedder())
    engine.extractor = provider
    engine.retention_supervisor = provider
    try:
        wid = engine.store.get_or_create_workspace("acme")
        engine.ingest(
            "The escrow ledger uses Thursday reconciliation.", workspace_id=wid,
            metadata={"sensitivity": "restricted"},
        )
        answer = engine.grounded_recall(
            "escrow ledger Thursday reconciliation", workspace_id=wid, llm=provider,
        )
        assert answer.grounded and not answer.synthesized
        assert provider.calls == []
    finally:
        engine.close()


def test_rebuild_never_sends_local_only_rows_to_a_remote_embedder(tmp_path):
    path = str(tmp_path / "rebuild.db")
    store = Store(path)
    try:
        wid = store.get_or_create_workspace("acme")

        def add(content: str, sensitivity: str = "normal", metadata=None, provenance=None) -> str:
            return store.add_memory(MemoryRecord(
                id="", content=content, workspace_id=wid, scope=Scope.WORKSPACE,
                sensitivity=sensitivity, metadata=metadata or {}, provenance=provenance or {},
            ))

        normal_id = add("Public architecture note about zqxrebuildpublic queues.")
        team_id = add("zqxrebuildsensitive handoff.", sensitivity="sensitive", provenance={
            "source": "team-review", "trust_origin": "team_review",
            "trusted": True, "review_state": "approved",
        })
        secret_id = add("zqxrebuildsecretcolumn payload.", sensitivity="secret")
        meta_id = add("zqxrebuildsecretmeta payload.", metadata={"sensitivity": "confidential"})
        null_id = add("zqxrebuildsecretnull payload.")
        store.conn.execute("UPDATE memories SET sensitivity=NULL WHERE id=?", (null_id,))
        store.conn.commit()
    finally:
        store.close()

    embedder = _RecordingEmbedder()
    engine = _engine(embedder, path)
    try:
        engine._rebuild_versioned_embeddings()
        assert embedder.saw("zqxrebuildpublic")
        for marker in ("zqxrebuildsecretcolumn", "zqxrebuildsecretmeta",
                       "zqxrebuildsecretnull", "zqxrebuildsensitive"):
            assert not embedder.saw(marker)
        assert _has_vector(engine.store, normal_id)
        for mid in (secret_id, meta_id, null_id, team_id):
            assert not _has_vector(engine.store, mid)
    finally:
        engine.close()


# ── Recall surfaces ──────────────────────────────────────────────────────────


def test_recall_source_metadata_projects_the_effective_secret_label():
    secret = MemoryRecord(id="m1", content="x", sensitivity=None)
    legacy = MemoryRecord(id="m2", content="x", metadata={"sensitivity": "restricted"})
    normal = MemoryRecord(id="m3", content="x")
    team = MemoryRecord(
        id="m4", content="x", sensitivity="sensitive",
        provenance={"source": "team-review", "trust_origin": "team_review", "trusted": True},
    )
    assert _source_safety_metadata(team)["local_embedding_only"] is True
    assert _source_safety_metadata(secret)["sensitivity"] == "secret"
    assert _source_safety_metadata(legacy)["sensitivity"] == "secret"
    assert _source_safety_metadata(normal) == {"sensitivity": "normal"}


def test_support_scores_scores_masked_sources_lexically_under_a_remote_embedder():
    remote = _RecordingEmbedder()
    scores = support_scores(
        "vault rotation schedule",
        ["zqxmaskedsupportmarker vault rotation schedule", "unrelated cafeteria menu"],
        remote,
        secret_mask=[True, False],
    )
    assert len(scores) == 2 and scores[0] > 0.0
    assert not remote.saw("zqxmaskedsupportmarker")
    assert remote.saw("cafeteria")

    local = _LocalRecordingEmbedder()
    support_scores(
        "vault rotation schedule",
        ["zqxmaskedsupportmarker vault rotation schedule"],
        local,
        secret_mask=[True],
    )
    assert local.saw("zqxmaskedsupportmarker")


def test_grounded_adaptive_and_why_keep_secret_text_off_remote_embedders():
    marker = "zqxgroundedsecretmarker"
    embedder = _RecordingEmbedder()
    engine = _engine(embedder)
    try:
        wid = engine.store.get_or_create_workspace("acme")
        engine.remember(
            f"Vault rotation note {marker} for the quarterly audit.",
            workspace_id=wid, scope=Scope.WORKSPACE, title="Vault note",
            metadata={"sensitivity": "secret"},
        )
        engine.remember(
            "Quarterly audit checklist covers vendor access reviews.",
            workspace_id=wid, scope=Scope.WORKSPACE, title="Audit checklist",
        )
        grounded = engine.grounded_recall(
            "quarterly audit vault rotation", workspace_id=wid, scopes=[Scope.WORKSPACE],
        )
        assert any(marker in str(cite.get("content", "")) for cite in grounded.citations)
        engine.adaptive_context(
            "quarterly audit vault rotation",
            "Earlier turn about the quarterly audit. " * 400,
            workspace_id=wid, scopes=[Scope.WORKSPACE], max_context_tokens=256,
        )
        why = engine.why("vault rotation quarterly audit", workspace_id=wid)
        assert any(marker in record.content for record in why["answer"])
        assert not embedder.saw(marker)
    finally:
        engine.close()


# ── Sync ─────────────────────────────────────────────────────────────────────


def test_sync_export_withholds_metadata_only_unknown_and_unlabelled_secrets():
    store = Store(":memory:")
    try:
        wid = store.get_or_create_workspace("acme")

        def add(content: str, sensitivity: str = "normal", metadata=None) -> str:
            return store.add_memory(MemoryRecord(
                id="", content=content, workspace_id=wid, scope=Scope.WORKSPACE,
                sensitivity=sensitivity, metadata=metadata or {},
            ))

        exported = {
            add("Ordinary shared fact."),
            add("Public label fact.", sensitivity="public"),
            add("Internal label fact.", metadata={"sensitivity": "internal"}),
        }
        withheld = {
            add("Column secret.", sensitivity="secret"),
            add("Metadata-only secret.", metadata={"sensitivity": "secret"}),
            add("Unknown classification.", metadata={"sensitivity": "eyes-only"}),
            add("Legacy unlabelled row."),
        }
        legacy = sorted(withheld)[-1]
        store.conn.execute("UPDATE memories SET sensitivity=NULL WHERE id=?", (legacy,))
        store.conn.commit()

        bundle = SyncEngine(store).export_bundle(wid)
        ids = {memory["id"] for memory in bundle["memories"]}
        assert exported <= ids
        assert not ids & withheld
    finally:
        store.close()


def test_sync_apply_never_embeds_a_secret_record_remotely():
    embedder = _RecordingEmbedder()
    store = Store(":memory:")
    try:
        wid = store.get_or_create_workspace("acme")
        sync = SyncEngine(store, embedder=embedder)
        secret = MemoryRecord(
            id="mem_sync_secret_marker", content="Synced zqxsyncsecretmarker payload.",
            mtype=MemoryType.SEMANTIC, scope=Scope.WORKSPACE, workspace_id=wid,
            sensitivity="secret",
        )
        sync._write(secret)
        normal = MemoryRecord(
            id="mem_sync_normal_marker", content="Synced zqxsyncpublicmarker payload.",
            mtype=MemoryType.SEMANTIC, scope=Scope.WORKSPACE, workspace_id=wid,
        )
        sync._write(normal)
        assert secret.embedding is None
        assert not embedder.saw("zqxsyncsecretmarker")
        assert embedder.saw("zqxsyncpublicmarker")
        assert not _has_vector(store, secret.id)
        assert _has_vector(store, normal.id)
    finally:
        store.close()


# ── Lifecycle ────────────────────────────────────────────────────────────────


def test_lifecycle_keeps_metadata_only_and_unlabelled_secrets_secret(tmp_path):
    """correct/merge must not reset a legacy secret to an exportable column."""
    from engraphis.service import MemoryService

    svc = MemoryService.create(str(tmp_path / "legacy.db"), embed_model=None)
    try:
        wid = svc.store.get_or_create_workspace("acme")
        rid = svc.store.get_or_create_repo(wid, "api")
        marker = "zqxlegacysecretsentinel"
        m1 = svc.engine.remember(
            f"Confidential legal note {marker} about the acquisition.",
            workspace_id=wid, repo_id=rid, scope=Scope.REPO,
            metadata={"sensitivity": "secret"},
        )
        m2 = svc.engine.remember(
            f"Confidential legal note {marker} about the closing date.",
            workspace_id=wid, repo_id=rid, scope=Scope.REPO,
        )
        # Legacy shapes: a metadata-only secret and a NULL-label row.
        svc.store.conn.execute("UPDATE memories SET sensitivity='normal' WHERE id=?", (m1,))
        svc.store.conn.execute("UPDATE memories SET sensitivity=NULL WHERE id=?", (m2,))
        svc.store.conn.commit()

        corrected = svc.engine.correct(m1, f"Corrected note {marker} one.", reason="fix")
        assert _column(svc.store, corrected["id"]) == "secret"
        merged = svc.engine.merge(
            [corrected["id"], m2], f"Merged legal note {marker}.", reason="combine",
        )
        assert merged["sensitivity"] == "secret"
        assert _column(svc.store, merged["id"]) == "secret"
    finally:
        svc.close()


def test_lifecycle_under_a_remote_embedder_never_sends_secret_text(monkeypatch, tmp_path):
    from engraphis import factory as factory_module
    from engraphis.service import MemoryService

    embedder = _RecordingEmbedder()
    monkeypatch.setattr(factory_module, "get_embedder", lambda *_a, **_k: embedder)
    marker = "zqxlifecyclesecretsentinel"
    svc = MemoryService.create(str(tmp_path / "lifecycle.db"), embed_model="recording")
    try:
        wid = svc.store.get_or_create_workspace("acme")
        rid = svc.store.get_or_create_repo(wid, "api")
        m1 = svc.engine.remember(
            f"Runbook secret {marker} rotation step one.",
            workspace_id=wid, repo_id=rid, scope=Scope.REPO, title="Runbook step one",
            metadata={"sensitivity": "secret"},
        )
        m2 = svc.engine.remember(
            f"Escalation contacts {marker} for the on-call pager.",
            workspace_id=wid, repo_id=rid, scope=Scope.REPO, title="Escalation contacts",
            metadata={"sensitivity": "secret"},
        )
        # A legacy row whose column says normal but whose metadata says secret.
        svc.store.conn.execute("UPDATE memories SET sensitivity='normal' WHERE id=?", (m1,))
        svc.store.conn.commit()
        svc.update_memory(m1, workspace="acme", title="Renamed legacy secret")
        assert svc.engine.why("runbook rotation step", workspace_id=wid, repo_id=rid)["answer"]
        corrected = svc.engine.correct(
            m1, f"Corrected secret {marker} rotation step one.", reason="update step",
        )
        promoted = svc.engine.promote(corrected["id"], Scope.WORKSPACE, reason="share")
        assert _column(svc.store, promoted["id"]) == "secret"
        svc.engine.merge(
            [promoted["id"], m2], f"Merged secret {marker} rotation runbook.",
            reason="combine steps",
        )
        assert not embedder.saw(marker)
    finally:
        svc.close()


def test_consolidation_digest_of_secret_sources_is_never_remotely_embedded():
    marker = "zqxdigestsecretmarker"
    embedder = _RecordingEmbedder()
    engine = _engine(embedder)
    try:
        wid = engine.store.get_or_create_workspace("acme")
        for detail in ("monday", "tuesday", "wednesday"):
            engine.remember(
                f"Deploy key {marker} rotation for the payments service on {detail}.",
                workspace_id=wid, scope=Scope.WORKSPACE, mtype=MemoryType.EPISODIC,
                metadata={"sensitivity": "secret"}, resolve_conflicts=False,
            )
        engine.consolidate(workspace_id=wid, min_cluster=3)
        rows = engine.store.conn.execute(
            "SELECT id, sensitivity FROM memories WHERE metadata LIKE '%\"consolidates\"%'"
        ).fetchall()
        assert rows, "expected one consolidation digest"
        assert all(row["sensitivity"] == "secret" for row in rows)
        assert not embedder.saw(marker)
    finally:
        engine.close()
