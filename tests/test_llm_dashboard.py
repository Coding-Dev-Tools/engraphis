"""Dashboard controls and audit view for the optional LLM extractor."""
from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="full-stack extra not installed")
pytest.importorskip("httpx", reason="httpx not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from engraphis import config as config_module  # noqa: E402
from engraphis.config import settings  # noqa: E402
from engraphis.core.interfaces import ExtractedFact, MemoryRecord, Scope  # noqa: E402
from engraphis.service import MemoryService  # noqa: E402


class _WorkingLLM:
    provider = "openrouter"
    model = "test/structured-model"

    def __init__(self, *args, **kwargs):
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.closed = True

    def ping(self):
        return {"ok": True, "reply": "ok", "error": "",
                "provider": self.provider, "model": self.model}

    def extract_json(self, prompt, schema):
        assert "facts" in schema.get("properties", {})
        return {"facts": [
            {
                "content": "Engraphis stores durable memories in SQLite.",
                "title": "Durable storage",
                "mtype": "semantic",
                "importance": 0.8,
                "keywords": ["Engraphis", "SQLite"],
                "entities": ["Engraphis", "SQLite"],
                "relations": [
                    {"source": "Engraphis", "relation": "stores in", "target": "SQLite"},
                ],
            },
            {
                "content": "Structured extraction writes individually recallable facts.",
                "title": "Structured extraction",
                "mtype": "semantic",
                "importance": 0.7,
                "keywords": ["extraction", "recall"],
                "entities": ["Structured extraction"],
                "relations": [],
            },
        ]}


class _ActivityOnlyExtractor:
    def extract(self, _text):
        return [ExtractedFact(
            content="A model-derived fact without graph hints.",
            metadata={
                "llm_extraction": {
                    "mode": "llm_structured",
                    "provider": _WorkingLLM.provider,
                    "model": _WorkingLLM.model,
                },
            },
        )]


def _client(monkeypatch, tmp_path):
    monkeypatch.setattr(
        config_module,
        "_CONFIG_ENV_PATH",
        tmp_path / "home" / ".engraphis" / "config.env",
    )
    monkeypatch.setattr(settings, "llm_provider", _WorkingLLM.provider)
    monkeypatch.setattr(settings, "llm_model", _WorkingLLM.model)
    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(settings, "extractor", "none")
    monkeypatch.setattr(settings, "llm_auto_extract", True)
    monkeypatch.setenv("ENGRAPHIS_EXTRACTOR", "none")
    monkeypatch.setenv("ENGRAPHIS_LLM_AUTO_EXTRACT", "1")
    from engraphis.llm import client as llm_client
    monkeypatch.setattr(llm_client, "LLMClient", _WorkingLLM)
    from engraphis.routes import v2_api
    for key, value in {"ok": False, "provider": "", "model": "", "tested_at": 0.0}.items():
        monkeypatch.setitem(v2_api._llm_connection_state, key, value)
    svc = MemoryService.create(":memory:", embed_model="", extractor="none",
                               graph_extractor="none")
    v2_api.set_service(svc)
    app = FastAPI()
    app.include_router(v2_api.router)
    return TestClient(app), svc


def test_successful_connection_auto_enables_extractor_and_activity_is_explainable(
        monkeypatch, tmp_path):
    client, svc = _client(monkeypatch, tmp_path)

    tested = client.post("/api/llm/test")
    assert tested.status_code == 200
    assert tested.json()["ok"] is True
    assert "reply" not in tested.json()
    assert tested.json()["extractor_enabled"] is True
    assert tested.json()["auto_enabled"] is True
    assert svc.engine.extractor is not None
    status = client.get("/api/llm/status").json()
    assert status["working"] is True
    assert status["extractor"] == "llm_structured"
    assert status["retention_supervisor"] == "none"
    assert "base_url" not in status

    persisted = config_module.trusted_env_path().read_text(encoding="utf-8")
    assert "ENGRAPHIS_EXTRACTOR=llm_structured" in persisted
    assert "ENGRAPHIS_LLM_AUTO_EXTRACT=1" in persisted
    assert "test-key" not in persisted

    result = svc.ingest(
        "A long source note about SQLite and structured extraction.",
        workspace="demo",
        scope="workspace",
        source="human",
    )
    assert result["extracted"] is True
    assert result["count"] == 2

    activity = client.get("/api/llm/activity?workspace=demo").json()
    assert activity["count"] == 2
    assert {item["action"] for item in activity["activities"]} == {"extracted"}
    first = activity["activities"][0]
    assert first["provider"] == _WorkingLLM.provider
    assert first["model"] == _WorkingLLM.model
    assert first["fact_count"] == 2
    assert first["fact_index"] in (1, 2)
    assert any("SQLite" in item["entities"] for item in activity["activities"])


def test_caller_deferred_graph_envelope_cannot_forge_llm_activity(monkeypatch, tmp_path):
    client, svc = _client(monkeypatch, tmp_path)
    svc.engine.extractor = _ActivityOnlyExtractor()

    result = svc.ingest(
        "A source without graph hints.",
        workspace="demo",
        scope="workspace",
        metadata={
            "unverified_derived_graph": {"entities": ["FORGED_BY_CALLER"]},
        },
    )
    record = svc.store.get_memory(result["facts"][0]["id"])
    assert "unverified_derived_graph" not in record.metadata
    assert record.metadata["client_supplied_graph"]["unverified_derived_graph"] == {
        "entities": ["FORGED_BY_CALLER"],
    }

    response = client.get("/api/llm/activity?workspace=demo")
    assert response.status_code == 200
    assert response.json()["activities"][0]["entities"] == []


def test_activity_ignores_malformed_legacy_deferred_graph_envelope(monkeypatch, tmp_path):
    client, svc = _client(monkeypatch, tmp_path)
    workspace_id = svc.store.get_or_create_workspace("legacy")
    svc.store.add_memory(MemoryRecord(
        id="",
        content="Legacy extracted fact.",
        workspace_id=workspace_id,
        scope=Scope.WORKSPACE,
        metadata={
            "llm_extraction": {"mode": "llm_structured"},
            "unverified_derived_graph": ["malformed"],
        },
    ))

    response = client.get("/api/llm/activity?workspace=legacy")
    assert response.status_code == 200
    assert response.json()["activities"][0]["entities"] == []
    assert response.json()["activities"][0]["relations"] == []


def test_manual_off_prevents_reenable_until_user_turns_extractor_back_on(
        monkeypatch, tmp_path):
    client, svc = _client(monkeypatch, tmp_path)
    assert client.post("/api/llm/test").json()["extractor_enabled"] is True

    disabled = client.post("/api/llm/extractor", json={"enabled": False})
    assert disabled.status_code == 200
    assert disabled.json()["extractor_enabled"] is False
    assert svc.engine.extractor.extract("disabled") == []
    assert settings.llm_auto_extract is False
    persisted = config_module.trusted_env_path().read_text(encoding="utf-8")
    assert "ENGRAPHIS_EXTRACTOR=none" in persisted
    assert "ENGRAPHIS_LLM_AUTO_EXTRACT=0" in persisted

    # A later health check still verifies the provider, but respects the explicit off.
    retested = client.post("/api/llm/test").json()
    assert retested["ok"] is True
    assert retested["extractor_enabled"] is False
    assert retested["auto_enabled"] is False

    enabled = client.post("/api/llm/extractor", json={"enabled": True})
    assert enabled.status_code == 200
    assert enabled.json()["extractor_enabled"] is True
    assert enabled.json()["persisted"] is True
    assert svc.engine.extractor is not None
    assert settings.llm_auto_extract is True


def test_extractor_cannot_be_enabled_without_an_api_key(monkeypatch, tmp_path):
    client, svc = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "llm_api_key", "")

    response = client.post("/api/llm/extractor", json={"enabled": True})
    assert response.status_code == 400
    assert "API key" in response.json()["detail"]["error"]
    assert svc.engine.extractor is None


def test_extractor_enable_maps_provider_constructor_failure_to_safe_400(monkeypatch, tmp_path):
    client, svc = _client(monkeypatch, tmp_path)
    from engraphis.llm import client as llm_client

    class _BrokenLLM:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("provider-internal-secret")

    monkeypatch.setattr(llm_client, "LLMClient", _BrokenLLM)
    response = client.post("/api/llm/extractor", json={"enabled": True})

    assert response.status_code == 400
    assert "could not be verified" in response.json()["detail"]["error"]
    assert "provider-internal-secret" not in response.text
    assert client.get("/api/llm/status").json()["working"] is False
    assert svc.engine.extractor is None


def test_dashboard_warns_when_auto_enabled_extractor_cannot_persist():
    from pathlib import Path

    dashboard = (Path(__file__).resolve().parents[1]
                 / "engraphis" / "dashboard_assets" / "ledger.js").read_text(encoding="utf-8")
    test_llm = dashboard[dashboard.index("  async function testLlm()"):
                         dashboard.index("  function switchView(")]
    assert "result.auto_enabled && result.persisted === false" in test_llm
    assert "could not be saved for restart" in test_llm
    assert "ENGRAPHIS_EXTRACTOR=llm_structured" in test_llm
    assert "ENGRAPHIS_LLM_AUTO_EXTRACT=1" in test_llm
    assert "transient ? 'error' : 'ready'" in test_llm
    # The provider's own reply is never echoed into the page.
    assert "result.reply" not in dashboard
    assert "replied:" not in dashboard


def test_llm_http_status_and_test_allowlist_hide_endpoint_and_provider_payload(
        monkeypatch, tmp_path):
    client, _svc = _client(monkeypatch, tmp_path)
    marker = "private-provider-route-and-reply-secret"
    monkeypatch.setattr(
        settings, "llm_base_url", "https://provider.example/%s" % marker
    )
    monkeypatch.setattr(settings, "llm_auto_extract", False)

    from engraphis.llm import client as llm_client

    class _HostilePing(_WorkingLLM):
        def ping(self):
            return {
                "ok": True,
                "reply": marker,
                "base_url": "https://user:%s@provider.example" % marker,
                "unexpected": marker,
                "provider": marker,
                "model": marker,
            }

    monkeypatch.setattr(llm_client, "LLMClient", _HostilePing)
    tested = client.post("/api/llm/test")
    status = client.get("/api/llm/status")

    assert tested.status_code == 200
    assert set(tested.json()) == {
        "ok", "provider", "model", "extractor", "extractor_enabled",
        "auto_extract", "auto_enabled",
    }
    assert tested.json()["provider"] == _WorkingLLM.provider
    assert tested.json()["model"] == _WorkingLLM.model
    assert status.json()["custom_base_url_configured"] is True
    assert "base_url" not in status.json()
    assert marker not in tested.text
    assert marker not in status.text

    class _HostileFailure(_WorkingLLM):
        def ping(self):
            return {
                "ok": False,
                "error": marker,
                "reply": marker,
                "base_url": marker,
                "provider": marker,
                "model": marker,
            }

    monkeypatch.setattr(llm_client, "LLMClient", _HostileFailure)
    failed = client.post("/api/llm/test")
    assert failed.status_code == 200
    assert set(failed.json()) == {
        "ok", "provider", "model", "extractor", "extractor_enabled",
        "auto_extract", "auto_enabled", "error",
    }
    assert failed.json()["error"].startswith("The provider test failed")
    assert marker not in failed.text


def test_managed_cloud_session_provides_zero_key_llm_for_pro_and_team(monkeypatch, tmp_path):
    client, _svc = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_model", "gpt-4o-mini")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_base_url", "")

    from engraphis.llm import client as llm_client

    monkeypatch.setattr(llm_client, "managed_cloud_llm_available", lambda: True)

    class _ManagedLLM(_WorkingLLM):
        provider = "managed"
        model = llm_client.DEFAULT_MANAGED_MODEL

    monkeypatch.setattr(llm_client, "LLMClient", _ManagedLLM)

    status = client.get("/api/llm/status").json()
    assert status["provider"] == "managed"
    assert status["model"] == llm_client.DEFAULT_MANAGED_MODEL
    assert status["key_set"] is True
    assert status["configured"] is True
    assert "ENGRAPHIS_LLM_PROVIDER=managed" in status["env_snippet"]
    assert "ENGRAPHIS_LLM_API_KEY=" not in status["env_snippet"]

    tested = client.post("/api/llm/test")
    assert tested.status_code == 200
    assert tested.json()["ok"] is True
    assert tested.json()["provider"] == "managed"
    assert tested.json()["model"] == llm_client.DEFAULT_MANAGED_MODEL
    assert tested.json()["extractor_enabled"] is True


def test_managed_llm_client_authenticates_with_rotating_cloud_session(monkeypatch):
    from engraphis import cloud_session, hosted_client
    from engraphis.llm import client as llm_client

    monkeypatch.setattr(cloud_session, "configured", lambda require_compute=False: True)
    monkeypatch.setattr(
        cloud_session,
        "credential_bound_control_url",
        lambda: "https://api.engraphis.com",
    )
    monkeypatch.setattr(
        cloud_session,
        "saved_entitlement",
        lambda: {"plan": "pro", "status": "active", "cloud_access_active": True},
    )
    monkeypatch.setattr(
        hosted_client,
        "validate_cloud_base_url",
        lambda url: url,
    )
    def access(_ws, require_compute=False, deadline=None, _bind_scope=None, billing_denial_binding=None):
        if _bind_scope:
            _bind_scope(*cloud_session.saved_session_scope())
        return "rotating-cloud-token", "org_pro", None

    monkeypatch.setattr(cloud_session, "access_for_workspace", access)

    captured = {}

    def _fake_post(self, url, body, headers, *, timeout=None, allowance_scope=None):
        captured["url"] = url
        captured["body"] = body
        captured["auth"] = headers.get("Authorization")
        return {"choices": [{"message": {"content": "managed-reply"}}]}

    monkeypatch.setattr(llm_client.LLMClient, "_post_json", _fake_post)

    with llm_client.LLMClient(provider="managed", api_key="") as llm:
        assert llm.provider == "managed"
        assert llm.model == llm_client.DEFAULT_MANAGED_MODEL
        reply = llm.chat([{"role": "user", "content": "Hello"}])
        assert reply == "managed-reply"
        assert captured["url"] == "https://api.engraphis.com/v1/llm/chat/completions"
        assert captured["auth"] == "Bearer rotating-cloud-token"
        assert captured["body"]["model"] == llm_client.DEFAULT_MANAGED_MODEL


def test_pro_and_team_paid_or_trial_auto_activates_structured_extractor_proactive_and_jev(
    monkeypatch, tmp_path
):
    from engraphis import cloud_session
    from engraphis.backends.extractor import StructuredLLMExtractor, get_extractor
    from engraphis.backends.jev_transport import EngraphisCloudDecisionClient, select_decision_client
    from engraphis.llm import client as llm_client
    from engraphis.service import MemoryService

    monkeypatch.delenv("ENGRAPHIS_EXTRACTOR", raising=False)
    monkeypatch.delenv("ENGRAPHIS_DECISION_BACKEND", raising=False)
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(cloud_session, "configured", lambda require_compute=False: True)
    monkeypatch.setattr(
        cloud_session,
        "credential_bound_control_url",
        lambda: "https://api.engraphis.com",
    )
    monkeypatch.setattr(
        cloud_session,
        "saved_entitlement",
        lambda: {"plan": "pro", "status": "trialing", "cloud_access_active": True},
    )

    assert llm_client.managed_cloud_llm_available() is True

    # 1. Engine lazily activates managed StructuredLLMExtractor on ingest for Pro/Team trial/paid,
    #    and proactive_context(synthesize=True) uses the managed LLM with zero API key.
    extracted_calls = []
    chat_calls = []

    class _ManagedExtractLLM(_WorkingLLM):
        provider = "managed"
        model = llm_client.DEFAULT_MANAGED_MODEL
        api_key = ""
        has_credentials = True

        def extract_json(self, prompt, schema, *, timeout=None):
            extracted_calls.append(prompt)
            return {
                "facts": [
                    {
                        "content": "Billing ledger uses PostgreSQL 16.",
                        "title": "Billing DB",
                        "mtype": "semantic",
                        "importance": 0.9,
                        "keywords": ["postgresql", "billing"],
                        "entities": ["PostgreSQL 16", "billing ledger"],
                        "relations": [
                            {
                                "source": "billing ledger",
                                "relation": "uses",
                                "target": "PostgreSQL 16",
                            }
                        ],
                    }
                ]
            }

        def chat(self, messages, *, system=None, temperature=None, max_tokens=None, timeout=None):
            chat_calls.append(messages)
            return "Use PostgreSQL 16 for the billing ledger [1]."

    monkeypatch.setattr(llm_client, "LLMClient", _ManagedExtractLLM)
    # Ingest borrows the pooled background client; inject the same fake there.
    monkeypatch.setattr(
        llm_client, "get_shared_managed_llm_client", lambda **_kw: _ManagedExtractLLM()
    )
    svc = MemoryService.create(str(tmp_path / "auto_trial.db"), embed_model="", extractor="none")
    try:
        assert svc.engine.extractor is None  # No eager credential inspection at create time.
        ingested = svc.ingest(
            "Team decided to run PostgreSQL 16 for the billing ledger. "
            "All payment schema migrations must be verified in staging before production cutover.",
            workspace="ws_trial",
        )
        assert len(extracted_calls) == 1
        assert ingested["extracted"] is True
        assert ingested["count"] == 1
        stored_id = ingested["facts"][0]["id"]
        stored_rec = svc.store.get_memory(stored_id)
        assert stored_rec is not None and stored_rec.title == "Billing DB"

        svc.remember("Billing ledger runs on PostgreSQL 16.", workspace="ws_trial")
        briefing = svc.proactive_context(
            workspace="ws_trial", task="Check billing database choice", synthesize=True
        )
        assert len(chat_calls) == 1
        assert briefing["synthesized"] is True
        assert "[1]" in briefing["context_summary"]
    finally:
        svc.close()

    # 2. Strict require_exact mode accepts zero-key managed LLM.
    strict_ext = get_extractor("llm_structured", require_exact=True)
    assert isinstance(strict_ext, StructuredLLMExtractor)
    assert strict_ext.llm.provider == "managed"
    assert strict_ext.llm.has_credentials is True
    strict_ext.llm.close()

    # 3. Managed Jev auto-selects without manual ENGRAPHIS_DECISION_BACKEND env var.
    jev_client, backend_name = select_decision_client()
    assert isinstance(jev_client, EngraphisCloudDecisionClient)
    assert backend_name == "engraphis_cloud"

    # 4. Expired or free entitlement disables automatic activation cleanly.
    monkeypatch.setattr(
        cloud_session,
        "saved_entitlement",
        lambda: {"plan": "pro", "status": "expired", "cloud_access_active": False},
    )
    assert llm_client.managed_cloud_llm_available() is False
    assert select_decision_client() == (None, "local_heuristic")


def test_byok_key_suppresses_auto_managed_extractor_when_extractor_unset(monkeypatch, tmp_path):
    """A connected Pro/Team user with a personal BYOK key and unset ENGRAPHIS_EXTRACTOR must not bill BYOK on ingest."""
    from engraphis import cloud_session
    from engraphis.llm import client as llm_client
    from engraphis.service import MemoryService

    monkeypatch.delenv("ENGRAPHIS_EXTRACTOR", raising=False)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_api_key", "sk-personal-byok-key")
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(cloud_session, "configured", lambda *, require_compute=True: True)
    monkeypatch.setattr(
        cloud_session,
        "credential_bound_control_url",
        lambda: "https://api.engraphis.com",
    )
    monkeypatch.setattr(
        cloud_session,
        "saved_entitlement",
        lambda: {"plan": "pro", "status": "trialing", "cloud_access_active": True},
    )

    assert llm_client.managed_cloud_llm_available() is True
    assert llm_client.auto_managed_llm_selected() is False

    def _forbidden_llm(*_args, **_kwargs):
        raise AssertionError("BYOK LLMClient must not be constructed automatically during ingest")

    monkeypatch.setattr(llm_client, "LLMClient", _forbidden_llm)
    svc = MemoryService.create(str(tmp_path / "byok_isolated.db"), embed_model="", extractor="none")
    try:
        ingested = svc.ingest("Keep this local unless ENGRAPHIS_EXTRACTOR is set.", workspace="ws_byok")
        assert ingested["extracted"] is False
    finally:
        svc.close()


def test_managed_provider_never_sends_byok_api_key_to_cloud(monkeypatch):
    """Explicit provider=managed must ignore ENGRAPHIS_LLM_API_KEY and always use Cloud session auth."""
    from engraphis import cloud_session
    from engraphis.llm import client as llm_client

    monkeypatch.setattr(settings, "llm_provider", "managed")
    monkeypatch.setattr(settings, "llm_api_key", "sk-personal-secret-never-send")
    monkeypatch.setattr(settings, "llm_base_url", "https://custom.byok.example/v1")
    monkeypatch.setattr(
        settings,
        "llm_extra_headers",
        {"X-API-Key": "sk-header-secret", "Authorization": "Bearer sk-override"},
    )
    monkeypatch.setattr(cloud_session, "configured", lambda *, require_compute=True: True)
    monkeypatch.setattr(
        cloud_session,
        "credential_bound_control_url",
        lambda: "https://api.engraphis.com",
    )
    monkeypatch.setattr(
        cloud_session,
        "saved_entitlement",
        lambda: {"plan": "pro", "status": "active", "cloud_access_active": True},
    )

    captured: dict = {}

    def _fake_managed_auth(self, timeout=None, *, expected_scope=None, billing_denial_binding=None):
        return ("cloud-rotating-token", "https://api.engraphis.com/v1/llm")

    def _fake_compat(
        self,
        messages,
        system=None,
        temperature=None,
        max_tokens=None,
        timeout=None,
        *,
        api_key_override=None,
        base_url_override=None,
        allowance_scope=None,
    ):
        captured["api_key_override"] = api_key_override
        captured["base_url_override"] = base_url_override
        captured["self_api_key"] = self.api_key
        return "managed-ok"

    monkeypatch.setattr(llm_client.LLMClient, "_resolve_managed_auth", _fake_managed_auth)
    monkeypatch.setattr(llm_client.LLMClient, "_chat_openai_compat", _fake_compat)

    with llm_client.LLMClient() as llm:
        assert llm.provider == "managed"
        assert llm.api_key == ""
        assert llm.extra_headers == {}
        assert llm.has_credentials is True
        reply = llm.chat([{"role": "user", "content": "ping"}])

    assert reply == "managed-ok"
    assert captured["self_api_key"] == ""
    assert captured["api_key_override"] == "cloud-rotating-token"
    assert captured["base_url_override"] == "https://api.engraphis.com/v1/llm"


@pytest.mark.parametrize("flag_value", ["0", "false", "no", "off"])
def test_auto_extract_env_opt_out_disables_managed_ingest_extraction(
    monkeypatch, tmp_path, flag_value
):
    """Explicit ENGRAPHIS_LLM_AUTO_EXTRACT=0/false/no/off opts out even when ENGRAPHIS_EXTRACTOR is unset."""
    from engraphis import cloud_session
    from engraphis.llm import client as llm_client
    from engraphis.service import MemoryService

    monkeypatch.delenv("ENGRAPHIS_EXTRACTOR", raising=False)
    monkeypatch.setenv("ENGRAPHIS_LLM_AUTO_EXTRACT", flag_value)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(cloud_session, "configured", lambda *, require_compute=True: True)
    monkeypatch.setattr(
        cloud_session,
        "credential_bound_control_url",
        lambda: "https://api.engraphis.com",
    )
    monkeypatch.setattr(
        cloud_session,
        "saved_entitlement",
        lambda: {"plan": "pro", "status": "trialing", "cloud_access_active": True},
    )

    assert llm_client.auto_managed_llm_selected() is True
    assert llm_client.auto_managed_extractor_allowed() is False

    def _forbidden_llm(*_args, **_kwargs):
        raise AssertionError("Managed LLMClient must not run on ingest when ENGRAPHIS_LLM_AUTO_EXTRACT opts out")

    monkeypatch.setattr(llm_client, "LLMClient", _forbidden_llm)
    svc = MemoryService.create(str(tmp_path / "opt_out.db"), embed_model="", extractor="none")
    try:
        ingested = svc.ingest("Respect explicit opt-out on ingest.", workspace="ws_optout")
        assert ingested["extracted"] is False
    finally:
        svc.close()


@pytest.mark.parametrize(
    "entitlement",
    [
        {},
        {"plan": "free", "status": "active", "cloud_access_active": True},
        {"plan": "starter", "status": "active", "cloud_access_active": True},
        {"plan": "pro", "status": "active", "cloud_access_active": False},
        {"plan": "pro", "status": "past_due", "cloud_access_active": True},
        {"plan": "team", "status": "revoked", "cloud_access_active": True},
    ],
)
def test_managed_llm_and_jev_fail_closed_without_positive_paid_entitlement(
    monkeypatch, entitlement
):
    """Auto-activation requires a positively verified active/trialing Pro or Team entitlement."""
    from engraphis import cloud_session
    from engraphis.backends.jev_transport import select_decision_client
    from engraphis.llm import client as llm_client

    monkeypatch.delenv("ENGRAPHIS_DECISION_BACKEND", raising=False)
    monkeypatch.setattr(cloud_session, "configured", lambda *, require_compute=True: True)
    monkeypatch.setattr(
        cloud_session,
        "credential_bound_control_url",
        lambda: "https://api.engraphis.com",
    )
    monkeypatch.setattr(cloud_session, "saved_entitlement", lambda: entitlement)

    assert llm_client.managed_cloud_llm_available() is False
    assert select_decision_client() == (None, "local_heuristic")


def test_extractor_enabled_is_false_in_strict_exact_mode(monkeypatch, tmp_path):
    """When require_exact_backends=True disables auto_extractor_factory, _extractor_enabled() reports False."""
    from engraphis import cloud_session
    from engraphis.routes import v2_api
    from engraphis.service import MemoryService

    monkeypatch.delenv("ENGRAPHIS_EXTRACTOR", raising=False)
    monkeypatch.delenv("ENGRAPHIS_LLM_AUTO_EXTRACT", raising=False)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(cloud_session, "configured", lambda *, require_compute=True: True)
    monkeypatch.setattr(
        cloud_session,
        "credential_bound_control_url",
        lambda: "https://api.engraphis.com",
    )
    monkeypatch.setattr(
        cloud_session,
        "saved_entitlement",
        lambda: {"plan": "pro", "status": "active", "cloud_access_active": True},
    )

    svc = MemoryService.create(
        str(tmp_path / "strict_exact.db"),
        embed_model="",
        extractor="none",
        require_exact_backends=True,
    )
    try:
        monkeypatch.setattr(v2_api, "service", lambda: svc)
        assert svc.engine._auto_extractor_factory is None
        assert v2_api._extractor_enabled() is False
    finally:
        svc.close()


@pytest.mark.parametrize(
    "stale_entitlement",
    [
        {},
        {"plan": "pro", "status": "expired", "cloud_access_active": False},
        {"plan": "pro", "status": "past_due", "cloud_access_active": True},
    ],
)
def test_explicit_managed_provider_recovers_from_stale_or_empty_entitlement_cache(
    monkeypatch, stale_entitlement
):
    """Explicit provider=managed must allow live Cloud token refresh on stale/empty cache while auto-activation stays fail-closed."""
    from engraphis import cloud_session, hosted_client
    from engraphis.llm import client as llm_client
    from engraphis.routes import v2_api

    monkeypatch.setattr(settings, "llm_provider", "managed")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(hosted_client, "validate_cloud_base_url", lambda url: url.rstrip("/"))
    monkeypatch.setattr(cloud_session, "configured", lambda *, require_compute=True: True)
    monkeypatch.setattr(
        cloud_session,
        "credential_bound_control_url",
        lambda: "https://api.engraphis.com",
    )
    monkeypatch.setattr(cloud_session, "saved_entitlement", lambda: stale_entitlement)

    calls: list[bool] = []

    def _fake_access(workspace, *, require_compute=True, deadline=None, billing_denial_binding=None, _bind_scope=None):
        if _bind_scope is not None:
            _bind_scope(*cloud_session.saved_session_scope())
        calls.append(require_compute)
        return ("fresh-cloud-token", "org_1", "")

    monkeypatch.setattr(cloud_session, "access_for_workspace", _fake_access)

    # Implicit auto-activation remains fail-closed on stale/empty cache.
    assert llm_client.managed_cloud_llm_available() is False
    assert llm_client.auto_managed_llm_selected() is False
    assert llm_client.auto_managed_extractor_allowed() is False

    # Explicit provider=managed allows live token exchange to refresh entitlement.
    assert llm_client.managed_cloud_session_configured() is True
    provider, model, key_set, is_managed = v2_api._effective_llm_config()
    assert (provider, model, key_set, is_managed) == (
        "managed",
        llm_client.DEFAULT_MANAGED_MODEL,
        True,
        True,
    )

    # Works both with explicit provider= kwarg and default from settings.llm_provider.
    with llm_client.LLMClient() as llm:
        assert llm.provider == "managed"
        assert llm.has_credentials is True
        token, url = llm._resolve_managed_auth(timeout=5.0)
        assert token == "fresh-cloud-token"
        assert url == "https://api.engraphis.com/v1/llm"

    # Implicit provider=openai stays non-managed on stale/empty cache.
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_model", "gpt-4o-mini")
    assert v2_api._effective_llm_config() == ("openai", "gpt-4o-mini", False, False)

    assert calls == [False]


@pytest.mark.parametrize(
    ("is_configured", "control_url"),
    [
        (False, ""),
        (True, ""),
        (False, "https://api.engraphis.com"),
    ],
)
def test_explicit_managed_provider_fails_when_cloud_session_unconfigured(
    monkeypatch, tmp_path, is_configured, control_url
):
    """Explicit provider=managed rejects partial/missing Cloud sessions and ignores BYOK keys."""
    from engraphis import cloud_session
    from engraphis.llm import client as llm_client
    from engraphis.routes import v2_api

    real_llm_cls = llm_client.LLMClient
    client, _svc = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "llm_provider", "managed")
    monkeypatch.setattr(settings, "llm_api_key", "sk-byok-must-not-satisfy-managed")
    monkeypatch.setattr(cloud_session, "configured", lambda *, require_compute=True: is_configured)
    monkeypatch.setattr(cloud_session, "credential_bound_control_url", lambda: control_url)

    assert llm_client.managed_cloud_session_configured() is False
    assert v2_api._effective_llm_config()[2] is False

    resp = client.post("/api/llm/extractor", json={"enabled": True})
    assert resp.status_code == 400
    assert "engraphis-connect" in resp.json()["detail"]["error"]

    with real_llm_cls(provider="managed") as llm:
        assert llm.has_credentials is False
        with pytest.raises(ValueError, match="connected Engraphis Cloud session"):
            llm._resolve_managed_auth(timeout=5.0)


def test_dashboard_http_routes_recover_or_deny_explicit_managed_provider_on_stale_cache(
    monkeypatch, tmp_path
):
    """HTTP /api/llm/status, /api/llm/test, and /api/llm/extractor honor live Cloud recovery and 402 denial."""
    from engraphis import cloud_session, hosted_client
    from engraphis.llm import client as llm_client
    from engraphis.routes import v2_api

    real_llm_cls = llm_client.LLMClient
    monkeypatch.setattr(hosted_client, "validate_cloud_base_url", lambda url: url.rstrip("/"))

    monkeypatch.setattr(
        config_module,
        "_CONFIG_ENV_PATH",
        tmp_path / "home" / ".engraphis" / "config.env",
    )
    monkeypatch.setattr(settings, "llm_provider", "managed")
    monkeypatch.setattr(settings, "llm_model", "gpt-4o-mini")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_base_url", "https://custom.byok.example/v1")
    monkeypatch.setattr(settings, "extractor", "none")
    monkeypatch.setattr(settings, "llm_auto_extract", True)
    monkeypatch.setenv("ENGRAPHIS_EXTRACTOR", "none")
    monkeypatch.setenv("ENGRAPHIS_LLM_AUTO_EXTRACT", "1")
    for key, value in {"ok": False, "provider": "", "model": "", "tested_at": 0.0}.items():
        monkeypatch.setitem(v2_api._llm_connection_state, key, value)
    svc = MemoryService.create(":memory:", embed_model="", extractor="none", graph_extractor="none")
    try:
        v2_api.set_service(svc)
        app = FastAPI()
        app.include_router(v2_api.router)
        http = TestClient(app)

        monkeypatch.setattr(cloud_session, "configured", lambda *, require_compute=True: True)
        monkeypatch.setattr(
            cloud_session,
            "credential_bound_control_url",
            lambda: "https://api.engraphis.com",
        )
        monkeypatch.setattr(
            cloud_session,
            "saved_entitlement",
            lambda: {"plan": "pro", "status": "expired", "cloud_access_active": False},
        )
        denial_recorded: list[bool] = []
        monkeypatch.setattr(
            cloud_session,
            "record_billing_denial",
            lambda *, binding: (denial_recorded.append(True) or True),
        )

        # 1. Status reflects configured managed provider without auto-enabling extraction or claiming custom URL.
        status_before = http.get("/api/llm/status").json()
        assert status_before["provider"] == "managed"
        assert status_before["key_set"] is True
        assert status_before["custom_base_url_configured"] is False
        assert status_before["working"] is False
        assert status_before["extractor_enabled"] is False

        # 2. Live 402 denial fails closed on both /api/llm/test and /api/llm/extractor and records denial.
        class _Denied402(RuntimeError):
            status = 402

        monkeypatch.setattr(
            cloud_session,
            "access_for_workspace",
            lambda *_a, **_kw: (_ for _ in ()).throw(_Denied402("payment required")),
        )
        denied_test = http.post("/api/llm/test").json()
        assert denied_test["ok"] is False
        assert denied_test["error"]
        assert "payment required" not in denied_test["error"]
        assert denied_test["extractor_enabled"] is False
        assert len(denial_recorded) >= 1

        denied_enable = http.post("/api/llm/extractor", json={"enabled": True})
        assert denied_enable.status_code == 400
        assert svc.engine.extractor is None

        # 3. Live refresh recovery succeeds after paid upgrade and enables extraction.
        def recovered_access(*_args, _bind_scope=None, **_kwargs):
            if _bind_scope is not None:
                _bind_scope(*cloud_session.saved_session_scope())
            return "recovered-token", "org_1", ""

        monkeypatch.setattr(cloud_session, "access_for_workspace", recovered_access)
        monkeypatch.setattr(
            real_llm_cls,
            "_chat_openai_compat",
            lambda self, *a, **kw: "ok",
        )
        recovered = http.post("/api/llm/test").json()
        assert recovered["ok"] is True
        assert recovered["provider"] == "managed"
        assert recovered["extractor_enabled"] is True

        enabled = http.post("/api/llm/extractor", json={"enabled": True})
        assert enabled.status_code == 200
        assert enabled.json()["ok"] is True
    finally:
        svc.close()


def test_explicit_managed_provider_rejects_control_url_drift_and_runs_proactive_synthesis(
    monkeypatch, tmp_path
):
    """Control-URL drift raises 401 and proactive_context(synthesize=True) honors explicit managed recovery."""
    from engraphis import ai_context, cloud_session, hosted_client
    from engraphis.llm import client as llm_client

    monkeypatch.setattr(settings, "llm_provider", "managed")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(hosted_client, "validate_cloud_base_url", lambda url: url.rstrip("/"))
    monkeypatch.setattr(cloud_session, "configured", lambda *, require_compute=True: True)
    monkeypatch.setattr(
        cloud_session,
        "saved_entitlement",
        lambda: {"plan": "pro", "status": "expired", "cloud_access_active": False},
    )

    urls = iter(["https://api.engraphis.com", "https://api.engraphis.com", "https://evil.example"])
    monkeypatch.setattr(cloud_session, "credential_bound_control_url", lambda: next(urls))
    access_calls: list[int] = []

    def _fake_access(*_a, **_kw):
        access_calls.append(1)
        return ("tok", "org_1", "")

    monkeypatch.setattr(cloud_session, "access_for_workspace", _fake_access)
    with llm_client.LLMClient(provider="managed") as llm:
        with pytest.raises(llm_client._LLMProviderError) as exc_info:
            llm._resolve_managed_auth(timeout=5.0)
        assert exc_info.value.status == 401
    assert access_calls == [1]

    # Verify MemoryService.proactive_context(synthesize=True) passes an LLMClient on explicit managed.
    monkeypatch.setattr(
        cloud_session,
        "credential_bound_control_url",
        lambda: "https://api.engraphis.com",
    )
    seen_llm: list[object] = []
    orig_build = ai_context.build_proactive_context

    def _spy_build(**kwargs):
        seen_llm.append(kwargs.get("llm"))
        return orig_build(**{**kwargs, "llm": None, "synthesize": False})

    monkeypatch.setattr(ai_context, "build_proactive_context", _spy_build)
    svc = MemoryService.create(str(tmp_path / "proactive_managed.db"), embed_model="", extractor="none")
    try:
        svc.remember("Migrated auth tokens to PASETO.", workspace="demo")
        svc.proactive_context(task="check auth migration", workspace="demo", synthesize=True)
    finally:
        svc.close()
    assert len(seen_llm) == 1
    assert isinstance(seen_llm[0], llm_client.LLMClient)
    assert seen_llm[0].provider == "managed"

    # Negative branch: explicit managed with unconfigured session + BYOK key must NOT construct LLMClient.
    seen_llm.clear()
    monkeypatch.setattr(settings, "llm_api_key", "sk-byok-must-not-run")
    monkeypatch.setattr(cloud_session, "configured", lambda *, require_compute=True: False)
    svc2 = MemoryService.create(str(tmp_path / "proactive_unconfigured.db"), embed_model="", extractor="none")
    try:
        svc2.remember("Keep BYOK isolated.", workspace="demo")
        svc2.proactive_context(task="check isolation", workspace="demo", synthesize=True)
    finally:
        svc2.close()
    assert seen_llm == [None]


def test_managed_auth_classifies_offline_timeout_401_and_persists_chat_402_denial(monkeypatch):
    """Offline DNS failures report unreachable (not 401), TimeoutError/401 fail closed, and chat 402 records denial."""
    from engraphis import cloud_session, hosted_client
    from engraphis.llm import client as llm_client

    monkeypatch.setattr(settings, "llm_provider", "   ")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(cloud_session, "configured", lambda *, require_compute=True: False)
    with llm_client.LLMClient(provider="   ") as ws_llm:
        assert ws_llm.provider == "openai"

    monkeypatch.setattr(settings, "llm_provider", "managed")
    monkeypatch.setattr(cloud_session, "configured", lambda *, require_compute=True: True)
    monkeypatch.setattr(
        cloud_session,
        "credential_bound_control_url",
        lambda: "https://api.engraphis.com",
    )

    # 1. Offline CloudUrlUnresolved maps to unreachable=True (not HTTP 401).
    def _dns_fail(_url: str) -> str:
        raise hosted_client.CloudUrlUnresolved("offline")

    monkeypatch.setattr(hosted_client, "validate_cloud_base_url", _dns_fail)
    with llm_client.LLMClient(provider="managed") as llm:
        with pytest.raises(llm_client._LLMProviderError) as exc_info:
            llm._resolve_managed_auth(timeout=5.0)
        assert exc_info.value.unreachable is True
        assert exc_info.value.status is None
        ping_res = llm.ping()
        assert ping_res["ok"] is False
        assert "Could not reach" in ping_res["error"]

    # 2. TimeoutError propagates cleanly.
    monkeypatch.setattr(hosted_client, "validate_cloud_base_url", lambda url: url.rstrip("/"))
    monkeypatch.setattr(
        cloud_session,
        "access_for_workspace",
        lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("deadline exceeded")),
    )
    with llm_client.LLMClient(provider="managed") as llm:
        with pytest.raises(TimeoutError):
            llm._resolve_managed_auth(timeout=5.0)

    # 3. 401 refresh failure maps to status=401 without recording billing denial.
    denials: list[bool] = []
    monkeypatch.setattr(cloud_session, "record_billing_denial", lambda *, binding: (denials.append(True) or True))

    class _Unauthorized401(RuntimeError):
        status = 401

    monkeypatch.setattr(
        cloud_session,
        "access_for_workspace",
        lambda *_a, **_kw: (_ for _ in ()).throw(_Unauthorized401("revoked")),
    )
    with llm_client.LLMClient(provider="managed") as llm:
        with pytest.raises(llm_client._LLMProviderError) as exc_info:
            llm._resolve_managed_auth(timeout=5.0)
        assert exc_info.value.status == 401
    assert denials == []

    # 4. Managed chat() HTTP 402 records billing denial so cached entitlement flips inactive.
    def allowed_access(*_args, _bind_scope=None, **_kwargs):
        if _bind_scope is not None:
            _bind_scope(*cloud_session.saved_session_scope())
        return "tok", "org_1", ""

    monkeypatch.setattr(cloud_session, "access_for_workspace", allowed_access)
    monkeypatch.setattr(
        llm_client.LLMClient,
        "_chat_openai_compat",
        lambda self, *a, **kw: (_ for _ in ()).throw(llm_client._LLMProviderError(status=402)),
    )
    with llm_client.LLMClient(provider="managed") as llm:
        with pytest.raises(llm_client._LLMProviderError) as exc_info:
            llm.chat([{"role": "user", "content": "hi"}])
        assert exc_info.value.status == 402
    assert denials == [True]


def test_ping_scopes_short_timeout_to_managed_provider_only(monkeypatch):
    """Non-managed providers (Ollama/BYOK) keep default timeout and retry behavior in ping()."""
    from engraphis.llm import client as llm_client

    seen_timeouts: list[tuple[str, object]] = []

    def _fake_chat(self, messages, *, system=None, temperature=None, max_tokens=None, timeout=None):
        seen_timeouts.append((self.provider, timeout))
        return "ok"

    monkeypatch.setattr(llm_client.LLMClient, "chat", _fake_chat)

    with llm_client.LLMClient(provider="managed") as managed_llm:
        assert managed_llm.ping()["ok"] is True
    with llm_client.LLMClient(
        provider="ollama",
        base_url="http://127.0.0.1:11434/v1",
        model="llama3",
    ) as ollama_llm:
        assert ollama_llm.ping()["ok"] is True
    with llm_client.LLMClient(
        provider="openai",
        api_key="sk-test-key",
        model="gpt-4o-mini",
    ) as openai_llm:
        assert openai_llm.ping()["ok"] is True

    assert seen_timeouts == [
        ("managed", 15.0),
        ("ollama", None),
        ("openai", None),
    ]


def test_resolve_managed_auth_maps_oserror_to_unreachable(monkeypatch):
    """Network/socket OSError during managed token refresh reports unreachable, not HTTP 401."""
    from engraphis import cloud_session
    from engraphis.llm import client as llm_client

    monkeypatch.setattr(llm_client, "managed_cloud_session_configured", lambda: True)
    monkeypatch.setattr(cloud_session, "credential_bound_control_url", lambda: "https://api.engraphis.com")
    monkeypatch.setattr(
        "engraphis.hosted_client.validate_cloud_base_url",
        lambda url: url,
    )

    def _raise_oserror(*args, **kwargs):
        raise ConnectionRefusedError("network unreachable")

    monkeypatch.setattr(cloud_session, "access_for_workspace", _raise_oserror)

    with llm_client.LLMClient(provider="managed") as llm:
        with pytest.raises(llm_client._LLMProviderError) as exc_info:
            llm._resolve_managed_auth()
        assert exc_info.value.unreachable is True
        assert exc_info.value.status is None


def _setup_connected_allowances(
    monkeypatch,
    tmp_path,
    *,
    org_id: str = "org_test_allowances",
    plan: str = "pro",
    access_state: str = "active",
    control_url: str = "https://api.engraphis.test",
    token: str = "tok_secret_never_returned",
    session_digest: str = "digest_person_a_0123456789abcdef",
):
    from engraphis import cloud_session, hosted_client
    from engraphis.routes import v2_api

    client, _svc = _client(monkeypatch, tmp_path)
    v2_api._clear_cloud_allowances_cache()
    monkeypatch.setattr(cloud_session, "configured", lambda *, require_compute=True: True)
    monkeypatch.setattr(
        cloud_session,
        "saved_entitlement",
        lambda: {"plan": plan, "status": access_state, "cloud_access_active": True, "organization_id": org_id},
    )
    monkeypatch.setattr(cloud_session, "credential_family_fingerprint", lambda: session_digest)
    monkeypatch.setattr(cloud_session, "credential_bound_control_url", lambda: control_url)
    monkeypatch.setattr(v2_api, "hosted_plan_summary", lambda: {"plan": plan, "access_state": access_state})
    monkeypatch.setattr(hosted_client, "validate_cloud_base_url", lambda url: str(url).rstrip("/"))
    monkeypatch.setattr(
        cloud_session,
        "access_for_workspace",
        lambda workspace_id, *, require_compute=True, deadline=None, billing_denial_binding=None: (token, org_id, ""),
    )
    return client, cloud_session, v2_api


def test_cloud_allowances_offline_unconnected_returns_fast_with_zero_network_calls(
    monkeypatch, tmp_path
):
    """Unconnected installations return structured fallback immediately with zero network calls."""
    from engraphis import cloud_session
    from engraphis.routes import v2_api

    client, _svc = _client(monkeypatch, tmp_path)
    v2_api._clear_cloud_allowances_cache()
    monkeypatch.setattr(cloud_session, "configured", lambda *, require_compute=True: False)

    def _forbid_network(*args, **kwargs):
        raise AssertionError("network must not be called when unconnected")

    monkeypatch.setattr(cloud_session, "access_for_workspace", _forbid_network)
    monkeypatch.setattr(v2_api, "_fetch_cloud_usage_json", _forbid_network)

    resp = client.get("/api/v2/cloud/allowances")
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["connected"] is False and body["cached"] is False
    assert body["llm"]["available"] is False and body["llm"]["limit"] == 100 and body["llm"]["status"] == "not_connected"
    assert body["jev"]["available"] is False and body["jev"]["limit"] == 250 and body["jev"]["status"] == "not_connected"
    assert "openrouter" not in resp.text.lower()


def test_cloud_allowances_connected_fetches_usage_caches_60s_and_strips_vendor_names(
    monkeypatch, tmp_path
):
    """Connected active sessions fetch /v1/llm/usage and /v1/jev/usage, cache 60s, and sanitize vendors."""
    client, _cs, v2_api = _setup_connected_allowances(
        monkeypatch, tmp_path, control_url="https://api.engraphis.test/",
    )
    calls: list[str] = []

    def _fake_fetch(control_url: str, path: str, access_token: str, deadline: float):
        assert control_url == "https://api.engraphis.test"
        assert access_token == "tok_secret_never_returned"
        calls.append(path)
        if path == "/v1/llm/usage":
            return (
                {
                    "available": True,
                    "provider": "OpenRouter",
                    "windows": [
                        {
                            "seconds": 86400,
                            "limit": 100,
                            "remaining_requests": 87,
                            "next_release_at": "2026-11-28T00:00:00Z",
                        }
                    ],
                },
                "ok",
            )
        if path == "/v1/jev/usage":
            return (
                {"available": True, "windows": [{"seconds": 86400, "limit": 250, "remaining_decisions": 241}]},
                "ok",
            )
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(v2_api, "_fetch_cloud_usage_json", _fake_fetch)

    first = client.get("/api/v2/cloud/allowances")
    assert first.status_code == 200
    assert first.headers.get("cache-control") == "no-store"
    body = first.json()
    assert body["connected"] is True and body["cached"] is False and body["plan"] == "pro"
    assert body["llm"]["available"] is True and body["llm"]["remaining"] == 87 and body["llm"]["used"] == 13
    assert body["llm"]["resets_at"] == "2026-11-28T00:00:00Z" and body["llm"]["status"] == "available"
    assert body["jev"]["available"] is True and body["jev"]["remaining"] == 241 and body["jev"]["used"] == 9
    assert "provider" not in body["llm"]
    assert "openrouter" not in first.text.lower() and "tok_secret_never_returned" not in first.text
    assert calls == ["/v1/llm/usage", "/v1/jev/usage"]

    second = client.get("/api/v2/cloud/allowances")
    assert second.status_code == 200 and second.headers.get("cache-control") == "no-store"
    assert second.json()["cached"] is True and second.json()["llm"]["remaining"] == 87
    assert calls == ["/v1/llm/usage", "/v1/jev/usage"]

    refreshed = client.get("/api/v2/cloud/allowances?refresh=true")
    assert refreshed.status_code == 200 and refreshed.json()["cached"] is False
    assert calls == ["/v1/llm/usage", "/v1/jev/usage", "/v1/llm/usage", "/v1/jev/usage"]


def test_cloud_allowances_sanitizes_vendor_and_never_caches_transient_failures(
    monkeypatch, tmp_path
):
    """Vendor strings are sanitized and partial/offline failures are never cached for 60s."""
    client, _cs, v2_api = _setup_connected_allowances(
        monkeypatch, tmp_path, org_id="org_2", plan="team", access_state="trial", token="tok_2",
    )
    attempt = {"n": 0}

    def _fake_fetch(control_url: str, path: str, access_token: str, deadline: float):
        if path == "/v1/llm/usage":
            attempt["n"] += 1
            if attempt["n"] == 1:
                return ({"available": False, "status": "OpenRouter quota paused"}, "ok")
            return ({"available": True, "windows": [{"seconds": 86400, "limit": 100, "remaining_requests": 99}]}, "ok")
        if attempt["n"] == 1:
            return (None, "offline")
        return ({"available": True, "windows": [{"seconds": 86400, "limit": 250, "remaining_decisions": 249}]}, "ok")

    monkeypatch.setattr(v2_api, "_fetch_cloud_usage_json", _fake_fetch)

    first = client.get("/api/v2/cloud/allowances")
    assert first.status_code == 200
    body = first.json()
    assert "openrouter" not in first.text.lower() and "managed AI" in body["llm"]["status"]
    assert body["jev"]["available"] is False and body["jev"]["status"] == "offline"

    # Transient failure must not be cached: next call retries immediately and succeeds.
    recovered = client.get("/api/v2/cloud/allowances")
    assert recovered.status_code == 200 and recovered.json()["cached"] is False
    assert recovered.json()["llm"]["remaining"] == 99 and recovered.json()["jev"]["remaining"] == 249


def test_cloud_allowances_session_isolation_toctou_and_402_denial(monkeypatch, tmp_path):
    """Cache is isolated per person session, TOCTOU origin swap fails closed, and 402 propagates denial."""
    import io
    import time
    import urllib.error

    from engraphis import hosted_client

    client, cloud_session, v2_api = _setup_connected_allowances(monkeypatch, tmp_path)
    real_fetch = v2_api._fetch_cloud_usage_json
    state = {"digest": "aaaa111122223333", "remaining": 80}
    monkeypatch.setattr(cloud_session, "credential_family_fingerprint", lambda: state["digest"])

    def _fake_fetch(control_url: str, path: str, access_token: str, deadline: float):
        if path == "/v1/llm/usage":
            return ({"available": True, "windows": [{"seconds": 86400, "limit": 100, "remaining_requests": state["remaining"]}]}, "ok")
        return ({"available": True, "windows": [{"seconds": 86400, "limit": 250, "remaining_decisions": 200}]}, "ok")

    monkeypatch.setattr(v2_api, "_fetch_cloud_usage_json", _fake_fetch)
    assert client.get("/api/v2/cloud/allowances").json()["llm"]["remaining"] == 80
    # Different session digest in the same org must not receive Person A's cached allowance.
    state["digest"] = "bbbb444455556666"
    state["remaining"] = 42
    second = client.get("/api/v2/cloud/allowances")
    assert second.json()["cached"] is False and second.json()["llm"]["remaining"] == 42

    # TOCTOU: control URL mutates during access_for_workspace -> fail closed with 0 usage fetches.
    v2_api._clear_cloud_allowances_cache()
    origin = {"url": "https://api.engraphis.test"}
    monkeypatch.setattr(cloud_session, "credential_bound_control_url", lambda: origin["url"])

    def _mutating_access(workspace_id, *, require_compute=True, deadline=None, billing_denial_binding=None):
        origin["url"] = "https://evil.engraphis.test"
        return ("tok_secret", "org_test_allowances", "")

    monkeypatch.setattr(cloud_session, "access_for_workspace", _mutating_access)
    monkeypatch.setattr(
        v2_api,
        "_fetch_cloud_usage_json",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not fetch after origin swap")),
    )
    toctou = client.get("/api/v2/cloud/allowances")
    assert toctou.status_code == 200 and toctou.json()["llm"]["status"] == "unavailable"
    assert toctou.json()["jev"]["status"] == "unavailable"

    # A usage response reports its own denial without changing the saved account's grants.
    denied = []
    monkeypatch.setattr(cloud_session, "record_billing_denial", lambda: denied.append(True) or True)

    class _Opener402:
        def open(self, req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 402, "Payment Required", {}, io.BytesIO(b""))

    monkeypatch.setattr(hosted_client, "build_pinned_https_opener", lambda *h: _Opener402())
    payload, status = real_fetch(
        "https://api.engraphis.test", "/v1/llm/usage", "tok_x", time.monotonic() + 5.0
    )
    assert payload is None and status == "unauthorized" and denied == []

    class _RespNaN:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return b'{"available": true, "limit": NaN}'

    class _OpenerNaN:
        def open(self, req, timeout=None):
            return _RespNaN()

    monkeypatch.setattr(hosted_client, "build_pinned_https_opener", lambda *h: _OpenerNaN())
    monkeypatch.setattr("engraphis.http_deadline.read_response", lambda resp, dl, max_bytes=0: resp.read())
    nan_payload, nan_status = real_fetch(
        "https://api.engraphis.test", "/v1/llm/usage", "tok_x", time.monotonic() + 5.0
    )
    assert nan_payload is None and nan_status == "unavailable"


def test_normalize_allowance_bucket_marks_zero_remaining_unavailable_as_exhausted():
    from engraphis.routes.v2_api import _normalize_allowance_bucket

    bucket = _normalize_allowance_bucket(
        {"available": False, "remaining_requests": 0, "limit": 100},
        remaining_key="remaining_requests",
        used_key="requests_used",
        default_limit=100,
        fallback_status="unavailable",
    )
    assert bucket["status"] == "exhausted"
    assert bucket["remaining"] == 0


def test_cloud_allowances_cache_expires_after_ttl_with_injected_clock(monkeypatch, tmp_path):
    """The 60s cache serves until the TTL boundary, then refetches (no real sleeping)."""
    import types

    client, _cs, v2_api = _setup_connected_allowances(monkeypatch, tmp_path)
    assert v2_api._CLOUD_ALLOWANCES_CACHE_TTL_SECONDS == 60
    clock = {"now": 1000.0}
    monkeypatch.setattr(
        v2_api, "time",
        types.SimpleNamespace(monotonic=lambda: clock["now"], time=lambda: 1.0),
    )
    calls: list[str] = []

    def _fake_fetch(control_url, path, access_token, deadline):
        calls.append(path)
        key = "remaining_requests" if path == "/v1/llm/usage" else "remaining_decisions"
        return ({"available": True, "windows": [{"seconds": 86400, "limit": 100, key: 5}]}, "ok")

    monkeypatch.setattr(v2_api, "_fetch_cloud_usage_json", _fake_fetch)
    assert client.get("/api/v2/cloud/allowances").json()["cached"] is False
    assert len(calls) == 2
    clock["now"] += 59.9
    assert client.get("/api/v2/cloud/allowances").json()["cached"] is True
    assert len(calls) == 2
    clock["now"] += 0.2
    assert client.get("/api/v2/cloud/allowances").json()["cached"] is False
    assert len(calls) == 4


def test_normalize_allowance_bucket_maps_known_reasons_and_keeps_zero_limit():
    from engraphis.routes.v2_api import _normalize_allowance_bucket

    def norm(payload):
        return _normalize_allowance_bucket(
            payload, remaining_key="remaining_requests", used_key="requests_used", default_limit=100,
        )

    assert norm({"available": False, "availability_reason": "not_configured"})["status"] == "not_configured"
    assert norm(
        {"available": False, "availability_reason": "rolling_allowance_exhausted"}
    )["status"] == "exhausted"
    assert norm({"available": False, "availability_reason": "brand_new_code"})["status"] == "unavailable"
    assert norm({"available": True, "limit": 0, "remaining_requests": 0})["limit"] == 0


def test_fetch_cloud_usage_json_separates_reconnect_from_billing_denials(monkeypatch):
    import io
    import time
    import urllib.error

    from engraphis import hosted_client
    from engraphis.routes import v2_api

    monkeypatch.setattr(v2_api, "_record_authoritative_denial", lambda: None)
    for code, expected in (
        (401, "reconnect_required"), (403, "reconnect_required"), (402, "unauthorized"),
        (404, "not_supported"), (500, "unavailable"),
    ):
        class _Opener:
            def open(self, req, timeout=None, _code=code):
                raise urllib.error.HTTPError(req.full_url, _code, "denied", {}, io.BytesIO(b""))

        monkeypatch.setattr(hosted_client, "build_pinned_https_opener", lambda *h, _o=_Opener: _o())
        payload, status = v2_api._fetch_cloud_usage_json(
            "https://api.engraphis.test", "/v1/llm/usage", "tok_x", time.monotonic() + 5.0,
        )
        assert payload is None and status == expected


def test_allowance_tile_survives_missing_bucket_and_words_each_status():
    import json
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    ledger = (Path(__file__).resolve().parents[1]
              / "engraphis" / "dashboard_assets" / "ledger.js").read_text(encoding="utf-8")
    tile_fn = ledger[ledger.index("  function formatAllowanceTile("):
                     ledger.index("\n  let cloudAllowancesRefreshInFlight")]
    script = (
        "const text = value => value == null ? '' : String(value);\n" + tile_fn + "\n"
        "const f = formatAllowanceTile;\n"
        "console.log(JSON.stringify({\n"
        "  missing: f(null, 'AI LLM calls', 100),\n"
        "  notSupported: f({status: 'not_supported'}, 'AI LLM calls', 100),\n"
        "  jevNotConfigured: f({status: 'not_configured', limit: 250}, 'Jev decision calls', 250),\n"
        "  unavailable: f({status: 'unavailable'}, 'AI LLM calls', 100),\n"
        "  offline: f({status: 'offline'}, 'AI LLM calls', 100),\n"
        "  zeroLimit: f({available: true, remaining: 0, limit: 0}, 'AI LLM calls', 100),\n"
        "}));\n"
    )
    proc = subprocess.run([node, "-"], input=script, capture_output=True, text=True,
                          timeout=30, check=True)
    tiles = json.loads(proc.stdout)
    # A first-load failure (no data at all) must render, not throw.
    assert tiles["missing"]["value"].startswith("Up to 100 AI LLM calls")
    assert "does not report live allowances" in tiles["notSupported"]["meta"]
    # The shared tile also renders Jev, so "not enabled" copy must not name a product.
    jev = tiles["jevNotConfigured"]["value"] + tiles["jevNotConfigured"]["meta"]
    assert "not enabled" in jev and "LLM" not in jev
    assert "could not be reached" in tiles["offline"]["meta"]
    assert "could not be reached" not in tiles["unavailable"]["meta"]
    assert tiles["zeroLimit"]["value"].startswith("0 / 0 ")


def test_cloud_allowances_dns_unresolved_reports_offline(monkeypatch):
    """CloudUrlUnresolved (a ValueError subclass) must map to offline, not unavailable."""
    from fastapi import Response
    from engraphis import cloud_session, hosted_client
    from engraphis.routes import v2_api

    v2_api._clear_cloud_allowances_cache()
    monkeypatch.setattr(v2_api, "hosted_plan_summary", lambda: {"plan": "pro", "access_state": "active"})
    monkeypatch.setattr(cloud_session, "configured", lambda require_compute=False: True)
    monkeypatch.setattr(cloud_session, "credential_bound_control_url", lambda: "https://api.engraphis.test")
    monkeypatch.setattr(
        hosted_client,
        "validate_cloud_base_url",
        lambda url: (_ for _ in ()).throw(hosted_client.CloudUrlUnresolved("DNS offline")),
    )

    body = v2_api.get_cloud_allowances(Response(), refresh=True)
    assert body["connected"] is True
    assert body["llm"]["status"] == "offline"
    assert body["jev"]["status"] == "offline"


def test_cloud_allowances_refreshes_access_state_after_token_denial(monkeypatch):
    """A 401/402/403 from access_for_workspace must return updated access_state, not stale active."""
    from fastapi import Response
    from engraphis import cloud_session, hosted_client
    from engraphis.routes import v2_api

    v2_api._clear_cloud_allowances_cache()
    state = {"access_state": "active"}
    monkeypatch.setattr(v2_api, "hosted_plan_summary", lambda: {"plan": "pro", "access_state": state["access_state"]})
    monkeypatch.setattr(cloud_session, "configured", lambda require_compute=False: True)
    monkeypatch.setattr(cloud_session, "credential_bound_control_url", lambda: "https://api.engraphis.test")
    monkeypatch.setattr(hosted_client, "validate_cloud_base_url", lambda url: url)

    def _deny():
        pytest.fail("an allowance read changed the saved entitlement")

    monkeypatch.setattr(v2_api, "_record_authoritative_denial", _deny)
    monkeypatch.setattr(v2_api, "_cloud_allowances_session_fingerprint", lambda: "person-a")

    monkeypatch.setattr(
        cloud_session,
        "access_for_workspace",
        lambda *a, **kw: (_ for _ in ()).throw(
            cloud_session.CloudSessionError("billing required", status=402)
        ),
    )

    body = v2_api.get_cloud_allowances(Response(), refresh=True)
    assert body["access_state"] == "unauthorized"
    assert body["llm"]["status"] == "unauthorized"


@pytest.mark.parametrize("switch_at", ["mint", "usage"])
def test_cloud_allowances_withholds_replaced_session_results(monkeypatch, switch_at):
    from fastapi import Response
    from engraphis import cloud_session, hosted_client
    from engraphis.routes import v2_api

    v2_api._clear_cloud_allowances_cache()
    v2_api._AUTHORITATIVE_DENIAL_PENDING.clear()
    fp = {"value": "session:user-a"}
    monkeypatch.setattr(v2_api, "hosted_plan_summary", lambda: {"plan": "team", "access_state": "active"})
    monkeypatch.setattr(cloud_session, "configured", lambda require_compute=False: True)
    monkeypatch.setattr(cloud_session, "credential_bound_control_url", lambda: "https://api.engraphis.test")
    monkeypatch.setattr(hosted_client, "validate_cloud_base_url", lambda url: url)
    monkeypatch.setattr(v2_api, "_cloud_allowances_session_fingerprint", lambda: fp["value"])

    def _access(*a, **kw):
        if switch_at == "mint":
            fp["value"] = "session:user-b"
        return ("tok_a", "org_1", None)

    monkeypatch.setattr(cloud_session, "access_for_workspace", _access)
    def _usage(*a, **kw):
        assert switch_at == "usage", "a replaced token was sent to an allowance endpoint"
        fp["value"] = "session:user-b"
        return {"available": True, "limit": 100, "remaining_requests": 42}, "ok"

    monkeypatch.setattr(v2_api, "_fetch_cloud_usage_json", _usage)

    body = v2_api.get_cloud_allowances(Response(), refresh=True)
    assert body["llm"]["remaining"] is None and body["jev"]["remaining"] is None
    assert len(v2_api._CLOUD_ALLOWANCES_CACHE) == 0


@pytest.mark.parametrize("status,expected", [(401, "reconnect_required"), (403, "reconnect_required"),
                                              (402, "unauthorized")])
@pytest.mark.parametrize("reconnect", [False, True])
def test_allowance_refresh_reports_current_credential_denial_without_revoking_plan(
    monkeypatch, tmp_path, status, expected, reconnect,
):
    from engraphis import cloud_session, hosted_client
    from engraphis.routes import v2_api

    client, _ = _client(monkeypatch, tmp_path)
    monkeypatch.setattr(cloud_session, "validate_cloud_base_url", lambda url: url)
    monkeypatch.setattr(cloud_session, "_reachable_cloud_base_url", lambda url: url)
    monkeypatch.setattr(hosted_client, "validate_cloud_base_url", lambda url: url)
    monkeypatch.setattr(v2_api, "hosted_plan_summary", lambda: {"plan": "pro", "access_state": "active"})
    cloud_session.save_bootstrap(
        {"refresh_credential": "sample-refresh", "organization_id": "sample-org",
         "cloud_access_active": True, "plan": "pro"}, control_url="https://control.example.test",
    )

    def denied(*args, **kwargs):
        raise cloud_session._refresh_http_error(status)

    monkeypatch.setattr(cloud_session, "_post_refresh", denied)
    if reconnect:
        mint = cloud_session.access_for_workspace

        def reconnect_then_return(*args, **kwargs):
            try:
                return mint(*args, **kwargs)
            except cloud_session.CloudSessionError:
                cloud_session.save_bootstrap(
                    {"refresh_credential": "new-fixture", "organization_id": "new-org",
                     "cloud_access_active": True, "plan": "team"}, control_url="https://control.example.test",
                )
                raise

        monkeypatch.setattr(cloud_session, "access_for_workspace", reconnect_then_return)
    response = client.get("/api/v2/cloud/allowances?refresh=true")
    assert response.status_code == 200
    expected_status = "unavailable" if reconnect else expected
    assert response.json()["llm"]["status"] == expected_status
    assert response.json()["jev"]["status"] == expected_status
    assert cloud_session.saved_entitlement()["cloud_access_active"] is True


def test_allowance_refresh_waits_only_within_its_quota_budget(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Lock

    client, _, api = _setup_connected_allowances(monkeypatch, tmp_path)
    busy = Lock()
    monkeypatch.setattr(api, "_cloud_allowances_inflight_lock", lambda _key: busy)
    monkeypatch.setattr(api, "_CLOUD_ALLOWANCES_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(api, "_fetch_cloud_usage_json", lambda *args: (None, "offline"))
    with ThreadPoolExecutor(max_workers=1) as pool:
        busy.acquire()
        try:
            request = pool.submit(client.get, "/api/v2/cloud/allowances?refresh=true")
            response = request.result(timeout=2)
            assert busy.locked()
        finally:
            busy.release()
    assert response.status_code == 200
    body = response.json()
    assert body["llm"]["status"] == body["jev"]["status"] == "unavailable"
    assert body["llm"]["remaining"] is None and body["jev"]["remaining"] is None


@pytest.mark.parametrize("failure", ["timeout", "unsafe"])
def test_allowance_retirement_lock_failure_preserves_plan_and_budget(monkeypatch, tmp_path, failure):
    from contextlib import contextmanager

    client, session, api = _setup_connected_allowances(monkeypatch, tmp_path)
    fingerprints = iter(["person-a", "person-a", ""])
    monkeypatch.setattr(api, "_cloud_allowances_session_fingerprint", lambda: next(fingerprints))
    deadlines = []

    def retired(*args, deadline, billing_denial_binding, **kwargs):
        deadlines.append(deadline)
        billing_denial_binding.retired_family_fingerprint = "person-a"
        raise session.CloudSessionError("revoked", status=401)

    @contextmanager
    def unavailable(binding, *, deadline=None):
        deadlines.append(deadline)
        if failure == "unsafe":
            raise session.CloudSessionError("unavailable", status=409)
        if failure == "timeout":
            raise TimeoutError("deadline reached")
        yield

    monkeypatch.setattr(session, "access_for_workspace", retired)
    monkeypatch.setattr(session, "entitlement_settlement", unavailable)
    response = client.get("/api/v2/cloud/allowances?refresh=true")
    assert len(deadlines) == 2 and deadlines[0] is not None and deadlines[1] == deadlines[0]
    assert response.status_code == 200
    body = response.json()
    assert body["llm"]["status"] == body["jev"]["status"] == "unavailable"
    assert body["access_state"] == "active"
