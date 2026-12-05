# Contributing to Engraphis

Engraphis is an Apache-2.0, local-first AI memory engine and MCP server.

## Setup
The NumPy-only core targets Python 3.9+; the MCP server and full stack require Python 3.10+.
```bash
git clone https://github.com/Coding-Dev-Tools/engraphis.git
cd engraphis
python -m venv .venv && pip install -e ".[test]"   # or ".[all,dev]" for full local stack
```

## Guidelines
- Build on the **v2 architecture** (`engraphis/core/`, `engraphis/backends/`, `engraphis/service.py`, `engraphis/mcp_server.py`); keep `engraphis/core/` free of concrete backend imports and runnable with `numpy` alone.
- Keep MCP contracts synchronized via `python scripts/export_mcp_contract.py`.
- Use conventional commits, keep PRs focused on one theme, and never commit secrets, `.env` files, or SQLite DBs.
- Report bugs/features via `.github/ISSUE_TEMPLATE/`; report security issues privately per [SECURITY.md](SECURITY.md) (`security@engraphis.dev`).

## Verification gate
```bash
ruff check . && python scripts/check_commercial_manifest.py && python scripts/export_mcp_contract.py --check
python -m pytest tests/ -q && pyright
python -m eval.harness --dataset eval/datasets/sample.jsonl --k 5
```

By contributing, you agree to the [Apache License 2.0](LICENSE) and [Code of Conduct](CODE_OF_CONDUCT.md).
