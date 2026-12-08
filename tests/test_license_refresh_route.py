"""``POST /api/license/refresh``: the dashboard's forced, bounded entitlement re-check.

``GET /api/license`` only re-serves persisted state, and the background refresh waits
``_ENTITLEMENT_REFRESH_SECONDS`` before it asks the control plane again. The forced route
lets a tab that just watched its owner start a trial in the portal ask once, now -- and
every guard the background path has (connected-only, kill switch, one in flight, failure
backoff) still applies, plus a per-process minimum interval and a shared deadline.
"""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import multiprocessing
import threading
import time
import urllib.error

import pytest

pytest.importorskip("fastapi", reason="full-stack extra not installed")
pytest.importorskip("httpx", reason="httpx not installed")

from fastapi.testclient import TestClient  # noqa: E402

from engraphis import cloud_session, device_connect  # noqa: E402
from engraphis.config import settings  # noqa: E402
from engraphis.routes import v2_api  # noqa: E402
from tests.test_hosted_plan_resolution import (  # noqa: E402,F401 - autouse isolation
    CONTROL_URL,
    _connect,
    _drain_refresh,
    _entitlement_dto,
    _entitlement_reads,
    _FakeControlPlane,
    _plan_resolution_isolation,
    _serve,
)


@pytest.fixture(autouse=True)
def _forced_refresh_isolation(monkeypatch):
    monkeypatch.setattr(v2_api, "_forced_refresh_at", None)
    monkeypatch.setattr(v2_api, "_cloud_connect_generation", 0)
    # A fresh cached answer keeps the background path quiet, so every recorded request
    # below was made by the forced refresh under test.
    monkeypatch.setattr(v2_api, "_ENTITLEMENT_REFRESH_SECONDS", 3600)
    yield


def _seed_fresh_cache(plan: str = "pro") -> None:
    assert v2_api._write_entitlement_cache({
        "plan": plan,
        "features": v2_api.entitled_features(plan),
        "cloud_access_active": False,
        "organization_id": "org_paying_team",
        "fetched_at": time.time(),
    })


def test_a_forced_refresh_reads_the_cloud_now_and_updates_the_plan(monkeypatch) -> None:
    _connect(monkeypatch)
    _seed_fresh_cache("pro")
    cloud = _FakeControlPlane(_entitlement_dto("pro", is_trial=True))
    _serve(monkeypatch, cloud)

    before = v2_api.get_license()
    _drain_refresh()
    assert before["access_state"] == "lapsed"
    assert _entitlement_reads(cloud) == []

    after = v2_api.refresh_license()

    assert after["plan"] == "pro"
    assert after["access_state"] == "trial"
    assert after["features"]
    # Synchronous: the answer above came from this call, on this thread.
    assert len(_entitlement_reads(cloud)) == 1
    assert cloud.threads == [threading.current_thread()]
    assert v2_api._entitlement_refresh_failures == 0
    assert v2_api._entitlement_refreshing is False


def test_a_forced_refresh_is_bounded_by_one_shared_deadline(monkeypatch) -> None:
    _connect(monkeypatch)
    cloud = _FakeControlPlane(_entitlement_dto("team"))
    _serve(monkeypatch, cloud)

    v2_api.refresh_license()

    (read,) = _entitlement_reads(cloud)
    assert 0 < read["timeout"] <= v2_api._FORCED_REFRESH_DEADLINE_SECONDS
    names = {type(handler).__name__ for handler in cloud.handlers}
    assert {"_NoRedirect", "DeadlineHTTPSHandler"} <= names


def test_forced_refreshes_are_spaced_per_process(monkeypatch) -> None:
    _connect(monkeypatch)
    _seed_fresh_cache("pro")
    cloud = _FakeControlPlane(_entitlement_dto("team"))
    _serve(monkeypatch, cloud)

    first = v2_api.refresh_license()
    cloud.entitlement = _entitlement_dto("pro")
    for _ in range(5):
        throttled = v2_api.refresh_license()
        # Throttled calls answer from the cache the first call just wrote.
        assert throttled["plan"] == first["plan"] == "team"
    assert len(_entitlement_reads(cloud)) == 1

    v2_api._forced_refresh_at = (
        time.monotonic() - v2_api._FORCED_REFRESH_MIN_INTERVAL_SECONDS - 1.0
    )
    assert v2_api.refresh_license()["plan"] == "pro"
    assert len(_entitlement_reads(cloud)) == 2


def test_a_forced_refresh_respects_backoff_and_an_in_flight_refresh(monkeypatch) -> None:
    _connect(monkeypatch)
    _seed_fresh_cache("pro")
    cloud = _FakeControlPlane(_entitlement_dto("team"))
    _serve(monkeypatch, cloud)

    v2_api._entitlement_retry_after = time.monotonic() + 60.0
    assert v2_api.refresh_license()["plan"] == "pro"
    v2_api._entitlement_retry_after = 0.0

    v2_api._entitlement_refreshing = True
    try:
        assert v2_api.refresh_license()["plan"] == "pro"
    finally:
        v2_api._entitlement_refreshing = False

    assert cloud.requests == []
    # Refused calls do not consume the interval: the next eligible call still dials.
    assert v2_api.refresh_license()["plan"] == "team"


def test_a_failed_forced_refresh_applies_the_background_backoff(monkeypatch) -> None:
    _connect(monkeypatch)
    _seed_fresh_cache("pro")
    cloud = _FakeControlPlane(error=urllib.error.URLError("offline"))
    _serve(monkeypatch, cloud)

    payload = v2_api.refresh_license()

    assert payload["plan"] == "pro"
    assert v2_api._entitlement_refresh_failures == 1
    assert v2_api._entitlement_retry_after > time.monotonic()
    assert v2_api._entitlement_refreshing is False


def test_a_forced_refresh_never_raises(monkeypatch) -> None:
    _connect(monkeypatch)

    def _explode(**kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(v2_api, "_fetch_authoritative_entitlement", _explode)

    payload = v2_api.refresh_license()

    assert payload["plan"] == "pro"
    assert v2_api._entitlement_refresh_failures == 1
    assert v2_api._entitlement_refreshing is False


@pytest.mark.parametrize("environment", [
    {},
    # A control URL alone is not a session: nothing to authenticate with, so no dial.
    {"ENGRAPHIS_CLOUD_CONTROL_URL": CONTROL_URL},
])
def test_an_unconnected_installation_makes_no_network_call(monkeypatch, environment) -> None:
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    cloud = _FakeControlPlane(_entitlement_dto("team"))
    _serve(monkeypatch, cloud)
    before = threading.active_count()

    payload = v2_api.refresh_license()

    assert payload["plan"] == "local"
    assert cloud.requests == []
    assert threading.active_count() <= before
    assert v2_api._forced_refresh_at is None
    assert v2_api._read_entitlement_cache() == {}


def test_the_operator_kill_switch_also_stops_the_forced_refresh(monkeypatch) -> None:
    _connect(monkeypatch)
    cloud = _FakeControlPlane(_entitlement_dto("team"))
    _serve(monkeypatch, cloud)
    monkeypatch.setenv("ENGRAPHIS_CLOUD_ENTITLEMENT_REFRESH", "0")

    assert v2_api.refresh_license()["plan"] == "pro"
    assert cloud.requests == []


def _dashboard(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "test.db"))
    monkeypatch.setattr(settings, "embed_model", "")
    monkeypatch.setattr(settings, "embed_dim", 384)
    monkeypatch.setattr(settings, "allowed_workspaces", [])
    monkeypatch.setattr(settings, "api_token", "")
    from engraphis.dashboard_app import create_app

    return create_app()


def test_the_refresh_route_is_a_guarded_local_post(monkeypatch, tmp_path) -> None:
    _connect(monkeypatch)
    cloud = _FakeControlPlane(_entitlement_dto("team"))
    _serve(monkeypatch, cloud)
    app = _dashboard(monkeypatch, tmp_path)

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        refused = client.post(
            "/api/license/refresh",
            headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        )
        assert refused.status_code == 403
        assert _entitlement_reads(cloud) == []

        resp = client.post("/api/license/refresh")
        assert resp.status_code == 200
        assert resp.json()["plan"] == "team"
        assert set(resp.json()) == set(client.get("/api/license").json())
    assert len(_entitlement_reads(cloud)) == 1

    with TestClient(_dashboard(monkeypatch, tmp_path), client=("203.0.113.10", 50000)) as remote:
        assert remote.post("/api/license/refresh").status_code == 403


# ── a connect supersedes any refresh that overlapped it ─────────────────────────
@pytest.mark.parametrize("connect_meanwhile", [True, False])
def test_a_refresh_overlapping_a_connect_settles_nothing(monkeypatch, connect_meanwhile) -> None:
    """The old credential's answer -- a plan or a denial -- must not land on the new session."""

    _connect(monkeypatch)
    started = threading.Event()
    release = threading.Event()
    stale = _entitlement_dto("pro", active=False)
    billing_denials = []
    cache_settlements = []
    write_cache = v2_api._write_entitlement_cache

    def _write_cache(data):
        cache_settlements.append(v2_api._CLOUD_CONNECT_LOCK.locked())
        return write_cache(data)

    def _slow_fetch():
        started.set()
        assert release.wait(10.0)
        # What a 401/402/403 for the replaced credential does inside the real fetch.
        v2_api._record_authoritative_denial()
        return {
            "plan": "pro", "features": [], "cloud_access_active": False,
            "organization_id": stale["organization_id"], "fetched_at": time.time(),
        }

    monkeypatch.setattr(v2_api, "_fetch_authoritative_entitlement", _slow_fetch)
    monkeypatch.setattr(v2_api, "_write_entitlement_cache", _write_cache)
    monkeypatch.setattr(cloud_session, "record_billing_denial",
                        lambda: billing_denials.append(v2_api._CLOUD_CONNECT_LOCK.locked()))
    monkeypatch.setattr(device_connect, "connect", lambda *a, **k: {
        "organization_id": "org_new", "plan": "pro", "cloud_access_active": True,
    })
    monkeypatch.setattr(v2_api, "get_license", lambda: {"plan": "pro"})

    v2_api._refresh_entitlement_in_background({})
    assert started.wait(10.0)
    if connect_meanwhile:
        v2_api._cloud_connect_sync(
            "engr_ct_validtoken1234567890", installation_label=None, workspace_id=None
        )
    release.set()
    _drain_refresh()

    if connect_meanwhile:
        assert not v2_api._AUTHORITATIVE_DENIAL_PENDING.is_set()
        assert billing_denials == []
        assert cache_settlements == []
        assert v2_api._read_entitlement_cache() == {}
        assert v2_api._entitlement_refresh_failures == 0
        assert v2_api._entitlement_retry_after == 0.0
        assert v2_api._cloud_connect_generation == 2
    else:
        # Control: the same answer without a connect in between is settled as usual.
        assert v2_api._AUTHORITATIVE_DENIAL_PENDING.is_set()
        assert billing_denials == [True]
        assert cache_settlements and all(cache_settlements)
        assert v2_api._read_entitlement_cache()["plan"] == "pro"


def test_denial_from_another_saved_revision_preserves_reconnected_account(monkeypatch):
    _connect(monkeypatch, pinned_token=False)
    registration = {"organization_id": "old-org", "refresh_credential": "old-refresh",
                    "plan": "team", "cloud_access_active": True, "cloud_features": ["team"]}
    cloud_session.save_bootstrap(registration, control_url=CONTROL_URL)

    def switch_then_deny(*args, **kwargs):
        # The CLI and other dashboard processes replace the file without moving this generation.
        cloud_session.save_bootstrap(dict(registration, organization_id="new-org",
                                          refresh_credential="new-refresh"), control_url=CONTROL_URL)
        raise cloud_session.CloudSessionError("Subscription inactive", status=402)

    monkeypatch.setattr(cloud_session, "access_for_workspace", switch_then_deny)
    assert v2_api._fetch_authoritative_entitlement() is None
    assert cloud_session.saved_entitlement()["cloud_access_active"] is True
    assert not v2_api._AUTHORITATIVE_DENIAL_PENDING.is_set()


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("reconnect", [False, True])
def test_refresh_revocation_settles_the_credential_it_retired(monkeypatch, status, reconnect):
    _connect(monkeypatch, pinned_token=False)
    registration = {"organization_id": "previous-org", "refresh_credential": "previous-fixture",
                    "plan": "team", "cloud_access_active": True}
    cloud_session.save_bootstrap(registration, control_url=CONTROL_URL)

    def revoke(*args, **kwargs):
        raise cloud_session._refresh_http_error(status)

    if reconnect:
        settle = v2_api._record_authoritative_denial

        def reconnect_then_settle(binding):
            cloud_session.save_bootstrap(
                dict(registration, organization_id="current-org", refresh_credential="current-fixture"),
                control_url=CONTROL_URL,
            )
            settle(binding)

        monkeypatch.setattr(v2_api, "_record_authoritative_denial", reconnect_then_settle)
    monkeypatch.setattr(cloud_session, "_post_refresh", revoke)
    assert v2_api._fetch_authoritative_entitlement() is None
    assert bool(cloud_session._load().get("refresh_unusable")) is not reconnect
    assert cloud_session.saved_entitlement()["cloud_access_active"] is reconnect
    assert v2_api._AUTHORITATIVE_DENIAL_PENDING.is_set() is not reconnect


def _save_replacement_account_from_cli_process():
    # This process shares only the isolated state directory with the two callers.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cloud_session, "validate_cloud_base_url", lambda url: url)
        cloud_session.save_bootstrap(
            {"organization_id": "current-org", "refresh_credential": "current-fixture",
             "plan": "team", "cloud_access_active": True}, control_url=CONTROL_URL,
        )


def test_managed_and_dashboard_denials_after_cli_reconnect_leave_new_account_active(monkeypatch):
    from engraphis import hosted_client
    from engraphis.llm.client import LLMClient, _LLMProviderError

    _connect(monkeypatch, pinned_token=False)
    cloud_session.save_bootstrap(
        {"organization_id": "previous-org", "refresh_credential": "initial-fixture"},
        control_url=CONTROL_URL,
    )
    managed_pending = threading.Event()
    dashboard_pending = threading.Event()
    reconnected = threading.Event()
    rotations = iter(("first-fixture", "second-fixture"))

    def refresh(*args, **kwargs):
        return {"access_token": "access-fixture", "organization_id": "previous-org",
                "refresh_credential": next(rotations)}

    def late_chat_denial(*args, **kwargs):
        managed_pending.set()
        assert reconnected.wait(10)
        raise _LLMProviderError(status=402)

    class Control:
        def open(self, request, **kwargs):
            dashboard_pending.set()
            assert reconnected.wait(10)
            raise urllib.error.HTTPError(request.full_url, 402, "fixture denial", {}, None)

    monkeypatch.setattr(cloud_session, "_post_refresh", refresh)
    monkeypatch.setattr(hosted_client, "build_pinned_https_opener", lambda *a, **kw: Control())
    monkeypatch.setattr(LLMClient, "_chat_openai_compat", late_chat_denial)
    with LLMClient(provider="managed") as llm, ThreadPoolExecutor(max_workers=2) as pool:
        managed = pool.submit(llm.chat, [{"role": "user", "content": "fixture"}])
        try:
            assert managed_pending.wait(10)
            dashboard = pool.submit(v2_api._fetch_authoritative_entitlement)
            assert dashboard_pending.wait(10)
            with ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn")) as cli:
                cli.submit(_save_replacement_account_from_cli_process).result(timeout=10)
        finally:
            reconnected.set()
        with pytest.raises(_LLMProviderError) as error:
            managed.result(timeout=10)
        assert error.value.status == 402
        assert dashboard.result(timeout=10) is None
    current = cloud_session.saved_entitlement()
    assert current["organization_id"] == "current-org"
    assert current["cloud_access_active"] is True
    assert not v2_api._AUTHORITATIVE_DENIAL_PENDING.is_set()
