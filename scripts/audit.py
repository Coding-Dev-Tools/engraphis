#!/usr/bin/env python3
"""engraphis-audit - 60-second offline proof of coding-agent memory reliability.

Runs a fast, deterministic, zero-network self-test in an isolated in-memory SQLite
database (never touching ENGRAPHIS_DB_PATH, ENGRAPHIS_DB_KEY, or ~/.engraphis/config.env):

  1. Bi-temporal supersession: confirms a superseded decision (JWT -> PASETO) is
     replaced in current recall while its historical predecessor stays inspectable.
  2. Scope isolation: confirms repo boundaries prevent cross-repository leakage.
  3. Grounded abstention: confirms an undocumented question explicitly abstains
     instead of fabricating a plausible answer from nearest neighbors.

Optionally inspects a local git repository read-only (--repo PATH) to report whether
a usable recent commit subject exists. Repository-controlled text is never included
in the output or copyable diagnostic prompt.

    engraphis-audit
    engraphis audit --repo .
    engraphis audit --markdown
    engraphis audit --json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Optional

from engraphis import __version__
from engraphis.backends.embedder_deterministic import DeterministicEmbedder
from engraphis.backends.reranker import IdentityReranker
from engraphis.backends.vector_numpy import NumpyVectorIndex
from engraphis.core.engine import MemoryEngine
from engraphis.core.secrets import redact_secrets
from engraphis.core.store import Store
from engraphis.service import MemoryService

AUDIT_URL = "https://engraphis.com/10-minute-test?utm_source=cli&utm_medium=referral&utm_campaign=ten_minute_test&utm_content=engraphis_audit"
MAX_GIT_SUBJECT_OUTPUT_BYTES = 6_144

_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")

AUDIT_FACTS: tuple[dict[str, Any], ...] = (
    {
        "content": "Checkout API uses JWT access tokens.",
        "workspace": "acme-api",
        "repo": "checkout",
        "title": "Legacy checkout token format",
        "subject_key": "auth.token_format",
        "claim_kind": "decision",
        "importance": 0.7,
    },
    {
        "content": "Checkout API uses PASETO access tokens.",
        "workspace": "acme-api",
        "repo": "checkout",
        "title": "Checkout token format",
        "subject_key": "auth.token_format",
        "claim_kind": "decision",
        "importance": 0.9,
    },
    {
        "content": "The November auth migration replaced JWT with PASETO to retire the legacy signer.",
        "workspace": "acme-api",
        "repo": "checkout",
        "title": "Auth migration reason",
        "subject_key": "auth.migration_reason",
        "claim_kind": "decision",
        "importance": 0.85,
    },
    {
        "content": "Stripe webhook handlers must be idempotent by event id and store processed ids before mutating billing state.",
        "workspace": "acme-api",
        "repo": "billing",
        "title": "Billing webhook idempotency",
        "subject_key": "billing.webhook_idempotency",
        "claim_kind": "convention",
        "importance": 0.9,
    },
    {
        "content": "Dashboard components use design tokens in styles/tokens.css rather than hardcoded hex colors.",
        "workspace": "acme-web",
        "repo": "dashboard",
        "title": "Dashboard styling tokens",
        "subject_key": "web.styling",
        "claim_kind": "convention",
        "importance": 0.75,
    },
)

DEFAULT_DIAGNOSTIC_PROMPT = (
    "Without guessing from surrounding code style, explain WHY this repository made "
    "[NAME ONE NON-OBVIOUS ARCHITECTURAL DECISION] and cite the exact decision record "
    "or commit where it was agreed, or state explicitly that you have no verified source."
)


def _sanitize_subject(raw: str) -> str:
    """Strip terminal control/ANSI escapes, redact secrets, and normalize dashes."""
    cleaned = _ANSI_RE.sub("", raw)
    cleaned = "".join(ch for ch in cleaned if unicodedata.category(ch) != "Cf")
    cleaned = _CTRL_RE.sub(" ", cleaned)
    cleaned = cleaned.replace("\u2014", "-").replace("\u2013", "-")
    cleaned = redact_secrets(cleaned)
    return " ".join(cleaned.strip().split())[:140]


def _ascii_safe(text: str) -> str:
    """Ensure terminal output stays printable ASCII across Windows cp1252 and UTF-8."""
    return text.replace("\u2014", "-").replace("\u2013", "-").encode("ascii", errors="replace").decode("ascii")


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _git_pointer(path: Path, base: Path, prefix: str = "") -> Path:
    if path.stat().st_size > 4096:
        raise ValueError("Git pointer file is too large")
    value = path.read_text(encoding="utf-8").strip()
    if prefix and not value.startswith(prefix):
        raise ValueError("Git pointer has an invalid prefix")
    value = value[len(prefix):].strip() if prefix else value
    if not value or "\n" in value:
        raise ValueError("Git pointer has an invalid path")
    target = Path(value)
    return (target if target.is_absolute() else base / target).resolve()


def _linked_worktree_metadata_roots(marker: Path, worktree_root: Path) -> Optional[tuple[Path, ...]]:
    """Resolve linked-worktree gitdir/commondir files without invoking Git."""
    try:
        gitdir = _git_pointer(marker, worktree_root, "gitdir: ")
        if not gitdir.is_dir():
            return None
        commondir_file = gitdir / "commondir"
        if commondir_file.is_symlink() and not commondir_file.is_file():
            return None
        commondir = (
            _git_pointer(commondir_file, gitdir)
            if commondir_file.is_file()
            else gitdir
        )
        return (gitdir, commondir) if commondir.is_dir() else None
    except (OSError, RuntimeError, ValueError):
        return None


def _git_worktree_roots(target: Path) -> Optional[tuple[Path, ...]]:
    """Find requested/resolved worktrees and linked Git metadata roots without Git."""
    try:
        expanded = target.expanduser()
        lexical = Path(os.path.abspath(expanded))
        resolved = expanded.resolve()
        if not resolved.is_dir():
            return ()
        roots = []
        candidates = (*lexical.parents, lexical, *resolved.parents, resolved)
        for candidate in candidates:
            marker = candidate / ".git"
            if marker.is_dir() or marker.is_file():
                for root in (candidate, candidate.resolve()):
                    if root not in roots:
                        roots.append(root)
                if marker.is_file():
                    metadata_roots = _linked_worktree_metadata_roots(marker, candidate.resolve())
                    if metadata_roots is None:
                        return None
                    for root in metadata_roots:
                        if root not in roots:
                            roots.append(root)
            elif marker.exists() or marker.is_symlink():
                return None
        return tuple(roots)
    except (OSError, RuntimeError, ValueError):
        return None


def _resolve_git(target: Path) -> Optional[str]:
    """Find git by walking absolute PATH entries only.

    Never searches the current directory or relative PATH entries, and skips PATH
    directories inside every enclosing worktree, including nested repositories and linked
    worktrees. This prevents a repository-controlled git executable from winning PATH
    resolution.
    """
    is_windows = os.name == "nt"
    if is_windows:
        exts = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e]
        names = ["git" + e.lower() for e in exts if e.lower() in (".exe", ".com")] or ["git.exe"]
    else:
        names = ["git"]
    try:
        expanded_target = target.expanduser()
        lexical_target = Path(os.path.abspath(expanded_target))
        resolved_target = expanded_target.resolve()
        cwd = Path.cwd().resolve()
    except OSError:
        return None
    except (RuntimeError, ValueError):
        return None
    worktree_roots = _git_worktree_roots(expanded_target)
    if worktree_roots is None:
        return None
    cwd_worktree_roots = _git_worktree_roots(cwd)
    if cwd_worktree_roots is None:
        return None

    def is_repository_path(path: Path) -> bool:
        return (
            path == cwd
            or _is_within(path, lexical_target)
            or _is_within(path, resolved_target)
            or any(_is_within(path, root) for root in worktree_roots)
            or any(_is_within(path, root) for root in cwd_worktree_roots)
        )

    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if is_windows and len(entry) >= 2 and entry[0] == '"' and entry[-1] == '"':
            entry = entry[1:-1]
        if not entry or not os.path.isabs(entry):
            continue
        try:
            lexical_folder = Path(os.path.abspath(entry))
            folder = Path(entry).resolve()
        except (OSError, RuntimeError):
            continue
        if is_repository_path(lexical_folder) or is_repository_path(folder):
            continue
        for name in names:
            candidate = folder / name
            if candidate.is_file() and (is_windows or os.access(candidate, os.X_OK)):
                try:
                    resolved_candidate = candidate.resolve()
                except (OSError, RuntimeError, ValueError):
                    continue
                if is_repository_path(candidate) or is_repository_path(resolved_candidate):
                    continue
                return str(candidate)
    return None


def _read_recent_git_subject(repo_path: Path) -> Optional[str]:
    """Read the most recent non-merge commit subject from a local git repo (offline, read-only)."""
    try:
        requested_target = repo_path.expanduser()
        target = requested_target.resolve()
        if not target.exists() or not target.is_dir():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_ASKPASS"] = ""
    # No GIT_CEILING_DIRECTORIES: `--repo` may name a subdirectory of a repository, and
    # git's upward discovery from a path the user chose exposes nothing new.
    git = _resolve_git(requested_target)
    if git is None:
        print("engraphis-audit: git not found on an absolute PATH entry; using generic prompt.",
              file=sys.stderr)
        return None
    try:
        process = subprocess.Popen(
            [
                git,
                "--no-pager",
                "-c",
                "protocol.allow=never",
                "-c",
                "log.showSignature=false",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "gc.auto=0",
                "-C",
                str(target),
                "log",
                "--no-show-signature",
                "--no-merges",
                "-n",
                "10",
                "--format=%<(140,trunc)%s",
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    output = bytearray()
    overflow = False
    timed_out = threading.Event()

    def stop_after_timeout() -> None:
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                return
            timed_out.set()

    timer = threading.Timer(3.0, stop_after_timeout)
    timer.daemon = True
    timer.start()
    try:
        if process.stdout is None:
            return None
        # Display-width truncation can still emit unbounded zero-width Unicode text.
        # Read no more than the fixed byte budget before stopping the child.
        while len(output) <= MAX_GIT_SUBJECT_OUTPUT_BYTES:
            chunk = os.read(
                process.stdout.fileno(),
                min(4096, MAX_GIT_SUBJECT_OUTPUT_BYTES + 1 - len(output)),
            )
            if not chunk:
                break
            output.extend(chunk)
        if len(output) > MAX_GIT_SUBJECT_OUTPUT_BYTES:
            overflow = True
            try:
                process.kill()
            except OSError:
                pass
        return_code = process.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        timed_out.set()
        try:
            process.kill()
        except OSError:
            pass
        return_code = process.wait()
    except (OSError, subprocess.SubprocessError):
        try:
            process.kill()
        except OSError:
            pass
        return_code = process.wait()
    finally:
        timer.cancel()
        if process.stdout is not None:
            process.stdout.close()

    if overflow:
        print(
            "engraphis-audit: recent commit subjects exceed the safe output limit; "
            "using generic prompt.",
            file=sys.stderr,
        )
        return None
    if timed_out.is_set():
        print(
            "engraphis-audit: reading recent commit subjects timed out; using generic prompt.",
            file=sys.stderr,
        )
        return None
    if return_code != 0 or not output:
        print(
            f"engraphis-audit: no commit subject from --repo {target} (not a git repository, "
            "unreadable, or git refused it as unsafe); using generic prompt.",
            file=sys.stderr,
        )
        return None
    stdout = output.decode("utf-8", errors="replace")
    lines = [_sanitize_subject(raw_line) for raw_line in stdout.splitlines()]
    for subject in lines:
        if len(subject) >= 12 and not subject.lower().startswith(("bump ", "chore(deps")):
            return subject
    for subject in lines:
        if subject:
            return subject
    return None


def build_diagnostic_prompt(repo_path: Optional[Path] = None) -> tuple[str, bool]:
    """Build the static copyable prompt and report whether a safe commit subject exists."""
    if repo_path is None:
        return DEFAULT_DIAGNOSTIC_PROMPT, False
    subject = _read_recent_git_subject(repo_path)
    return DEFAULT_DIAGNOSTIC_PROMPT, subject is not None


def _create_isolated_service() -> MemoryService:
    """Build a hermetically isolated offline MemoryService without touching host env/config."""
    store = Store(":memory:", connect=None, sqlite_durability="balanced")
    try:
        embedder = DeterministicEmbedder(384)
        index = NumpyVectorIndex(store, dim=embedder.dim)
        reranker = IdentityReranker()
        engine = MemoryEngine(
            store,
            embedder,
            index,
            reranker,
            auto_evolve=True,
            extractor=None,
            auto_extractor_factory=None,
            graph_extractor=None,
            graph_feeder=None,
            retention_supervisor=None,
            allow_automatic_critical_retention=False,
        )
        return MemoryService(engine)
    except BaseException:
        store.close()
        raise


def run_audit(*, repo_path: Optional[Path] = None) -> dict[str, Any]:
    """Execute the 3-check offline memory audit in an isolated in-memory SQLite DB."""
    started = time.perf_counter()
    service = _create_isolated_service()
    try:
        base_ts = time.time() - 3600.0
        for idx, fact in enumerate(AUDIT_FACTS):
            service.remember(**fact, valid_from=base_ts + idx * 60.0)

        # Check 1: Bi-temporal supersession (JWT -> PASETO)
        why_res = service.why(
            "checkout access token format",
            workspace="acme-api",
            repo="checkout",
            k=5,
        )
        answer_items = why_res.get("answer", [])
        active_texts = [str(item.get("content") or "") for item in answer_items]
        superseded_texts = [
            str(item.get("content") or "") for item in why_res.get("supersedes", [])
        ]
        has_paseto = any(
            str(item.get("content") or "").strip() == "Checkout API uses PASETO access tokens."
            or (
                item.get("subject_key") == "auth.token_format"
                and "PASETO" in str(item.get("content") or "")
            )
            for item in answer_items
        )
        has_jwt_superseded = any("JWT" in text for text in superseded_texts)
        no_live_jwt_only = not any(
            text.strip() == "Checkout API uses JWT access tokens." for text in active_texts
        )
        check1_passed = bool(has_paseto and has_jwt_superseded and no_live_jwt_only)

        # Check 2: Scope isolation (billing vs checkout vs dashboard)
        scope_res = service.recall(
            "Stripe webhook idempotency",
            workspace="acme-api",
            repo="checkout",
            k=5,
        )
        leaked_billing = any(
            "Stripe webhook" in str(item.get("content") or "")
            for item in scope_res.get("memories", [])
        )
        billing_res = service.recall(
            "Stripe webhook idempotency",
            workspace="acme-api",
            repo="billing",
            k=5,
        )
        found_in_billing = any(
            "Stripe webhook" in str(item.get("content") or "")
            for item in billing_res.get("memories", [])
        )
        web_res = service.recall(
            "Stripe webhook idempotency",
            workspace="acme-web",
            repo="dashboard",
            k=5,
        )
        leaked_to_web = any(
            "Stripe webhook" in str(item.get("content") or "")
            for item in web_res.get("memories", [])
        )
        check2_passed = bool((not leaked_billing) and (not leaked_to_web) and found_in_billing)

        # Check 3: Grounded abstention on an undocumented architectural choice
        abstain_res = service.grounded_recall(
            "Why did we select Apache Kafka for order notification queues?",
            workspace="acme-api",
            repo="checkout",
            k=5,
        )
        check3_passed = (
            isinstance(abstain_res, dict)
            and abstain_res.get("grounded") is False
            and abstain_res.get("abstained") is True
            and abstain_res.get("answer") == ""
            and isinstance(abstain_res.get("citations"), list)
            and len(abstain_res["citations"]) == 0
        )
    finally:
        service.close()

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
    prompt, commit_available = build_diagnostic_prompt(repo_path)

    checks = [
        {
            "id": "bitemporal_supersession",
            "title": "Bi-temporal supersession (JWT -> PASETO)",
            "passed": check1_passed,
            "illustrative_risk": "A flat context can keep both JWT and PASETO chunks with no validity state.",
            "with_engraphis": (
                "Returned active PASETO decision and preserved closed JWT record in supersedes history."
                if check1_passed
                else "Failed to separate active PASETO record from superseded JWT history."
            ),
        },
        {
            "id": "scope_isolation",
            "title": "Repository scope isolation (checkout vs billing)",
            "passed": check2_passed,
            "illustrative_risk": "A flat vector store can surface billing webhook rules in checkout queries.",
            "with_engraphis": (
                "Zero billing leakage in checkout scope; exact recall preserved in billing scope."
                if check2_passed
                else "Scope boundary leaked across repositories or missed target scope."
            ),
        },
        {
            "id": "grounded_abstention",
            "title": "Grounded abstention on undocumented decision",
            "passed": check3_passed,
            "illustrative_risk": "An agent can fabricate a plausible reason for Kafka from nearest neighbors.",
            "with_engraphis": (
                "Explicitly abstained (grounded=false, 0 citations) instead of guessing."
                if check3_passed
                else "Returned an ungrounded answer instead of abstaining."
            ),
        },
    ]

    passed_count = sum(1 for item in checks if item["passed"])
    return {
        "schema": "engraphis-audit/v1",
        "version": __version__,
        "offline": True,
        "elapsed_ms": elapsed_ms,
        "passed": passed_count == len(checks),
        "score": f"{passed_count}/{len(checks)}",
        "baseline_measured": False,
        "checks": checks,
        "repo_commit_available": commit_available if repo_path is not None else None,
        "diagnostic_prompt": prompt,
        "test_url": AUDIT_URL,
    }


def render_terminal(report: dict[str, Any]) -> str:
    """Format a compact, ASCII-safe terminal scorecard."""
    lines = [
        f"Engraphis Offline Memory Audit v{report['version']} ({report['elapsed_ms']} ms, isolated SQLite)",
        "=" * 74,
    ]
    for check in report["checks"]:
        badge = "[PASS]" if check["passed"] else "[FAIL]"
        lines.append(f"{badge} {check['title']}")
        lines.append(f"       Illustrative flat-context risk (not measured): {check['illustrative_risk']}")
        lines.append(f"       Engraphis check: {check['with_engraphis']}")
    commit_available = report.get("repo_commit_available")
    if commit_available is not None:
        status = "available" if commit_available else "not available"
        lines.extend(["", f"Recent local commit subject: {status} (text omitted)."])
    lines.extend(
        [
            "-" * 74,
            f"Score: {report['score']} checks passed (offline NumPy core, zero network calls).",
            "",
            "Paste this into a fresh Claude Code / Cursor / Codex / Cline / Zed / Windsurf session:",
            f"  {report['diagnostic_prompt']}",
            "",
            "Next steps:",
            '  1. Install MCP server: python -m pip install "engraphis[mcp]"',
            "  2. Initialize config:  engraphis-init",
            "  3. Pre-cache weights:  engraphis-init --prefetch",
            "  4. Full 4-step guide:  " + str(report["test_url"]),
        ]
    )
    return _ascii_safe("\n".join(lines))


def render_markdown(report: dict[str, Any]) -> str:
    """Format a shareable Markdown scorecard (strictly zero emdashes)."""
    lines = [
        f"### Engraphis Offline Memory Audit ({report['score']} passed in {report['elapsed_ms']} ms)",
        "",
        "| Check | Result | Engraphis Behavior |",
        "| --- | --- | --- |",
    ]
    for check in report["checks"]:
        status = "PASS" if check["passed"] else "FAIL"
        lines.append(f"| {check['title']} | {status} | {check['with_engraphis']} |")
    commit_available = report.get("repo_commit_available")
    if commit_available is not None:
        status = "available" if commit_available else "not available"
        lines.extend(["", f"Recent local commit subject: {status} (text omitted)."])
    lines.extend(
        [
            "",
            "**Agent diagnostic prompt:**",
            f"> {report['diagnostic_prompt']}",
            "",
            f"Run it locally: `uvx --from engraphis engraphis-audit` | [10-Minute Agent Memory Test]({report['test_url']})",
        ]
    )
    return "\n".join(lines).replace("\u2014", "-")


def _prog_name(argv: Optional[list[str]]) -> str:
    """`engraphis audit` keeps its name (scripts.entry sets argv[0]); otherwise the console name."""
    invoked = sys.argv[0] if argv is None and sys.argv else ""
    return invoked if invoked.startswith("engraphis ") else "engraphis-audit"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog=_prog_name(argv),
        description="Run a 60-second offline coding-agent memory audit in an isolated SQLite DB.",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=None,
        help=(
            "Optional local git repository path (read-only) to report whether a usable recent "
            "commit subject exists; subject text is never returned."
        ),
    )
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument(
        "--json",
        action="store_true",
        help="Output the structured audit report as JSON.",
    )
    fmt.add_argument(
        "--markdown",
        action="store_true",
        help="Output a compact shareable Markdown scorecard.",
    )
    args = parser.parse_args(argv)

    report = run_audit(repo_path=args.repo)
    if args.json:
        print(json.dumps(report, indent=2))
    elif args.markdown:
        print(render_markdown(report))
    else:
        print(render_terminal(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
