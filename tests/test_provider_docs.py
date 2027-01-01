"""Documentation contracts for supported LLM, Codex, and Command Code integrations."""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_single_provider_guide_covers_each_supported_setup():
    hub = _read("docs/LLM_PROVIDERS.md")
    for heading in (
        "## OpenAI",
        "## Anthropic Claude",
        "## Google Gemini",
        "## OpenRouter",
        "## Ollama",
        "## Cohere Command",
        "## Other OpenAI-compatible endpoints",
        "## Command Code",
    ):
        assert heading in hub

    for path in (
        "docs/COMMAND_CODE_INTEGRATION.md",
        "docs/OLLAMA.md",
        "docs/providers/OPENAI.md",
        "docs/providers/ANTHROPIC.md",
        "docs/providers/GOOGLE.md",
        "docs/providers/OPENROUTER.md",
        "docs/providers/COHERE_COMMAND.md",
        "docs/providers/OPENAI_COMPATIBLE.md",
    ):
        assert not (ROOT / path).exists(), path


def test_provider_guides_use_the_runtime_provider_contract():
    hub = _read("docs/LLM_PROVIDERS.md")
    for setting in (
        "ENGRAPHIS_LLM_PROVIDER=openai",
        "ENGRAPHIS_LLM_PROVIDER=anthropic",
        "ENGRAPHIS_LLM_PROVIDER=google",
        "ENGRAPHIS_LLM_PROVIDER=openrouter",
    ):
        assert setting in hub

    assert hub.count("ENGRAPHIS_LLM_PROVIDER=custom") >= 4
    assert "http://localhost:11434/v1" in hub
    assert "https://api.cohere.ai/compatibility/v1" in hub
    assert "native `cohere`" in hub


def test_provider_hub_documents_the_supported_environment_variables():
    hub = _read("docs/LLM_PROVIDERS.md")
    for name in (
        "ENGRAPHIS_LLM_PROVIDER",
        "ENGRAPHIS_LLM_MODEL",
        "ENGRAPHIS_LLM_API_KEY",
        "ENGRAPHIS_LLM_BASE_URL",
        "ENGRAPHIS_LLM_EXTRA_HEADERS",
    ):
        assert name in hub


def test_command_code_guide_covers_mcp_and_provider_api_boundaries():
    guide = _read("docs/LLM_PROVIDERS.md")

    for content in (
        "cmd mcp add --scope local",
        "cmd mcp list",
        "cmd mcp get engraphis",
        "/mcp",
        "`local`",
        "`project`",
        "`user`",
        "disables MCP tools in plan mode",
        "ENGRAPHIS_LLM_PROVIDER=custom",
        "https://api.commandcode.ai/provider/v1",
        '"x-cmd-zdr":"1"',
        "do not select a Claude model",
    ):
        assert content in guide


def test_codex_subscription_guide_covers_mcp_boundary():
    guide = _read("docs/LLM_PROVIDERS.md")
    for content in (
        "Codex subscription",
        "codex mcp add engraphis -- engraphis-mcp",
        "codex mcp list",
        "does not use ``ENGRAPHIS_LLM_PROVIDER``",
        "do not\nconfigure a local model endpoint",
    ):
        assert content in guide

def test_readme_and_env_example_link_to_the_provider_guides():
    readme = _read("README.md")
    provider_guide = _read("docs/LLM_PROVIDERS.md")
    assert (
        "[Agent and LLM provider setup](https://github.com/Coding-Dev-Tools/engraphis/blob/2922bc05125b2b2980c6a0cf2e1c3b0f1c32bbf1/"
        "docs/LLM_PROVIDERS.md)" in readme
    )
    assert (
        "[agent setup guide](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/"
        "docs/AGENT_CONNECT.md)" in readme
    )
    assert (
        "[agent setup guide](https://github.com/Coding-Dev-Tools/engraphis/blob/2922bc05125b2b2980c6a0cf2e1c3b0f1c32bbf1/"
        "docs/AGENT_CONNECT.md)" in readme
    )
    assert "Historical reference only (older release; do not use its installation instructions" in readme
    assert readme.index("[agent setup guide](https://github.com/Coding-Dev-Tools/engraphis/blob/2922bc05125b2b2980c6a0cf2e1c3b0f1c32bbf1/") < readme.index("Historical reference only")
    assert 'pip install "engraphis[all]"' in _read("docs/AGENT_CONNECT.md")
    assert 'pip install "engraphis[all]"' in provider_guide
    assert "Ollama" in provider_guide
    assert "Command Code Provider" in provider_guide
    assert "codex mcp add engraphis -- engraphis-mcp" in provider_guide
    assert "docs/LLM_PROVIDERS.md" in _read(".env.example")
