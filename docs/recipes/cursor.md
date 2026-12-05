# Engraphis MCP Recipe: Cursor

Connect Cursor to Engraphis for scoped, bi-temporal repository memory with provenance citations and explicit abstention.

## 1. Install and initialize

```bash
python -m pip install "engraphis[mcp]"
engraphis-init
engraphis-init --prefetch
```

## 2. Add to `.cursor/mcp.json` (or global Cursor MCP settings)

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

## 3. Optional memory rule in `.cursor/rules/`

Save this as `.cursor/rules/engraphis.mdc` (the legacy `.cursorrules` file is deprecated):

```markdown
---
description: Engraphis memory discipline
alwaysApply: true
---
At the start of a task, call engraphis_session and engraphis_recall_context for this repo before proposing architectural changes. When a design constraint changes, record the updated decision with engraphis_remember and explain what it supersedes. Never invent decision history when recall abstains.
```

Run the offline 60-second check anytime: `engraphis-audit --repo .` (new in the next release after 1.7.14; until then run `uvx --from git+https://github.com/Coding-Dev-Tools/engraphis@adff3ecea3d8a812de35c26743f19230ce126581 engraphis-audit --repo .`)
