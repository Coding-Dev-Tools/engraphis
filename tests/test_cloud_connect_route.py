"""Tests for the dashboard's POST /api/cloud/connect route."""
from __future__ import annotations

import json
import subprocess

import pytest

pytest.importorskip("fastapi", reason="full-stack extra not installed")
pytest.importorskip("httpx", reason="httpx not installed")

from fastapi.testclient import TestClient

from engraphis import device_connect
from engraphis.config import settings
from engraphis.routes import v2_api
from tests.test_dashboard_auth_placement import (
    SCRIPT as LEDGER,
    _ledger_declaration,
    _section,
    requires_node,
)


def _app(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "test.db"))
    monkeypatch.setattr(settings, "embed_model", "")
    monkeypatch.setattr(settings, "embed_dim", 384)
    monkeypatch.setattr(settings, "allowed_workspaces", [])
    monkeypatch.setattr(settings, "api_token", "")
    from engraphis.dashboard_app import create_app

    return create_app()


def test_cloud_connect_missing_token_fails(monkeypatch, tmp_path):
    app = _app(monkeypatch, tmp_path)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        resp = client.post("/api/cloud/connect", json={})
        assert resp.status_code == 422


@pytest.mark.parametrize("status", [400, 401, 402, 422, 503])
def test_cloud_connect_error_propagation(monkeypatch, tmp_path, status):
    app = _app(monkeypatch, tmp_path)

    def fake_connect(*args, **kwargs):
        raise device_connect.DeviceConnectError(
            f"Simulated connect error ({status}).",
            status=status,
        )

    monkeypatch.setattr(device_connect, "connect", fake_connect)

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        resp = client.post(
            "/api/cloud/connect",
            json={"token": "engr_ct_expiredtoken1234567890"},
        )
        assert resp.status_code == status
        assert resp.headers.get("cache-control") == "no-store"
        assert str(status) in resp.json()["detail"]["error"]


def test_cloud_connect_409_sanitizes_filesystem_paths(monkeypatch, tmp_path):
    app = _app(monkeypatch, tmp_path)

    def fake_connect(*args, **kwargs):
        raise device_connect.DeviceConnectError(
            r"The saved client identity has unsafe filesystem permissions. Remove C:\Users\secret\client_identity.json.",
            status=409,
        )

    monkeypatch.setattr(device_connect, "connect", fake_connect)

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        resp = client.post(
            "/api/cloud/connect",
            json={"token": "engr_ct_validtoken1234567890"},
        )
        assert resp.status_code == 409
        assert "client_identity.json" not in resp.text
        assert "secret" not in resp.text


def test_cloud_connect_overlong_token_not_echoed_in_422(monkeypatch, tmp_path):
    app = _app(monkeypatch, tmp_path)
    secret_token = "engr_ct_" + ("S" * 520)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        resp = client.post("/api/cloud/connect", json={"token": secret_token})
        assert resp.status_code == 422
        assert resp.headers.get("cache-control") == "no-store"
        assert secret_token not in resp.text
        assert "SSSSSSSSSS" not in resp.text


def test_cloud_connect_malformed_validation_errors_never_echo_token(monkeypatch, tmp_path):
    """List/object/raw malformed payloads must return a sanitized 422 without echoing token input."""
    app = _app(monkeypatch, tmp_path)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        for payload, needle in (
            ({"token": ["engr_ct_secret_list_token_123"]}, "engr_ct_secret_list_token_123"),
            ({"token": {"nested": "engr_ct_secret_obj_token_456"}}, "engr_ct_secret_obj_token_456"),
            (["engr_ct_secret_root_list_789"], "engr_ct_secret_root_list_789"),
        ):
            resp = client.post("/api/cloud/connect", json=payload)
            assert resp.status_code == 422
            assert resp.headers.get("cache-control") == "no-store"
            assert needle not in resp.text
        raw_resp = client.post(
            "/api/cloud/connect",
            content=b'{"token": "engr_ct_secret_broken_json',
            headers={"Content-Type": "application/json"},
        )
        assert raw_resp.status_code == 422
        assert raw_resp.headers.get("cache-control") == "no-store"
        assert "engr_ct_secret_broken_json" not in raw_resp.text


def test_cloud_connect_success_updates_license_and_clears_denial(monkeypatch, tmp_path):
    app = _app(monkeypatch, tmp_path)

    v2_api._AUTHORITATIVE_DENIAL_PENDING.set()
    v2_api._authoritative_denial_at = 12345.0
    v2_api._denied_state_digests = {"session": "old", "cloud": "old"}
    v2_api._entitlement_refresh_failures = 4
    v2_api._entitlement_retry_after = 999999.0

    fake_cache = tmp_path / "cloud_entitlement.json"
    fake_cache.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(v2_api, "_entitlement_cache_path", lambda: fake_cache)

    summary = {
        "organization_id": "org_pro_trial",
        "plan": "pro",
        "cloud_access_active": True,
        "cloud_features": ["sync", "automation", "analytics"],
        "control_url": "https://control.example.test",
        "compute_url": "https://compute.example.test",
        "session_path": str(tmp_path / "cloud_session.json"),
    }
    captured = {}

    def fake_connect(token, *, installation_label=None, workspace_id=None, control_url=None):
        captured["token"] = token
        captured["installation_label"] = installation_label
        captured["workspace_id"] = workspace_id
        captured["control_url"] = control_url
        return summary

    monkeypatch.setattr(device_connect, "connect", fake_connect)

    fake_license = {
        "plan": "pro",
        "features": ["sync", "automation", "analytics"],
        "access_state": "trial",
        "is_trial": True,
    }
    monkeypatch.setattr(v2_api, "get_license", lambda: fake_license)

    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            resp = client.post(
                "/api/cloud/connect",
                json={
                    "token": "engr_ct_validtoken1234567890",
                    "label": "My Test Workstation",
                    "workspace": "acme",
                },
            )
            assert resp.status_code == 200
            assert resp.headers.get("cache-control") == "no-store"
            data = resp.json()
            assert data["ok"] is True
            assert data["summary"]["plan"] == "pro"
            assert data["summary"]["organization_id"] == "org_pro_trial"
            assert "session_path" not in data["summary"]
            assert data["license"]["access_state"] == "trial"

        assert captured == {
            "token": "engr_ct_validtoken1234567890",
            "installation_label": "My Test Workstation",
            "workspace_id": "acme",
            "control_url": None,
        }
        assert not v2_api._AUTHORITATIVE_DENIAL_PENDING.is_set()
        assert v2_api._authoritative_denial_at == 0.0
        assert v2_api._denied_state_digests == {}
        assert v2_api._entitlement_refresh_failures == 0
        assert v2_api._entitlement_retry_after == 0.0
        assert not fake_cache.exists()
    finally:
        v2_api._AUTHORITATIVE_DENIAL_PENDING.clear()
        v2_api._authoritative_denial_at = 0.0
        v2_api._denied_state_digests = {}
        v2_api._entitlement_refresh_failures = 0
        v2_api._entitlement_retry_after = 0.0


def test_ledger_js_never_redeems_a_connect_token_from_the_url():
    """A crafted link must not bind this install to another org: tokens are typed, never read.

    The one ``/cloud/connect`` call site lives in the manual prompt, whose token comes only
    from the dialog. Boot scrubs a token-shaped fragment or query value and redeems nothing.
    """
    js = LEDGER.read_text(encoding="utf-8")
    prompt = _ledger_declaration("promptConnectToken")
    boot = _ledger_declaration("runBoot")
    scrub = _ledger_declaration("scrubConnectTokensFromUrl")

    assert js.count("/cloud/connect") == 1
    assert "api('/cloud/connect'" in prompt
    assert "dialogs.open(" in prompt and "type: 'password'" in prompt
    assert "location" not in prompt
    for name, body in (("runBoot", boot), ("scrubConnectTokensFromUrl", scrub)):
        assert "/cloud/connect" not in body, name
        assert "api(" not in body, name
        assert "dialogs." not in body, name
    assert "scrubConnectTokensFromUrl();" in boot
    assert "pendingConnectToken" not in js
    assert "sessionStorage" not in js
    assert "state.activeView" not in js


@requires_node
def test_ledger_scrubs_token_shaped_url_values_without_redeeming_them():
    cases = [
        ("/", "", "#connect_token=engr_ct_attacker1234567890", "/"),
        ("/", "?view=manage", "#token=engr_ct_attacker1234567890&tab=plans",
         "/?view=manage#tab=plans"),
        ("/", "?connect_token=engr_ct_attacker1234567890&view=manage", "#/manage",
         "/?view=manage#/manage"),
        ("/", "?token=engr_ct_attacker1234567890", "", "/"),
        # A non-connect sign-in code is left for the local exchange to consume.
        ("/", "", "#token=one-time-sign-in", None),
        ("/", "?view=today", "", None),
    ]
    runner = "\n".join([
        "'use strict';",
        "const results = [];",
        "const api = () => { throw new Error('a URL value reached the API'); };",
        "const dialogs = { open() { throw new Error('a URL value opened a dialog'); } };",
        "let location; let history;",
        _ledger_declaration("scrubConnectTokensFromUrl"),
        "for (const [pathname, search, hash] of %s) {" % json.dumps(
            [list(case[:3]) for case in cases]),
        "  let replaced = null;",
        "  location = { pathname, search, hash };",
        "  history = { replaceState(_state, _title, url) { replaced = url; } };",
        "  scrubConnectTokensFromUrl();",
        "  results.push(replaced);",
        "}",
        "process.stdout.write(JSON.stringify(results));",
    ])
    result = subprocess.run(
        ["node", "-e", runner], capture_output=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [case[3] for case in cases]


_CONNECT_PRELUDE = r"""
'use strict';
const posts = [];
const notices = [];
const dialogsSeen = [];
const applied = [];
const buttons = [];
let release;
const pending = new Promise(resolve => { release = resolve; });
const state = { license: LICENSE };
const location = { hash: '#connect_token=engr_ct_fromthelink1234567890', search: '' };
const document = {
  createElement: tag => ({ tag, dataset: {}, disabled: false, textContent: '', type: '',
    addEventListener(type, handler) { this.handler = handler; } }),
};
const node = (tag, className = '', content = '') => {
  const element = document.createElement(tag);
  element.className = className;
  element.textContent = content;
  return element;
};
const button = (label, className, action) => {
  const control = node('button', className, label);
  control.addEventListener('click', action);
  buttons.push(control);
  return control;
};
const all = selector => (selector === '[data-cloud-connect]'
  ? buttons.filter(control => control.dataset.cloudConnect === 'true') : []);
const dialogs = { open: async spec => { dialogsSeen.push(spec); return { token: ' engr_ct_typedbyowner1234567890 ' }; } };
const api = async (route, options) => {
  posts.push({ route, method: options.method, token: options.body.token });
  await pending;
  return { ok: true, license: { plan: 'pro', access_state: 'trial' } };
};
const showNotice = message => notices.push(message);
const applyConnectedLicense = license => applied.push(license);
"""

_CONNECT_DRIVER = r"""
(async () => {
  const control = connectTokenButton();
  const first = promptConnectToken();
  await new Promise(resolve => setImmediate(resolve));
  const during = { disabled: control.disabled, label: control.textContent,
    fresh: connectTokenButton().textContent };
  await promptConnectToken();
  control.handler();
  await new Promise(resolve => setImmediate(resolve));
  release();
  await first;
  process.stdout.write(JSON.stringify({ posts, dialogs: dialogsSeen.map(spec => ({
    title: spec.title, confirmLabel: spec.confirmLabel, danger: Boolean(spec.danger),
    message: spec.message })), during, after: { disabled: control.disabled,
    label: control.textContent }, applied, notices }));
})().catch(error => {
  process.stderr.write(`${error.stack || error}\n`);
  process.exitCode = 1;
});
"""


def _run_connect_prompt(license_js):
    runner = "\n".join([
        _CONNECT_PRELUDE.replace("LICENSE", license_js),
        _ledger_declaration("licenseAccessState"),
        _ledger_declaration("licenseHasHostedAccess"),
        _section(
            LEDGER.read_text(encoding="utf-8"),
            "  const CONNECT_TOKEN_LABEL = ",
            "  function renderCloudAccountSettings()",
        ),
        _CONNECT_DRIVER,
    ])
    result = subprocess.run(
        ["node", "-e", runner], capture_output=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@requires_node
def test_connect_prompt_is_single_flight_and_redeems_only_the_typed_token():
    report = _run_connect_prompt("{ plan: 'local', plan_source: 'local', access_state: 'inactive' }")

    assert report["posts"] == [{
        "route": "/cloud/connect", "method": "POST", "token": "engr_ct_typedbyowner1234567890",
    }]
    assert len(report["dialogs"]) == 1
    assert report["dialogs"][0]["danger"] is False
    assert report["dialogs"][0]["confirmLabel"] == "Connect"
    assert report["during"] == {"disabled": True, "label": "Connecting…", "fresh": "Connecting…"}
    assert report["after"] == {"disabled": False, "label": "Connect with token"}
    assert report["applied"] == [{"plan": "pro", "access_state": "trial"}]


@requires_node
@pytest.mark.parametrize("license_js", [
    # A lapsed session is still a configured session that a new token would replace.
    "{ plan: 'pro', plan_source: 'session', access_state: 'lapsed' }",
    "{ plan: 'pro', plan_source: 'connected', access_state: 'inactive' }",
    "{ plan: 'team', plan_source: 'cloud', access_state: 'active' }",
])
def test_connect_prompt_warns_before_replacing_any_configured_session(license_js):
    report = _run_connect_prompt(license_js)

    (dialog,) = report["dialogs"]
    assert dialog["danger"] is True
    assert dialog["confirmLabel"] == "Replace connection"
    assert "replaces the current cloud session" in dialog["message"]


def test_cloud_connect_409_after_redemption_says_the_token_was_used(monkeypatch, tmp_path):
    """A 409 raised after the control plane consumed the token must not invite a retry."""
    app = _app(monkeypatch, tmp_path)
    session_path = tmp_path / "secret-dir" / "cloud_session.json"
    monkeypatch.setattr(device_connect, "preflight", lambda **_: {
        "control_url": "https://control.example.test",
        "compute_url": "",
        "session_path": str(session_path),
    })
    monkeypatch.setattr(device_connect, "client_identity", lambda: ("inst_1", "dev_1"))
    monkeypatch.setattr(device_connect, "post_connect", lambda *a, **k: {
        "refresh_credential": "engr_rt_" + "r" * 40,
        "organization_id": "org_1",
    })
    failures = iter([OSError("disk full"), ValueError("unresolvable")])

    def fail_save(*args, **kwargs):
        raise next(failures)

    monkeypatch.setattr(device_connect.cloud_session, "save_bootstrap", fail_save)

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        for _ in range(2):
            resp = client.post(
                "/api/cloud/connect",
                json={"token": "engr_ct_R3plAceMeWithRealEntropy_0123456789"},
            )
            assert resp.status_code == 409
            assert resp.json()["detail"]["error"] == (
                "This connect token has already been used; generate a new one in your "
                "account portal."
            )
            assert "secret-dir" not in resp.text


def test_cloud_connect_409_before_redemption_keeps_the_state_directory_copy(
    monkeypatch, tmp_path,
):
    app = _app(monkeypatch, tmp_path)

    def fake_connect(*args, **kwargs):
        raise device_connect.DeviceConnectError(
            "The session file is unsafe. Your connect token has not been used, so you can "
            "fix this and run `engraphis connect --token ...` again with the same token.",
            status=409,
        )

    monkeypatch.setattr(device_connect, "connect", fake_connect)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        resp = client.post("/api/cloud/connect", json={"token": "engr_ct_validtoken1234567890"})
    assert resp.status_code == 409
    assert "already been used" not in resp.text
    assert "state directory" in resp.json()["detail"]["error"]


def test_cloud_connect_refuses_cross_site_and_host_rebinding_requests(monkeypatch, tmp_path):
    """A web page on another site or DNS-rebound Host must never redeem a connect token."""
    app = _app(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(device_connect, "connect", lambda *a, **k: calls.append((a, k)) or {})

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        for headers in (
            {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site"},
            {"Host": "evil.example:8700"},
        ):
            resp = client.post(
                "/api/cloud/connect",
                json={"token": "engr_ct_attackertoken1234567890"},
                headers=headers,
            )
            assert resp.status_code in {401, 403}, headers
    assert calls == []


def test_cloud_connect_enforces_api_token_and_non_loopback_isolation(monkeypatch, tmp_path):
    """Remote clients without ENGRAPHIS_API_TOKEN are refused; configured API token is enforced."""
    app = _app(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(device_connect, "connect", lambda *a, **k: calls.append((a, k)) or {"plan": "pro"})
    monkeypatch.setattr(v2_api, "get_license", lambda: {"plan": "pro", "access_state": "active"})

    with TestClient(app, client=("203.0.113.10", 50000)) as remote_client:
        resp = remote_client.post(
            "/api/cloud/connect",
            json={"token": "engr_ct_validtoken1234567890"},
        )
        assert resp.status_code == 403
    assert calls == []

    monkeypatch.setattr(settings, "api_token", "test-dashboard-secret-token")
    local_app = _app(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "api_token", "test-dashboard-secret-token")
    with TestClient(local_app, client=("127.0.0.1", 50000)) as local_client:
        unauth = local_client.post(
            "/api/cloud/connect",
            json={"token": "engr_ct_validtoken1234567890"},
        )
        assert unauth.status_code == 401
        auth = local_client.post(
            "/api/cloud/connect",
            json={"token": "engr_ct_validtoken1234567890"},
            headers={"Authorization": "Bearer test-dashboard-secret-token"},
        )
        assert auth.status_code == 200
    assert len(calls) == 1


def test_cloud_connect_rejects_request_supplied_control_url(monkeypatch, tmp_path):
    """The browser cannot choose which control plane receives the connect token."""
    app = _app(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(device_connect, "connect", lambda *a, **k: calls.append((a, k)) or {})

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        resp = client.post(
            "/api/cloud/connect",
            json={
                "token": "engr_ct_validtoken1234567890",
                "control_url": "https://attacker.example",
            },
        )
        assert resp.status_code == 422
    assert calls == []


def test_cloud_connect_unexpected_failure_does_not_echo_exception_text(monkeypatch, tmp_path):
    app = _app(monkeypatch, tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError(r"leaked C:\Users\secret\path and upstream-body-fragment")

    monkeypatch.setattr(device_connect, "connect", boom)

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        resp = client.post("/api/cloud/connect", json={"token": "engr_ct_validtoken1234567890"})
        assert resp.status_code == 500
        assert "secret" not in resp.text
        assert "upstream-body-fragment" not in resp.text
        assert "Could not connect this device" in resp.json()["detail"]["error"]
