# Contributing to Engraphis

Thank you for your interest in contributing to Engraphis. Engraphis is an Apache-2.0, local-first AI memory engine and MCP server.

## Development setup

The NumPy-only core targets Python 3.9+, while the MCP server and full local stack require Python 3.10+.

```bash
git clone https://github.com/Coding-Dev-Tools/engraphis.git
cd engraphis
python -m venv .venv
# Activate your virtual environment, then install offline test/lint/typecheck dependencies:
pip install -e ".[test]"
```

For the full local stack (dashboard, MCP, embeddings, and dev tools):

```bash
pip install -e ".[all,dev]"
```

## Architecture guidelines

- Build new features on the **v2 architecture** (`engraphis/core/`, `engraphis/backends/`, `engraphis/service.py`, `engraphis/mcp_server.py`). Only touch the legacy v1 server for compatibility fixes.
- Keep `engraphis/core/` free of concrete backend imports; depend only on Protocols in `engraphis/core/interfaces.py` and keep the core runnable offline with `numpy` alone.
- Keep MCP schemas and generated integration contracts synchronized with `python scripts/export_mcp_contract.py`.
- Never commit secrets, credentials, `.env` files, or local SQLite database files.

## Verification before opening a pull request

Run the offline verification gate locally:

```bash
ruff check .
python scripts/check_commercial_manifest.py
python scripts/export_mcp_contract.py --check
python -m pytest tests/ -q
python -m eval.harness --dataset eval/datasets/sample.jsonl --k 5
python -m eval.harness --dataset eval/datasets/codemem.jsonl --k 5
pyright
```

## Pull request guidelines

- Keep pull requests focused on a single theme with a clear description and test coverage.
- Use conventional commit messages (`feat:`, `fix:`, `docs:`, `ci:`, `refactor:`).
- Update relevant documentation (`README.md`, `docs/MCP_TOOLS.md`, `CHANGELOG.md`) in the same pull request when behavior changes.

## Reporting issues and security vulnerabilities

- Use the GitHub issue forms under `.github/ISSUE_TEMPLATE/` for bug reports and feature requests.
- For undisclosed security vulnerabilities, please follow [SECURITY.md](SECURITY.md) and email `security@engraphis.dev` instead of opening a public issue.

## Licensing

By submitting a contribution, you agree that your work will be licensed under the [Apache License 2.0](LICENSE) and abide by our [Code of Conduct](CODE_OF_CONDUCT.md).
