# Engraphis MCP Recipe: Windsurf

Connect Windsurf Cascade to Engraphis for local, bi-temporal repository memory with citations or explicit abstention.

## 1. Install and initialize

```bash
python -m pip install "engraphis[mcp]"
engraphis-init
engraphis-init --prefetch
```

## 2. Add to `~/.codeium/windsurf/mcp_config.json`

Paste the full env block printed by `engraphis-init` (`ENGRAPHIS_DB_PATH`, plus `ENGRAPHIS_DB_KEY_FILE` on encrypted installs):

```json
{
  "mcpServers": {
    "engraphis": {
      "command": "engraphis-mcp",
      "env": {
        "ENGRAPHIS_DB_PATH": "/absolute/path/to/engraphis.db"
      }
    }
  }
}
```

Run the offline 60-second check anytime: `engraphis-audit --repo .` (new in the next release after 1.7.14; until then run `uvx --from git+https://github.com/Coding-Dev-Tools/engraphis@0dcb7f8e1ac6a67cd2e24a93c64e6f1d5e040137 engraphis-audit --repo .`)
