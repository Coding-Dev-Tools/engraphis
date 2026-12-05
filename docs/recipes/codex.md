# Engraphis MCP Recipe: Codex

Connect Codex CLI to Engraphis for scoped, bi-temporal decision recall across sessions (Apache-2.0, local SQLite).

## 1. Install and initialize

```bash
python -m pip install "engraphis[mcp]"
engraphis-init
engraphis-init --prefetch
```

## 2. Register Engraphis in Codex

Run the exact command printed by `engraphis-init` (including your `ENGRAPHIS_DB_PATH`), or run:

```bash
codex mcp add engraphis -- engraphis-mcp
```

## 3. Verify across two sessions

1. Record one repository constraint with `engraphis_remember`.
2. Start a fresh Codex session and query that decision with `engraphis_recall_context`.
3. Optional: install `"engraphis[all]"` and run `engraphis-dashboard` to inspect stored records and links at `http://127.0.0.1:8700`, or run `engraphis-audit --repo .` (new in the next release after 1.7.14; until then run `uvx --from git+https://github.com/Coding-Dev-Tools/engraphis@d33a7034910af0cd8fd8457857ccd1b593d7688e engraphis-audit --repo .`).
