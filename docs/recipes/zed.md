# Engraphis MCP Recipe: Zed

Connect Zed's Agent Panel to Engraphis via `context_servers` (Apache-2.0 local SQLite MCP server).

## 1. Install and initialize

```bash
python -m pip install "engraphis[mcp]"
engraphis-init
engraphis-init --prefetch
```

## 2. Add to Zed `settings.json`

Paste the full env block printed by `engraphis-init` (`ENGRAPHIS_DB_PATH`, plus `ENGRAPHIS_DB_KEY_FILE` on encrypted installs):

```json
{
  "context_servers": {
    "engraphis": {
      "command": "engraphis-mcp",
      "args": [],
      "env": {
        "ENGRAPHIS_DB_PATH": "/absolute/path/to/engraphis.db"
      }
    }
  }
}
```

Run the offline 60-second check anytime: `engraphis-audit --repo .` (new in the next release after 1.7.14; until then run `uvx --from git+https://github.com/Coding-Dev-Tools/engraphis@ea21447c67c405339d2766d3a2875997fcb2eda7 engraphis-audit --repo .`)
