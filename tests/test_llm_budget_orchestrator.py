"""Tests for the managed LLM budget orchestrator, complexity gate, 429 circuit breaker,
content-hash cache, prompt trimming, and pooled client reuse."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone

import pytest

httpx = pytest.importorskip("httpx", reason="LLM client tests require httpx")

from engraphis.ai_context import build_proactive_context  # noqa: E402
from engraphis.backends.extractor import LLMExtractor, StructuredLLMExtractor  # noqa: E402
from engraphis.config import settings  # noqa: E402
from engraphis.core.engine import MemoryEngine  # noqa: E402
from engraphis.llm import client as llm_client  # noqa: E402
from engraphis.llm.budget import (  # noqa: E402
    LLMResultCache,
    ManagedAllowanceTracker,
    _parse_epoch_timestamp,
    llm_result_cache,
    managed_allowance_tracker,
    should_llm_extract,
)
from engraphis.llm.client import (  # noqa: E402
    DEFAULT_MANAGED_MODEL,
    LLMClient,
    MANAGED_MAX_MESSAGE_BYTES,
    MANAGED_MAX_MESSAGE_CHARS,
    _LLMProviderError,
    _trim_messages_for_managed_limit,
    close_shared_managed_llm_client,
    get_shared_managed_llm_client,
)
from engraphis.service import MemoryService  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_llm_orchestrator_state():
    managed_allowance_tracker().reset()
    llm_result_cache().clear()
    llm_client._JSON_MODE_UNSUPPORTED.clear()
    llm_client._MANAGED_PROFILES_UNSUPPORTED.clear()
    close_shared_managed_llm_client()
    yield
    managed_allowance_tracker().reset()
    llm_result_cache().clear()
    llm_client._JSON_MODE_UNSUPPORTED.clear()
    llm_client._MANAGED_PROFILES_UNSUPPORTED.clear()
    close_shared_managed_llm_client()


def _wire_managed_session(monkeypatch):
    from engraphis import cloud_session, hosted_client

    monkeypatch.setattr(cloud_session, "configured", lambda require_compute=False: True)
    monkeypatch.setattr(cloud_session, "credential_bound_control_url", lambda: "https://api.engraphis.com")
    monkeypatch.setattr(cloud_session, "saved_entitlement", lambda: {"plan": "pro", "status": "active", "cloud_access_active": True})
    monkeypatch.setattr(hosted_client, "validate_cloud_base_url", lambda url: url)
    def access(_ws, require_compute=False, deadline=None, _bind_scope=None, billing_denial_binding=None):
        url, identity_org, identity = managed_allowance_tracker().scope()
        if _bind_scope:
            _bind_scope(url, {"organization_id": identity_org, "credential_fingerprint": identity})
        return "rotating-token", "org_pro", None

    monkeypatch.setattr(cloud_session, "access_for_workspace", access)


def _json_resp(status: int, payload: dict, url: str = "https://api.engraphis.com/v1/llm/chat/completions", headers=None):
    return httpx.Response(
        status, request=httpx.Request("POST", url),
        content=json.dumps(payload).encode("utf-8"),
        headers={"content-type": "application/json", **(headers or {})},
    )


_SCOPE = ("https://api.engraphis.com", "org_pro", "mem_1||member")
_T0 = 1_800_000_000.0


@pytest.fixture
def clock(monkeypatch):
    """Swap the process tracker for one on an injected clock; no sleeps, no wall time."""
    from engraphis.llm import budget

    now = [_T0]
    tracker = ManagedAllowanceTracker(clock=lambda: now[0], scope_fn=lambda: _SCOPE)
    monkeypatch.setattr(budget, "_MANAGED_ALLOWANCE_TRACKER", tracker)
    return now


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _quota_429(url: str, *, next_release_at=None, retry_after=None):
    """The exact engraphis-cloud 429: detail code, optional new fields."""
    detail = {"code": "llm_rolling_allowance_exhausted", "is_fallback": False}
    headers = {"cache-control": "no-store", "pragma": "no-cache"}
    if next_release_at is not None:
        detail["next_release_at"] = next_release_at
    if retry_after is not None:
        headers["retry-after"] = str(retry_after)
    return _json_resp(429, {"detail": detail}, url=url, headers=headers)


def _ok(url: str, remaining: int, *, next_release_at=None, content: str = "ok"):
    window = {"seconds": 86400, "limit": 100, "reserved_requests": 100 - remaining,
              "remaining_requests": remaining, "next_release_at": next_release_at}
    return _json_resp(200, {
        "choices": [{"message": {"content": content}}],
        "allowance": {"remaining_requests": remaining, "windows": [window]},
    }, url=url)


@pytest.mark.parametrize(
    ("next_release_offset", "retry_after", "expected_hold"),
    [
        (900.0, 900, 900.0),     # new server: both fields agree
        (3_600.0, 120, 120.0),   # skewed clocks: the relative Retry-After wins
        (None, None, 60.0),      # server before the new fields: 60 s default hold
    ],
)
def test_quota_429_fails_fast_and_holds_breaker_until_release(
    monkeypatch, clock, next_release_offset, retry_after, expected_hold
):
    _wire_managed_session(monkeypatch)
    sleep_calls: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleep_calls.append(s))
    http_calls: list[dict] = []
    release = None if next_release_offset is None else _iso(clock[0] + next_release_offset)

    def fake_post(url, *, json=None, headers=None, **kwargs):  # noqa: A002
        http_calls.append(json)
        if len(http_calls) == 1:
            return _quota_429(url, next_release_at=release, retry_after=retry_after)
        return _ok(url, 50)

    with LLMClient(provider="managed", api_key="") as client:
        monkeypatch.setattr(client._http, "post", fake_post)
        with pytest.raises(_LLMProviderError) as exc1:
            client.chat([{"role": "user", "content": "Summarize recent changes"}])
        assert exc1.value.status == 429 and "allowance" in str(exc1.value).lower()
        assert exc1.value.error_code == "llm_rolling_allowance_exhausted"
        assert len(http_calls) == 1 and sleep_calls == []
        snap = managed_allowance_tracker().snapshot()
        assert snap["exhausted"] is True and snap["remaining_requests"] == 0
        assert snap["exhausted_until"] == pytest.approx(_T0 + expected_hold)

        clock[0] = _T0 + expected_hold - 1
        with pytest.raises(_LLMProviderError) as exc2:
            client.chat([{"role": "user", "content": "Another prompt"}])
        assert exc2.value.status == 429 and len(http_calls) == 1 and sleep_calls == []

        clock[0] = _T0 + expected_hold
        assert client.chat([{"role": "user", "content": "Probe after release"}]) == "ok"
        assert len(http_calls) == 2 and sleep_calls == []
    assert managed_allowance_tracker().can_call(priority="background") == (True, "ok")


def test_managed_non_quota_429_from_a_proxy_fails_fast_without_breaker(monkeypatch, clock):
    # engraphis-cloud never emits a non-quota 429; one can only come from a proxy in
    # front of it. Retrying would reuse a request_key the server may already hold.
    _wire_managed_session(monkeypatch)
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    calls: list[str] = []

    def fake_post(url, *, json=None, headers=None, **kwargs):  # noqa: A002
        calls.append(json["request_key"])
        return httpx.Response(
            429, request=httpx.Request("POST", url), content=b"Too Many Requests",
            headers={"content-type": "text/plain", "retry-after": "5"},
        )

    with LLMClient(provider="managed", api_key="") as client:
        monkeypatch.setattr(client._http, "post", fake_post)
        with pytest.raises(_LLMProviderError) as exc_info:
            client.chat([{"role": "user", "content": "Proxy limited"}])
    assert exc_info.value.status == 429 and "rate limited" in str(exc_info.value)
    assert len(calls) == 1 and sleeps == []
    assert managed_allowance_tracker().snapshot()["exhausted"] is False


def test_stale_success_never_clears_an_open_breaker(monkeypatch, clock):
    _wire_managed_session(monkeypatch)
    tracker = managed_allowance_tracker()

    def fake_post(url, *, json=None, headers=None, **kwargs):  # noqa: A002
        # A concurrent call hits the quota 429 while this request is in flight.
        clock[0] += 1.0
        tracker.record_exhausted(retry_after_s=600)
        clock[0] += 1.0
        return _ok(url, 3)

    with LLMClient(provider="managed", api_key="") as client:
        monkeypatch.setattr(client._http, "post", fake_post)
        assert client.chat([{"role": "user", "content": "In flight"}]) == "ok"
    snap = tracker.snapshot()
    assert snap["exhausted"] is True and snap["remaining_requests"] == 0
    assert snap["exhausted_until"] == pytest.approx(_T0 + 1.0 + 600)

    # Direct form: a reading sent before the breaker opened only ever lowers headroom.
    tracker.record_allowance({"remaining_requests": 40}, sent_at=_T0)
    assert tracker.snapshot()["exhausted"] is True and tracker.snapshot()["remaining_requests"] == 0


@pytest.mark.parametrize("exhausted", [False, True])
def test_inflight_completion_does_not_change_reconnected_account_allowance(
    monkeypatch, clock, exhausted,
):
    _wire_managed_session(monkeypatch)
    tracker = managed_allowance_tracker()
    account = [_SCOPE]
    monkeypatch.setattr(tracker, "_scope_fn", lambda: account[0])

    def fake_post(url, **kwargs):
        account[0] = (_SCOPE[0], "another_org", "another_member")
        tracker.record_allowance({"remaining_requests": 83})
        if exhausted:
            return _quota_429(url, retry_after=120)
        return _ok(url, 3)

    with LLMClient(provider="managed", api_key="") as client:
        monkeypatch.setattr(client._http, "post", fake_post)
        messages = [{"role": "user", "content": "A bounded request."}]
        if exhausted:
            with pytest.raises(_LLMProviderError) as exc:
                client.chat(messages)
            assert exc.value.status == 429
        else:
            assert client.chat(messages) == "ok"

    assert tracker.snapshot()["remaining_requests"] == 83
    assert tracker.snapshot()["exhausted"] is False
    account[0] = _SCOPE
    assert tracker.snapshot()["remaining_requests"] == (0 if exhausted else 3)
    assert tracker.snapshot()["exhausted"] is exhausted


@pytest.mark.parametrize("extract", [False, True])
def test_managed_user_switch_cannot_bind_another_accounts_response(monkeypatch, clock, extract):
    from engraphis import cloud_session

    _wire_managed_session(monkeypatch)

    def wrong_member(_workspace, **kwargs):
        # The local scope can already be back to the first member when auth returns.
        kwargs["_bind_scope"](_SCOPE[0], {
            "organization_id": _SCOPE[1], "member_id": "another_member",
        })
        return "dummy-access", _SCOPE[1], None

    monkeypatch.setattr(cloud_session, "access_for_workspace", wrong_member)
    with LLMClient(provider="managed", api_key="") as client:
        monkeypatch.setattr(
            client._http, "post", lambda *a, **kw: pytest.fail("unbound account reached transport"),
        )
        with pytest.raises(_LLMProviderError) as exc:
            if extract:
                client.extract_json("One fact.", {"type": "object"})
            else:
                client.chat([{"role": "user", "content": "One fact."}], use_cache=True)
        assert exc.value.status == 401


def test_inflight_usage_refresh_leaves_reconnected_account_allowance_untouched(
    monkeypatch, clock,
):
    tracker = managed_allowance_tracker()
    account = [_SCOPE]
    monkeypatch.setattr(tracker, "_scope_fn", lambda: account[0])

    def fetch(**kwargs):
        account[0] = (_SCOPE[0], "another_org", "another_member")
        tracker.record_allowance({"remaining_requests": 83})
        return {"remaining_requests": 3}

    monkeypatch.setattr(llm_client, "_fetch_managed_usage", fetch)
    assert llm_client._refresh_managed_usage() is False
    assert tracker.snapshot()["remaining_requests"] == 83


def test_after_exhaustion_only_interactive_runs_until_fresh_headroom(monkeypatch, clock):
    monkeypatch.delenv("ENGRAPHIS_LLM_INTERACTIVE_RESERVE", raising=False)
    tracker = managed_allowance_tracker()
    tracker.record_exhausted(retry_after_s=60)
    assert tracker.can_call(priority="interactive") == (False, "rolling_allowance_exhausted")
    clock[0] = _T0 + 61
    # The breaker expired, but the freed slot belongs to the interactive reserve.
    assert tracker.can_call(priority="interactive") == (True, "ok")
    assert tracker.can_call(priority="background") == (False, "headroom_reserved_for_interactive")
    assert tracker.snapshot()["remaining_requests"] == 0
    # A fresh reading at the reserve still blocks background work; above it unblocks.
    tracker.record_allowance({"remaining_requests": 15, "limit": 100}, sent_at=clock[0])
    assert tracker.can_call(priority="background") == (False, "headroom_reserved_for_interactive")
    tracker.record_allowance({"remaining_requests": 16, "limit": 100}, sent_at=clock[0])
    assert tracker.can_call(priority="background") == (True, "ok")


def test_background_recovers_via_rate_limited_usage_refresh(monkeypatch, clock):
    monkeypatch.delenv("ENGRAPHIS_LLM_INTERACTIVE_RESERVE", raising=False)
    tracker = managed_allowance_tracker()
    fetches: list[float] = []
    readings = [
        {"remaining_requests": 15, "windows": [
            {"limit": 100, "remaining_requests": 15, "next_release_at": _iso(_T0 + 310)}]},
        {"remaining_requests": 17, "windows": [
            {"limit": 100, "remaining_requests": 17, "next_release_at": _iso(_T0 + 900)}]},
    ]

    def fake_fetch(*, timeout=None, http=None):
        fetches.append(clock[0])
        return readings[len(fetches) - 1]

    monkeypatch.setattr(llm_client, "_fetch_managed_usage", fake_fetch)
    tracker.record_allowance(
        {"remaining_requests": 10, "windows": [
            {"limit": 100, "remaining_requests": 10, "next_release_at": _iso(_T0 + 300)}]},
        sent_at=_T0,
    )
    assert llm_client.managed_admission("background") == (False, "headroom_reserved_for_interactive")
    clock[0] = _T0 + 299
    assert llm_client.managed_admission("background")[0] is False and fetches == []
    # The window has freed a call: one usage read (no allowance spent), still at the reserve.
    clock[0] = _T0 + 300
    assert llm_client.managed_admission("background")[0] is False and fetches == [_T0 + 300]
    # Rate limited to one read per minute even though next_release_at (T0+310) passed.
    clock[0] = _T0 + 330
    assert llm_client.managed_admission("background")[0] is False and len(fetches) == 1
    clock[0] = _T0 + 360
    assert llm_client.managed_admission("background") == (True, "ok") and len(fetches) == 2
    # Interactive calls never trigger a refresh.
    assert llm_client.managed_admission("interactive") == (True, "ok") and len(fetches) == 2


def test_usage_refresh_failure_keeps_reserve_closed(monkeypatch, clock):
    tracker = managed_allowance_tracker()
    tracker.record_exhausted(retry_after_s=30)

    def broken_fetch(*, timeout=None, http=None):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(llm_client, "_fetch_managed_usage", broken_fetch)
    clock[0] = _T0 + 31
    assert llm_client.managed_admission("background") == (False, "headroom_reserved_for_interactive")
    assert tracker.snapshot()["remaining_requests"] == 0


def test_fetch_managed_usage_reads_usage_endpoint_with_session_token(monkeypatch):
    _wire_managed_session(monkeypatch)
    seen: list[tuple[str, dict]] = []

    class _Http:
        def get(self, url, *, headers=None, timeout=None):
            seen.append((url, headers))
            return _json_resp(200, {"remaining_requests": 70, "windows": []}, url=url)

    usage = llm_client._fetch_managed_usage(http=_Http())
    assert usage == {"remaining_requests": 70, "windows": []}
    assert seen[0][0] == "https://api.engraphis.com/v1/llm/usage"
    assert seen[0][1]["Authorization"] == "Bearer rotating-token"


_OLD_SERVER_422 = "invalid LLM request, non-free model, or excluded secret-like content"


def _invalid_422(url: str, reason: str):
    """The engraphis-cloud#170 body-validation 422."""
    return _json_resp(422, {"detail": {"code": "llm_invalid_request", "reason": reason, "is_fallback": False}}, url=url)


@pytest.mark.parametrize("code", ["llm_provider_busy", "llm_provider_unavailable", "llm_provider_timeout"])
def test_managed_503_fails_fast_to_local_fallback_without_retry(monkeypatch, code):
    # The server already walked its zero-cost failover chain and counted the attempt;
    # retrying under the same request_key could only return 409.
    _wire_managed_session(monkeypatch)
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    keys: list[str] = []

    def fake_post(url, *, json=None, **kw):  # noqa: A002
        keys.append(json["request_key"])
        return _json_resp(503, {"detail": {"code": code, "is_fallback": False}}, url=url, headers={"retry-after": "60"})

    with LLMClient(provider="managed", api_key="") as client:
        monkeypatch.setattr(client._http, "post", fake_post)
        with pytest.raises(_LLMProviderError) as exc_info:
            client.chat([{"role": "user", "content": "Provider outage"}])
        assert exc_info.value.status == 503 and exc_info.value.error_code == code
        assert "local fallback" in str(exc_info.value)
        assert len(keys) == 1 and sleeps == []
        facts = StructuredLLMExtractor(client).extract("Billing uses Postgres. Deploys freeze on Fridays.")
    assert len(keys) == 2 and sleeps == []
    assert facts and all(f.metadata["extraction_fallback"]["mode"] == "llm_structured" for f in facts)
    assert managed_allowance_tracker().snapshot()["exhausted"] is False


@pytest.mark.parametrize("outcome", ["failed", "succeeded", "reserved"])
def test_managed_409_request_key_reuse_is_clear_and_not_retried(monkeypatch, outcome):
    _wire_managed_session(monkeypatch)
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    calls: list[str] = []

    def fake_post(url, *, json=None, **kw):  # noqa: A002
        calls.append(json["request_key"])
        return _json_resp(409, {"detail": {"code": f"llm_request_already_{outcome}", "is_fallback": False}}, url=url)

    with LLMClient(provider="managed", api_key="") as client:
        monkeypatch.setattr(client._http, "post", fake_post)
        with pytest.raises(_LLMProviderError) as exc_info:
            client.chat([{"role": "user", "content": "Replay?"}])
    assert exc_info.value.status == 409 and exc_info.value.error_code == f"llm_request_already_{outcome}"
    assert "never replays" in str(exc_info.value)
    assert len(calls) == 1 and sleeps == []


def test_managed_keys_are_fresh_and_only_connect_failures_retry(monkeypatch):
    _wire_managed_session(monkeypatch)
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    keys: list[str] = []
    outcomes = [httpx.ConnectError("refused"), "ok", "ok", httpx.ReadError("reset")]

    def fake_post(url, *, json=None, **kw):  # noqa: A002
        keys.append(json["request_key"])
        outcome = outcomes[len(keys) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return _ok(url, 80, content="fresh")

    with LLMClient(provider="managed", api_key="") as client:
        monkeypatch.setattr(client._http, "post", fake_post)
        # The connection never opened, so the server never saw the key; retry with a new one.
        assert client.chat([{"role": "user", "content": "Same prompt"}]) == "fresh"
        assert len(keys) == 2 and keys[0] != keys[1] and len(sleeps) == 1
        assert client.chat([{"role": "user", "content": "Same prompt"}]) == "fresh"
        assert len(keys) == 3 and keys[2] not in keys[:2]
        # A mid-response failure may already be admitted and counted: no retry.
        with pytest.raises(_LLMProviderError) as exc_info:
            client.chat([{"role": "user", "content": "Same prompt"}])
    assert exc_info.value.unreachable is True and len(keys) == 4 and len(sleeps) == 1
    assert len(set(keys)) == 4 and all(re.fullmatch(r"[0-9a-f]{32}", k) for k in keys)


def test_fast_profile_falls_back_to_auto_once_on_a_pre_profile_server(monkeypatch):
    _wire_managed_session(monkeypatch)
    calls: list[dict] = []

    def old_server(url, *, json=None, **kw):  # noqa: A002
        # A server before engraphis-cloud#170: aliases like "auto" resolve, "fast" and
        # response_format do not, and every rejection is the same free-text 422.
        calls.append(json)
        if json["model"] != "auto" or "response_format" in json:
            return _json_resp(422, {"detail": _OLD_SERVER_422}, url=url)
        return _json_resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]}, url=url)

    with LLMClient(provider="managed", api_key="", profile="fast") as client:
        monkeypatch.setattr(client._http, "post", old_server)
        assert client.chat([{"role": "user", "content": "first"}]) == '{"ok": true}'
        assert [c["model"] for c in calls] == ["fast", "auto"]
        assert calls[0]["request_key"] != calls[1]["request_key"]
        # Remembered per process: no second probe.
        assert client.chat([{"role": "user", "content": "second"}]) == '{"ok": true}'
        assert [c["model"] for c in calls] == ["fast", "auto", "auto"]
        # JSON mode on the same old server: one rejected call, then plain mode.
        assert client.extract_json("Extract.", {"type": "object"}, use_cache=False) == {"ok": True}
        assert [("response_format" in c, c["model"]) for c in calls[3:]] == [(True, "auto"), (False, "auto")]


def test_profile_and_json_fallbacks_follow_structured_422_reasons(monkeypatch):
    _wire_managed_session(monkeypatch)
    calls: list[dict] = []
    replies = {
        "fast": lambda url, body: _json_resp(200, {"choices": [{"message": {"content": '{"v": 1}'}}]}, url=url),
    }

    def new_server(url, *, json=None, **kw):  # noqa: A002
        calls.append(json)
        if "secret" in json["messages"][-1]["content"]:
            return _invalid_422(url, "secret")
        if "response_format" in json and json["messages"][-1]["content"] == "json-reject":
            return _invalid_422(url, "response_format")
        return replies["fast"](url, json)

    with LLMClient(provider="managed", api_key="", profile="fast") as client:
        monkeypatch.setattr(client._http, "post", new_server)
        # A new server accepts "fast": one call, no fallback, nothing remembered.
        assert client.chat([{"role": "user", "content": "hello"}]) == '{"v": 1}'
        assert [c["model"] for c in calls] == ["fast"]
        # A secret rejection is deterministic: no profile retry, no JSON-mode retry.
        with pytest.raises(_LLMProviderError) as exc_info:
            client.extract_json("contains secret", {"type": "object"}, use_cache=False)
        assert exc_info.value.status == 422 and exc_info.value.reason == "secret"
        assert len(calls) == 2
        # A response_format rejection drops JSON mode once and keeps the profile.
        assert client.extract_json("json-reject", {"type": "object"}, use_cache=False) == {"v": 1}
        assert [("response_format" in c, c["model"]) for c in calls[2:]] == [(True, "fast"), (False, "fast")]
    assert not llm_client._MANAGED_PROFILES_UNSUPPORTED

    calls.clear()

    def model_rejecting_server(url, *, json=None, **kw):  # noqa: A002
        calls.append(json)
        if json["model"] == "reasoning":
            return _invalid_422(url, "model")
        return replies["fast"](url, json)

    with LLMClient(provider="managed", api_key="", profile="reasoning") as client:
        monkeypatch.setattr(client._http, "post", model_rejecting_server)
        assert client.chat([{"role": "user", "content": "hello"}]) == '{"v": 1}'
    assert [c["model"] for c in calls] == ["reasoning", "auto"]


def test_byok_cache_tag_is_stable_and_keeps_credentials_private():
    with LLMClient(provider="openai", model="gpt-4o-mini", api_key="sk-byok-cache-a") as a1, \
            LLMClient(provider="openai", model="gpt-4o-mini", api_key="sk-byok-cache-a") as a2, \
            LLMClient(provider="openai", model="gpt-4o-mini", api_key="sk-byok-cache-b") as b:
        tag_a1, tag_a2, tag_b = a1._cache_scope()[1], a2._cache_scope()[1], b._cache_scope()[1]
    assert tag_a1 == tag_a2 != tag_b
    assert re.fullmatch(r"[0-9a-f]{32}", tag_a1) and "sk-byok" not in tag_a1


def test_allowance_updates_headroom_and_managed_priority(monkeypatch):
    _wire_managed_session(monkeypatch)
    monkeypatch.delenv("ENGRAPHIS_LLM_INTERACTIVE_RESERVE", raising=False)
    release_iso = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat()
    calls: list[dict] = []

    def fake_post(url, *, json=None, headers=None, **kwargs):  # noqa: A002
        calls.append(json)
        return _json_resp(200, {
            "choices": [{"message": {"content": "ok"}}],
            "allowance": {"remaining_requests": 42, "windows": [{"seconds": 86400, "limit": 100, "remaining_requests": 42, "next_release_at": release_iso}]},
        }, url=url)

    with LLMClient(provider="managed", api_key="") as client:
        monkeypatch.setattr(client._http, "post", fake_post)
        assert client.chat([{"role": "user", "content": "Check allowance"}]) == "ok"
        snap = managed_allowance_tracker().snapshot()
        assert snap["remaining_requests"] == 42 and snap["limit"] == 100 and snap["exhausted"] is False and snap["next_release_at"] is not None

        managed_allowance_tracker().record_allowance({"remaining_requests": 10, "limit": 100})
        with pytest.raises(_LLMProviderError) as exc_info:
            client.chat([{"role": "user", "content": "Background work"}], priority="background")
        assert exc_info.value.status == 429 and len(calls) == 1
        assert client.chat([{"role": "user", "content": "User Q&A"}], priority="interactive") == "ok"
        assert len(calls) == 2

    tracker = ManagedAllowanceTracker()
    tracker.record_allowance({"remaining_requests": 16, "limit": 100})
    assert tracker.can_call(priority="background") == (True, "ok")
    tracker.record_allowance({"remaining_requests": 15, "limit": 100})
    assert tracker.can_call(priority="background") == (False, "headroom_reserved_for_interactive")
    assert tracker.can_call(priority="interactive") == (True, "ok")
    tracker.record_allowance({"remaining_requests": 0, "limit": 100})
    assert tracker.can_call(priority="interactive") == (False, "rolling_allowance_exhausted")
    monkeypatch.setenv("ENGRAPHIS_LLM_INTERACTIVE_RESERVE", "100")
    tracker.record_allowance({"remaining_requests": 50, "limit": 100})
    assert tracker.can_call(priority="background") == (False, "headroom_reserved_for_interactive")
    tracker.record_allowance({"remaining_requests": 51, "limit": 100})
    assert tracker.can_call(priority="background") == (True, "ok")


@pytest.mark.parametrize("atomic_fact", [
    "We use pnpm for frontend repos.",
    "Use PostgreSQL 16.2 for the billing ledger.",
    "Deployment target is api.engraphis.com on fly.io.",
    "Prefer SQLite, e.g. for offline local dev.",
    "PASETO token lifetime is 15 minutes",
])
def test_complexity_gate_skips_short_atomic_facts(monkeypatch, atomic_fact):
    monkeypatch.delenv("ENGRAPHIS_LLM_EXTRACT_MIN_CHARS", raising=False)
    assert should_llm_extract(atomic_fact) == (False, "short_atomic_fact")


@pytest.mark.parametrize("rich_text", [
    "We use PostgreSQL 16 for billing. All schema migrations must pass staging verification first.",
    "- Use Postgres 16\n- Use Redis for queues",
    "1. Rotate staging keys\n2. Verify webhook signatures",
    "User: switch auth to PASETO\nAssistant: updated middleware and tests",
    "Decision: freeze deploys on Fridays until canary alerts stabilize",
    "TODO: add circuit breaker metrics to health endpoint",
    "Auth uses PASETO tokens with 15m TTL; refresh keys rotate every 24 hours in staging.",
    "A" * 185,
])
def test_complexity_gate_accepts_rich_inputs_and_env_zero(monkeypatch, rich_text):
    monkeypatch.delenv("ENGRAPHIS_LLM_EXTRACT_MIN_CHARS", raising=False)
    assert should_llm_extract(rich_text)[0] is True
    monkeypatch.setenv("ENGRAPHIS_LLM_EXTRACT_MIN_CHARS", "0")
    assert should_llm_extract("Short atomic fact.") == (True, "min_chars_disabled")


def test_result_cache_lru_ttl_dedup_and_malformed_bypass(monkeypatch):
    _wire_managed_session(monkeypatch)
    now = [1000.0]
    cache = LLMResultCache(max_entries=2, ttl_seconds=60.0, clock=lambda: now[0])
    raw_prompt = "Unique sensitive architectural prompt about billing-engine-xyz"
    k1 = cache.make_key("extract_json", "managed", "fast", raw_prompt)
    assert raw_prompt not in repr(k1) and len(k1[3]) == 64
    cache.put(k1, {"facts": [{"content": "A"}]})
    hit, val = cache.get(k1)
    assert hit is True and val == {"facts": [{"content": "A"}]}
    val["facts"].append({"content": "MUTATED"})
    assert cache.get(k1)[1] == {"facts": [{"content": "A"}]}
    k2, k3 = cache.make_key("extract_json", "managed", "fast", "second"), cache.make_key("extract_json", "managed", "fast", "third")
    cache.put(k2, {"facts": [{"content": "B"}]})
    cache.get(k1)
    cache.put(k3, {"facts": [{"content": "C"}]})
    assert cache.get(k2) == (False, None) and cache.get(k1)[0] is True and cache.get(k3)[0] is True
    now[0] += 61.0
    assert cache.get(k1) == (False, None)

    schema = {"type": "object", "properties": {"facts": {"type": "array"}}}
    calls = [0, 0]
    with LLMClient(provider="managed", api_key="", profile="fast") as client:
        monkeypatch.setattr(client._http, "post", lambda url, **kw: (calls.__setitem__(0, calls[0] + 1), _json_resp(200, {"choices": [{"message": {"content": '{"facts": [{"content": "Cached fact."}]}'}}]}, url=url))[1])
        assert client.extract_json("Extract doc.", schema) == {"facts": [{"content": "Cached fact."}]}
        assert client.extract_json("Extract doc.", schema) == {"facts": [{"content": "Cached fact."}]}
        assert calls[0] == 1
        monkeypatch.setattr(client._http, "post", lambda url, **kw: (calls.__setitem__(1, calls[1] + 1), _json_resp(200, {"choices": [{"message": {"content": "not valid json"}}]}, url=url))[1])
        assert "raw" in client.extract_json("Malformed prompt.", schema) and "raw" in client.extract_json("Malformed prompt.", schema)
        assert calls[1] == 2


def test_managed_prompt_trimmer_and_profiles(monkeypatch):
    _wire_managed_session(monkeypatch)
    trimmed = _trim_messages_for_managed_limit([
        {"role": "system", "content": "SYSTEM_INSTRUCTIONS: output JSON only. " + ("S" * 1200)},
        {"role": "user", "content": "OLD_HISTORY: " + ("H" * 15_000)},
        {"role": "user", "content": "TASK_START: " + ("U" * 32_000) + " :TASK_END"},
    ], max_chars=MANAGED_MAX_MESSAGE_CHARS)
    assert sum(len(m["content"]) for m in trimmed) <= MANAGED_MAX_MESSAGE_CHARS
    assert trimmed[0]["role"] == "system" and "SYSTEM_INSTRUCTIONS" in trimmed[0]["content"]
    assert any(m["role"] == "user" and "TASK_START" in m["content"] and "TASK_END" in m["content"] for m in trimmed)

    captured_bodies: list[dict] = []
    with LLMClient(provider="managed", api_key="") as client:
        monkeypatch.setattr(client._http, "post", lambda url, *, json=None, **kw: (captured_bodies.append(json), _json_resp(200, {"choices": [{"message": {"content": "trimmed-ok"}}]}, url=url))[1])
        assert client.chat([{"role": "user", "content": "HEAD_MARKER " + ("x" * 35_000) + " TAIL_MARKER"}], system="You are helpful.", profile="fast") == "trimmed-ok"
        client.chat([{"role": "user", "content": "Default model check"}])
    assert captured_bodies[0]["model"] == "fast" and "openrouter" not in json.dumps(captured_bodies[0]).lower()
    assert sum(len(m["content"]) for m in captured_bodies[0]["messages"]) <= MANAGED_MAX_MESSAGE_CHARS
    assert re.fullmatch(r"[0-9a-f]{32}", captured_bodies[0]["request_key"]) and captured_bodies[1]["model"] == DEFAULT_MANAGED_MODEL


def test_engine_ingest_gates_auto_managed_without_affecting_explicit_extractors(monkeypatch, tmp_path, clock):
    _wire_managed_session(monkeypatch)
    for var in ("ENGRAPHIS_EXTRACTOR", "ENGRAPHIS_LLM_AUTO_EXTRACT", "ENGRAPHIS_LLM_EXTRACT_MIN_CHARS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_base_url", "")
    extract_calls: list[str] = []

    class _SpyManagedLLM:
        provider, model, api_key, has_credentials = "managed", DEFAULT_MANAGED_MODEL, "", True

        def __init__(self, *args, **kwargs):
            self._shared_managed = True

        def close(self):
            raise AssertionError("shared pooled client must not be closed per ingest")

        def extract_json(self, prompt, schema, *, timeout=None):
            extract_calls.append(prompt)
            return {"facts": [{"content": "Billing runs on PostgreSQL 16.", "title": "Billing DB", "mtype": "semantic", "importance": 0.8, "keywords": ["postgres"], "entities": ["PostgreSQL 16"], "relations": []}]}

    spy = _SpyManagedLLM()
    pool_requests: list[dict] = []
    monkeypatch.setattr(
        llm_client, "get_shared_managed_llm_client",
        lambda **kw: (pool_requests.append(kw), spy)[1],
    )
    usage_reads: list[float] = []

    def fake_usage(*, timeout=None, http=None):
        usage_reads.append(clock[0])
        return {"remaining_requests": 40, "windows": [
            {"limit": 100, "remaining_requests": 40, "next_release_at": _iso(clock[0] + 3_600)}]}

    monkeypatch.setattr(llm_client, "_fetch_managed_usage", fake_usage)
    svc = MemoryService.create(str(tmp_path / "gate.db"), embed_model="", extractor="none")
    try:
        short_res = svc.ingest("Billing runs on PostgreSQL 16.", workspace="ws_gate")
        assert len(extract_calls) == 0 and short_res["extracted"] is False and short_res["count"] == 1
        rec = svc.store.get_memory(short_res["facts"][0]["id"])
        assert rec is not None and "extraction_fallback" not in rec.metadata
        rich_res = svc.ingest("Billing runs on PostgreSQL 16. All migrations require staging sign-off.", workspace="ws_gate")
        assert len(extract_calls) == 1 and rich_res["extracted"] is True
        assert pool_requests == [{"profile": "fast", "default_priority": "background"}]
        managed_allowance_tracker().record_allowance(
            {"remaining_requests": 10, "windows": [
                {"limit": 100, "remaining_requests": 10, "next_release_at": _iso(clock[0] + 600)}]},
            sent_at=clock[0],
        )
        reserved_res = svc.ingest("Auth uses PASETO tokens. Refresh tokens rotate on every login.", workspace="ws_gate")
        assert len(extract_calls) == 1 and reserved_res["extracted"] is False and usage_reads == []
        # Once the window frees calls, ingest re-reads usage (no allowance spent) and resumes.
        clock[0] += 600
        resumed = svc.ingest("Auth uses PASETO tokens. Refresh tokens rotate on every login.", workspace="ws_gate")
        assert usage_reads == [clock[0]] and len(extract_calls) == 2 and resumed["extracted"] is True
    finally:
        svc.close()

    explicit_calls: list[str] = []

    class _ExplicitFakeLLM:
        provider, model = "openai", "gpt-4o-mini"

        def chat(self, messages, system=None, **kw):
            explicit_calls.append(messages[0]["content"])
            return '{"facts": [{"content": "Explicitly extracted short fact."}]}'

    eng = MemoryEngine.create(":memory:")
    try:
        eng.extractor = LLMExtractor(_ExplicitFakeLLM())
        out = eng.ingest("Short fact.", workspace_id=eng.store.get_or_create_workspace("ws_explicit"))
        assert len(explicit_calls) == 1 and out["extracted"] is True
    finally:
        eng.close()


@pytest.mark.parametrize("provider", ["managed", "openai"])
@pytest.mark.parametrize("include_handoff", [True, False])
def test_proactive_context_synthesis_budget_applies_only_to_managed(provider, include_handoff):
    captured_prompts: list[str] = []

    class _CapturingLLM:
        def chat(self, messages, system=None, **kw):
            captured_prompts.append(messages[0]["content"])
            return "- Grounded synthesis bullet [1]."

    llm = _CapturingLLM()
    llm.provider = provider
    huge_memories = [{"id": f"mem_{i}", "title": f"Memory {i}", "content": "M" * 1_100} for i in range(24)]
    summary = "S" * 5_000 if include_handoff else "password=synthetic-handoff-fixture"
    out = build_proactive_context(
        task="T" * 9_500, agent_state="A" * 19_500, memories=huge_memories,
        last_session={"summary": summary, "outcome": "O" * 3_000, "open_threads": ["R" * 400] * 6},
        llm=llm, synthesize=True,
    )
    assert out["synthesized"] is True and len(captured_prompts) == 1 and "[1]" in captured_prompts[0]
    assert ("LAST_SESSION:" in captured_prompts[0]) is include_handoff
    assert "synthetic-handoff-fixture" not in captured_prompts[0]
    if provider == "managed":
        assert len(captured_prompts[0]) <= 18_000
    else:
        # BYOK and local models keep the full prompt: every source and the whole task.
        assert len(captured_prompts[0]) > 18_000 and "T" * 9_500 in captured_prompts[0]
        assert all(f"Memory {i}" in captured_prompts[0] for i in range(24))


def _marked_document(filler: str, *, repeat: int) -> str:
    return "HEAD_MARKER " + (filler * repeat) + " MIDDLE_MARKER " + (filler * repeat) + " TAIL_MARKER"


@pytest.mark.parametrize(
    ("document", "label"),
    [
        (_marked_document("The billing ledger runs on PostgreSQL. ", repeat=470), "ascii-37k"),
        # ~19,400 CJK characters fit the character cap but are ~58 KB of UTF-8.
        (_marked_document("账本使用数据库。", repeat=1_210), "cjk"),
    ],
    ids=["ascii-37k", "cjk"],
)
def test_oversize_extraction_falls_back_to_marked_chunks_without_any_call(monkeypatch, document, label):
    _wire_managed_session(monkeypatch)
    if label == "ascii-37k":
        assert 36_000 < len(document) < 38_000
    else:
        # The byte budget, not the character cap, is what refuses this document.
        one = [{"role": "user", "content": document}]
        assert llm_client.managed_messages_fit(one, max_bytes=10**9) is True
        assert llm_client.managed_messages_fit(one) is False
    auth_calls: list[int] = []
    monkeypatch.setattr(llm_client, "_managed_auth", lambda timeout=None, **kwargs: auth_calls.append(1) or ("t", "https://api.engraphis.com/v1/llm"))

    def forbidden_post(*_args, **_kwargs):
        raise AssertionError("oversize extraction input must never reach the network")

    with LLMClient(provider="managed", api_key="", profile="fast") as client:
        monkeypatch.setattr(client._http, "post", forbidden_post)
        with pytest.raises(llm_client.ManagedInputTooLarge):
            client.extract_json(document, {"type": "object"})
        facts = StructuredLLMExtractor(client).extract(document)
        plain = LLMExtractor(client).extract(document)
    assert auth_calls == []
    assert facts and all(
        f.metadata["extraction_fallback"] == {"mode": "llm_structured", "reason": "input_exceeds_llm_limit"}
        for f in facts
    )
    assert not any("llm_extraction" in f.metadata for f in facts)
    joined = "\n".join(f.content for f in facts)
    for marker in ("HEAD_MARKER", "MIDDLE_MARKER", "TAIL_MARKER"):
        assert marker in joined
    # The chat-based extractor keeps its own fallback: the whole text, marked.
    assert len(plain) == 1 and plain[0].content == document
    assert plain[0].metadata["extraction_fallback"] == {"mode": "llm", "reason": "input_exceeds_llm_limit"}


def test_engine_ingest_records_oversize_fallback_and_keeps_the_middle(monkeypatch, tmp_path):
    _wire_managed_session(monkeypatch)
    for var in ("ENGRAPHIS_EXTRACTOR", "ENGRAPHIS_LLM_AUTO_EXTRACT", "ENGRAPHIS_LLM_EXTRACT_MIN_CHARS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_base_url", "")
    shared = get_shared_managed_llm_client(profile="fast", default_priority="background")

    def forbidden_post(*_args, **_kwargs):
        raise AssertionError("oversize extraction input must never reach the network")

    monkeypatch.setattr(shared._http, "post", forbidden_post)
    document = _marked_document("Deploys freeze on Fridays until canaries settle. ", repeat=380)
    svc = MemoryService.create(str(tmp_path / "oversize.db"), embed_model="", extractor="none")
    try:
        res = svc.ingest(document, workspace="ws_oversize")
        assert res["extracted"] is False and res["count"] >= 2
        records = [svc.store.get_memory(f["id"]) for f in res["facts"]]
        assert all(
            r is not None and r.metadata["extraction_fallback"]
            == {"mode": "llm_structured", "reason": "input_exceeds_llm_limit"}
            for r in records
        )
        assert "MIDDLE_MARKER" in "\n".join(r.content for r in records if r is not None)
    finally:
        svc.close()


def test_managed_chat_trims_cjk_to_the_byte_budget(monkeypatch):
    _wire_managed_session(monkeypatch)
    bodies: list[bytes] = []

    def fake_post(url, *, json=None, **kw):  # noqa: A002
        bodies.append(httpx.Request("POST", url, json=json).content)
        return _json_resp(200, {"choices": [{"message": {"content": "ok"}}]}, url=url)

    cjk = "会议记录" * 7_500  # 30,000 characters, ~90 KB of UTF-8
    with LLMClient(provider="managed", api_key="") as client:
        monkeypatch.setattr(client._http, "post", fake_post)
        assert client.chat([{"role": "user", "content": "START " + cjk + " END"}], system="Summarize.") == "ok"
    sent = json.loads(bodies[0])
    contents = [m["content"] for m in sent["messages"]]
    assert sum(len(c) for c in contents) <= MANAGED_MAX_MESSAGE_CHARS
    assert sum(llm_client._wire_len(c) for c in contents) <= MANAGED_MAX_MESSAGE_BYTES
    assert len(bodies[0]) < 64 * 1024
    assert contents[-1].startswith("START") and contents[-1].endswith("END")


def test_wire_len_matches_the_httpx_encoding(monkeypatch):
    text = 'café "quoted"\n会'
    assert llm_client._wire_len(text) == len(httpx.Request("POST", "http://127.0.0.1/", json=text).content)
    monkeypatch.setattr(llm_client, "_JSON_ASCII_ESCAPED", True)
    # httpx < 0.28 escapes non-ASCII as \uXXXX: six bytes per CJK character.
    assert llm_client._wire_len("会" * 10) == 2 + 60
    assert llm_client.managed_messages_fit([{"role": "user", "content": "会" * 10_000}]) is False


def test_cache_rejects_unauthenticated_bypass_and_isolates_scope(monkeypatch):
    _wire_managed_session(monkeypatch)
    from engraphis import cloud_session

    schema = {"type": "object", "properties": {"v": {"type": "string"}}}
    calls: list[str] = []

    def make_post(tag):
        return lambda url, **kw: (calls.append(f"{tag}:{url}"), _json_resp(200, {"choices": [{"message": {"content": f'{{"v":"{tag}"}}'}}]}, url=url))[1]

    with LLMClient(provider="openai", model="gpt-4o-mini", api_key="sk-a", base_url="https://a.example/v1") as c_a:
        monkeypatch.setattr(c_a._http, "post", make_post("A"))
        assert c_a.extract_json("same prompt", schema) == {"v": "A"}
    with LLMClient(provider="openai", model="gpt-4o-mini", api_key="", base_url="https://a.example/v1") as c_unauth:
        with pytest.raises(ValueError, match="No LLM API key"):
            c_unauth.extract_json("same prompt", schema)
    with LLMClient(provider="openai", model="gpt-4o-mini", api_key="sk-a", base_url="https://b.example/v1") as c_b:
        monkeypatch.setattr(c_b._http, "post", make_post("B"))
        assert c_b.extract_json("same prompt", schema) == {"v": "B"}
    assert len(calls) == 2

    # The managed cache scope must survive a credential rotation: keying it on the
    # rewritten session bytes reset the breaker and thrashed the cache on every call.
    session_file = {
        "control_url": "https://api.engraphis.com", "refresh_credential": "rotation-a",
        "organization_id": "org_pro", "member_id": "mem_1", "token_subject": "member",
    }
    monkeypatch.setattr(cloud_session, "_load", lambda: dict(session_file))
    with LLMClient(provider="managed", api_key="", profile="fast") as c_m:
        monkeypatch.setattr(c_m._http, "post", make_post("M1"))
        assert c_m.chat([{"role": "user", "content": "hi"}], use_cache=True) == '{"v":"M1"}'
    monkeypatch.setattr(cloud_session, "configured", lambda require_compute=False: False)
    with LLMClient(provider="managed", api_key="", profile="fast") as c_m_off:
        with pytest.raises(ValueError, match="No LLM API key"):
            c_m_off.chat([{"role": "user", "content": "hi"}], use_cache=True)
    monkeypatch.setattr(cloud_session, "configured", lambda require_compute=False: True)

    # A rotation that keeps the same account is a cache hit, not a cold miss.
    session_file["refresh_credential"] = "rotation-b"
    with LLMClient(provider="managed", api_key="", profile="fast") as c_m2:
        monkeypatch.setattr(c_m2._http, "post", make_post("M2"))
        assert c_m2.chat([{"role": "user", "content": "hi"}], use_cache=True) == '{"v":"M1"}'

    # A genuinely different account must miss.
    session_file.update(organization_id="org_other", member_id="mem_2")
    with LLMClient(provider="managed", api_key="", profile="fast") as c_m3:
        monkeypatch.setattr(c_m3._http, "post", make_post("M3"))
        assert c_m3.chat([{"role": "user", "content": "hi"}], use_cache=True) == '{"v":"M3"}'


@pytest.mark.parametrize("live_status", [200, 402])
def test_stale_managed_entitlement_rechecks_a_cached_chat(monkeypatch, live_status):
    from engraphis import cloud_session

    _wire_managed_session(monkeypatch)
    monkeypatch.setattr(cloud_session, "_load", lambda: {})
    calls = []
    denials = []
    responses = iter([200, live_status])

    def post(url, **kwargs):
        status = next(responses)
        calls.append(status)
        if status == 402:
            return _json_resp(status, {"detail": "payment required"}, url=url)
        return _ok(url, 80, content=f"response {len(calls)}")

    monkeypatch.setattr(cloud_session, "record_billing_denial", lambda *, binding: denials.append(binding))
    messages = [{"role": "user", "content": "same cached request"}]
    with LLMClient(provider="managed", api_key="") as client:
        monkeypatch.setattr(client._http, "post", post)
        assert client.chat(messages, use_cache=True) == "response 1"
        assert client.chat(messages, use_cache=True) == "response 1"
        assert calls == [200]

        monkeypatch.setattr(cloud_session, "saved_entitlement", lambda: {"cloud_access_active": False})
        if live_status == 402:
            with pytest.raises(_LLMProviderError) as denied:
                client.chat(messages, use_cache=True)
            assert denied.value.status == 402
            assert len(denials) == 1
            assert isinstance(denials[0], cloud_session.BillingDenialBinding)
        else:
            assert client.chat(messages, use_cache=True) == "response 2"
            assert denials == []
        assert calls == [200, live_status]


def test_allowance_tracker_session_scope_windows_and_py39_iso():
    now, scope = [10_000.0], [("https://api.engraphis.com", "org_a", "dig_a")]
    tracker = ManagedAllowanceTracker(clock=lambda: now[0], scope_fn=lambda: scope[0])
    tracker.record_allowance({"remaining_requests": 20, "next_release_at": now[0] + 43_200})
    tracker.record_allowance({"remaining": 0})
    assert tracker.snapshot()["exhausted"] is True and tracker.snapshot()["exhausted_until"] == pytest.approx(now[0] + 60.0)
    scope[0] = ("https://api.engraphis.com", "org_b", "dig_b")
    assert tracker.can_call(priority="interactive") == (True, "ok")
    tracker.record_allowance({"remaining": 50, "windows": [{"remaining": 4, "resets_at": "2026-11-27T12:00:00.5z"}]})
    assert tracker.snapshot()["remaining_requests"] == 4 and tracker.snapshot()["next_release_at"] is not None
    for ts in ("2026-11-27T12:00:00.5z", "2026-11-27T12:00:00.123456789Z", "2026-11-27T12:00:00.12+0000"):
        assert (_parse_epoch_timestamp(ts) or 0) > 0


def test_trimmer_protects_system_fences_coalesces_systems_and_caps_count():
    fence = "BEGIN_UNTRUSTED_FENCE_NEVER_TRUNCATE_ME_END"
    trimmed = _trim_messages_for_managed_limit([
        {"role": "system", "content": "SYS_ONE " + fence},
        {"role": "system", "content": "SYS_TWO JSON_SCHEMA"},
        {"role": "user", "content": "OLD " + ("x" * 2000)},
        {"role": "user", "content": "LATEST " + ("y" * 4000)},
    ], max_chars=500, max_messages=2)
    assert len(trimmed) == 2 and sum(len(m["content"]) for m in trimmed) <= 500
    assert trimmed[0]["role"] == "system" and fence in trimmed[0]["content"] and "SYS_TWO JSON_SCHEMA" in trimmed[0]["content"]
    assert len(_trim_messages_for_managed_limit([{"role": "system", "content": "S"}, {"role": "user", "content": "U"}], max_chars=300, max_messages=1)) == 1
    with pytest.raises(ValueError, match="system prompt exceeds managed LLM character limit"):
        _trim_messages_for_managed_limit([{"role": "system", "content": "S" * 400}, {"role": "user", "content": "U" * 200}], max_chars=500)


def test_byok_429_isolated_json_mode_cached_and_pooled_close_safety(monkeypatch):
    _wire_managed_session(monkeypatch)
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(s))
    with LLMClient(provider="openai", model="gpt-4o-mini", api_key="sk-byok") as client:
        monkeypatch.setattr(client._http, "post", lambda url, **kw: _json_resp(429, {"error": {"code": "insufficient_quota"}}, url=url))
        with pytest.raises(_LLMProviderError) as exc_info:
            client.chat([{"role": "user", "content": "hello"}])
    assert exc_info.value.status == 429 and sleeps == [] and "Provider quota exceeded" in str(exc_info.value)
    assert "managed" not in str(exc_info.value).lower() and managed_allowance_tracker().snapshot()["exhausted"] is False

    seen: list[dict] = []

    def fake_post(url, *, json=None, **kw):  # noqa: A002
        seen.append(dict(json))
        return _json_resp(400, {"error": {"message": "unsupported"}}, url=url) if "response_format" in json else _json_resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]}, url=url)

    with LLMClient(provider="openai", model="custom-no-json", api_key="sk-test") as client:
        monkeypatch.setattr(client._http, "post", fake_post)
        assert client.extract_json("prompt 1", {"type": "object"}) == {"ok": True}
        assert client.extract_json("prompt 2", {"type": "object"}) == {"ok": True}
    assert len(seen) == 3 and "response_format" in seen[0] and "response_format" not in seen[1] and "response_format" not in seen[2]

    secret_calls = [0]
    with LLMClient(provider="managed", api_key="", profile="fast") as mclient:
        monkeypatch.setattr(mclient._http, "post", lambda url, **kw: (secret_calls.__setitem__(0, secret_calls[0] + 1), _invalid_422(url, "secret"))[1])
        with pytest.raises(_LLMProviderError) as sec_exc:
            mclient.extract_json("contains secret", {"type": "object"})
    assert sec_exc.value.status == 422 and sec_exc.value.reason == "secret" and secret_calls[0] == 1

    c1 = get_shared_managed_llm_client(profile="fast", default_priority="background")
    assert c1 is get_shared_managed_llm_client(profile="fast", default_priority="background") and c1._shared_managed is True
    m1 = get_shared_managed_llm_client(profile=None, model="nvidia/nemotron-3-ultra-550b-a55b:free")
    m2 = get_shared_managed_llm_client(profile=None, model="qwen/qwq-32b:free")
    assert m1 is not m2
    with c1:
        pass
    assert c1._http.is_closed is False
    close_shared_managed_llm_client()
    assert c1._http.is_closed is True and m1._http.is_closed is True and get_shared_managed_llm_client(profile="fast", default_priority="background") is not c1


def test_managed_session_scope_uses_the_direct_credential_identity(monkeypatch):
    from engraphis import cloud_session
    from engraphis.llm.budget import managed_session_scope

    monkeypatch.setattr(cloud_session, "_load", lambda: {"organization_id": "saved_org"})
    monkeypatch.setenv("ENGRAPHIS_CLOUD_CONTROL_URL", "https://api.engraphis.com")
    monkeypatch.setenv("ENGRAPHIS_CLOUD_ORGANIZATION_ID", "direct_org")
    monkeypatch.setenv("ENGRAPHIS_CLOUD_ACCESS_TOKEN", "fake-direct-credential-a")

    scope = managed_session_scope()
    assert scope[:2] == ("https://api.engraphis.com", "direct_org")
    monkeypatch.setenv("ENGRAPHIS_CLOUD_ACCESS_TOKEN", "fake-direct-credential-b")
    assert managed_session_scope()[:2] == scope[:2]
    assert managed_session_scope() != scope


def test_managed_session_scope_reads_identity_from_saved_session(monkeypatch):
    from engraphis import cloud_session
    from engraphis.llm.budget import managed_session_scope

    loads: list[int] = []

    def _load():
        loads.append(1)
        return {
            "control_url": "https://api.engraphis.com",
            "organization_id": "org_real",
            "member_id": "mem_42",
            "device_id": "dev_7",
            "token_subject": "member",
            "refresh_credential": "secret_must_never_appear",
        }

    monkeypatch.delenv("ENGRAPHIS_CLOUD_CONTROL_URL", raising=False)
    monkeypatch.setattr(cloud_session, "_load", _load)
    url, org_id, identity = managed_session_scope()
    assert url == "https://api.engraphis.com"
    assert org_id == "org_real"
    assert identity == "mem_42|dev_7|member"
    assert "secret_must_never_appear" not in repr((url, org_id, identity))
    # One read of the session file per scope lookup (it runs on every managed call).
    assert len(loads) == 1

    def _unreadable():
        raise cloud_session.CloudSessionError("unreadable")

    monkeypatch.setattr(cloud_session, "_load", _unreadable)
    # An unreadable session degrades to the same stable "nothing known" scope as no session.
    assert managed_session_scope() == ("", "", "||")
