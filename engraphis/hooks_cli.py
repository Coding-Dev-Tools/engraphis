"""CLI entrypoint for ``engraphis hooks`` (install, briefing, capture).

Lives inside the ``engraphis`` package (invoked as ``python -m engraphis.hooks_cli``)
rather than top-level ``scripts/`` so a target repository with its own ``./scripts/``
folder can never shadow or hijack hook execution.

All heavy ``engraphis.config`` / ``engraphis.service`` imports stay lazy inside command
handlers (and inside the ``--hook-mode`` fail-open boundary) so ``hooks install`` never
imports PyTorch/FastAPI and broken local config never wedges a coding-agent session.

``--hook-mode`` is the contract installed hooks rely on: it always exits 0 (a Claude
Code Stop hook that exits 2 would keep the agent from stopping), tolerates stale or
unknown arguments, never downloads a model, and stops itself at an internal deadline
below the host timeout.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import stat
import sys
import threading
from pathlib import Path
from typing import Any, Optional, Sequence

if __package__ in (None, ""):
    _pkg_dir = str(Path(__file__).resolve().parent)
    _pkg_root = str(Path(__file__).resolve().parent.parent)
    if sys.path and sys.path[0] == _pkg_dir:
        sys.path[0] = _pkg_root
    elif _pkg_root not in sys.path:
        sys.path.insert(0, _pkg_root)

from engraphis.hooks import (
    HOOK_TIMEOUT_SECONDS,
    SUPPORTED_CLIENTS,
    build_session_briefing,
    capture_may_store_new,
    capture_result,
    default_client_settings_path,
    ephemeral_python_reason,
    extract_text_from_hook_payload,
    install_client_hooks,
    prepare_capture_candidates,
    stage_passive_capture,
    uninstall_client_hooks,
)

_SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HOOK_BUSY_TIMEOUT_MS = 500
_MAX_HOOK_INPUT_BYTES = 1_048_576
# Stay below the timeout written into every installed hook entry so the hook exits 0
# on its own instead of being killed by the host.
_HOOK_DEADLINE_SECONDS = max(1.0, HOOK_TIMEOUT_SECONDS - 2.0)
_HOOK_DEADLINE_ENV = "ENGRAPHIS_HOOK_DEADLINE_SECONDS"
# Hooks run on the host's blocking path: a model that is not already cached must fail
# fast (and fail open) rather than download from the Hugging Face Hub.
_HOOK_OFFLINE_ENV = ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
_HOOK_SUBCOMMANDS = ("briefing", "capture")


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _infer_repo_name(cwd: Optional[str] = None) -> Optional[str]:
    base = Path(cwd).expanduser() if cwd else Path.cwd()
    try:
        cur = base.resolve()
    except OSError:
        return None
    for candidate in (cur,) + tuple(cur.parents):
        if (candidate / ".git").exists():
            name = candidate.name or ""
            if _SAFE_REPO_RE.fullmatch(name):
                return name
            sanitized = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-_")[:128]
            return sanitized if sanitized and _SAFE_REPO_RE.fullmatch(sanitized) else None
    return None


def _is_missing_local_db(db_path: str) -> bool:
    if db_path == ":memory:" or db_path.startswith("file:"):
        return False
    return not Path(db_path).expanduser().is_file()


def _resolve_workspace_name(
    service: Any, explicit: Optional[str], *, repo: Optional[str], for_write: bool
) -> str:
    if explicit:
        return explicit
    resolved = service.resolve_workspace(None, repo=repo, for_write=for_write)
    if isinstance(resolved, dict):
        return str(resolved.get("workspace") or "default")
    return str(resolved or "default")


def _read_bounded_stdin() -> str:
    try:
        return sys.stdin.read(_MAX_HOOK_INPUT_BYTES)
    except OSError:
        return ""


def _read_bounded_file(path_str: str) -> str:
    from engraphis.hooks import _has_link_indirection

    path = Path(path_str).expanduser()
    if _has_link_indirection(path):
        raise ValueError(f"refusing to read symlinked capture input: {path}")
    lstat = os.lstat(path)
    if not stat.S_ISREG(lstat.st_mode):
        raise ValueError(f"capture input must be a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"capture input must be a regular file: {path}")
        if (st.st_dev, st.st_ino) != (lstat.st_dev, lstat.st_ino):
            raise ValueError(f"capture input changed during open: {path}")
        chunks: list[bytes] = []
        remaining = _MAX_HOOK_INPUT_BYTES
        while remaining > 0:
            block = os.read(fd, min(remaining, 16384))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        return b"".join(chunks).decode("utf-8", errors="replace")
    finally:
        os.close(fd)


def _hook_deadline_seconds() -> float:
    raw = os.environ.get(_HOOK_DEADLINE_ENV, "").strip()
    try:
        value = float(raw) if raw else _HOOK_DEADLINE_SECONDS
    except ValueError:
        return _HOOK_DEADLINE_SECONDS
    if not math.isfinite(value) or value <= 0 or value > 60:
        return _HOOK_DEADLINE_SECONDS
    return value


def _arm_hook_deadline(seconds: float) -> threading.Timer:
    """End the hook process with exit 0 once *seconds* elapse.

    A Claude Code ``async`` Stop hook has no host-enforced timeout, and a synchronous
    hook killed by its host reports an error, so the hook enforces its own wall-clock
    budget. SQLite transactions are atomic, so an interrupted write rolls back.
    """

    def _expire() -> None:
        try:
            sys.stderr.write("engraphis hooks: deadline exceeded\n")
            sys.stderr.flush()
        except Exception:
            pass
        os._exit(0)

    timer = threading.Timer(seconds, _expire)
    timer.daemon = True
    timer.start()
    return timer


def _open_service(
    db_override: Optional[str],
    *,
    hook_mode: bool = False,
    needs_embeddings: bool = True,
    use_reranker: bool = False,
    read_only: bool = False,
) -> tuple[Any, str]:
    from engraphis.config import settings
    from engraphis.core import store as store_module
    from engraphis.core.query_planner import DeterministicQueryPlanner
    from engraphis.service import MemoryService

    db_path = str(db_override) if db_override is not None else str(settings.db_path)
    resolved_db = (
        str(Path(db_path).expanduser())
        if db_path != ":memory:" and not db_path.startswith("file:")
        else db_path
    )
    raw_embed_dim = getattr(settings, "embed_dim", None)
    embed_dim = int(raw_embed_dim) if raw_embed_dim else 384
    embed_model = (settings.embed_model or None) if needs_embeddings else None
    if hook_mode and embed_model is not None:
        normalized_model = str(embed_model).strip().lower()
        embed_provider = str(
            os.environ.get("ENGRAPHIS_EMBED_PROVIDER") or getattr(settings, "embed_provider", "") or ""
        ).strip().lower()
        if (
            embed_provider not in ("", "local", "deterministic", "sentence-transformers", "st")
            or normalized_model.startswith(("api:", "openai:", "nvidia:", "nvidia-nim:", "nim:", "http://", "https://"))
        ):
            embed_model = None
    rerank_model = (
        (getattr(settings, "rerank_model", None) or None)
        if (use_reranker and needs_embeddings and not hook_mode)
        else None
    )
    # A hook must not sit in SQLite's 120 s connect-time busy wait while the MCP
    # server or dashboard holds a write lock. The timeout is fixed when the
    # connection is opened, so lower it for this open only.
    timeout_attr = "_SQLITE_CONNECT_TIMEOUT_SECONDS"
    previous_timeout = getattr(store_module, timeout_attr, None)
    if hook_mode and previous_timeout is not None:
        setattr(store_module, timeout_attr, _HOOK_BUSY_TIMEOUT_MS / 1000.0)
    try:
        # Pin all passive-hook service opens strictly offline/local so remote LLM/Jev
        # settings never egress unreviewed transcripts or stall synchronous IDE hooks.
        service = MemoryService.create(
            resolved_db,
            embed_model=embed_model,
            embed_dim=embed_dim,
            embed_revision=(getattr(settings, "embed_revision", None) or None),
            require_immutable_models=getattr(settings, "require_immutable_models", False),
            vector_backend=getattr(settings, "vector_backend", "auto"),
            rerank_model=rerank_model,
            rerank_revision=(getattr(settings, "rerank_revision", None) or None),
            allowed_workspaces=getattr(settings, "allowed_workspaces", None),
            extractor="none",
            graph_extractor="none",
            retention_supervisor="none",
            allow_automatic_critical_retention=False,
            query_planner=DeterministicQueryPlanner(),
            read_only=read_only,
        )
    finally:
        if hook_mode and previous_timeout is not None:
            setattr(store_module, timeout_attr, previous_timeout)
    if hook_mode:
        conn = getattr(getattr(service, "store", None), "conn", None)
        if conn is not None:
            try:
                conn.execute(f"PRAGMA busy_timeout = {_HOOK_BUSY_TIMEOUT_MS}")
            except Exception:
                pass
    return service, resolved_db


def _configured_db_location() -> tuple[Optional[str], Optional[bool]]:
    """Return the database path the installed hooks will open, and whether it exists."""
    try:
        from engraphis.config import settings

        db_path = str(settings.db_path)
    except Exception:
        return None, None
    if db_path == ":memory:" or db_path.startswith("file:"):
        return db_path, None
    path = Path(db_path).expanduser()
    return str(path), path.is_file()


def _cmd_install(args: argparse.Namespace) -> int:
    if args.project and args.client != "cursor":
        raise ValueError("--project applies to --client cursor only")
    settings_path = (
        Path(args.settings).expanduser()
        if args.settings
        else default_client_settings_path(args.client, project=args.project)
    )
    if args.uninstall:
        result = uninstall_client_hooks(args.client, settings_path, dry_run=args.dry_run)
        print(json.dumps(result, indent=2))
        return 0

    warnings: list[str] = []
    reason = ephemeral_python_reason(sys.executable)
    if reason:
        if not args.force:
            raise ValueError(
                f"refusing to pin hooks to a disposable interpreter ({reason}); install "
                "Engraphis into a persistent environment (for example `uv tool install "
                "engraphis` or a virtualenv) and rerun, or pass --force"
            )
        warnings.append(f"hooks are pinned to a disposable interpreter: {reason}")
    result = install_client_hooks(
        args.client,
        settings_path,
        include_stop=not args.no_stop,
        dry_run=args.dry_run,
    )
    db_path, db_exists = _configured_db_location()
    result["db_path"] = db_path
    result["db_exists"] = db_exists
    if db_path is None:
        warnings.append("could not resolve the Engraphis database path from the current config")
    elif db_exists is False:
        warnings.append(
            f"the hooks will use {db_path}, which does not exist yet; briefings and captures "
            "stay silent until Engraphis has created it"
        )
    result["warnings"] = warnings
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    print(json.dumps(result, indent=2))
    return 0


def _cmd_briefing(args: argparse.Namespace) -> int:
    raw_stdin = ""
    if args.hook_mode and not sys.stdin.isatty():
        raw_stdin = _read_bounded_stdin()
    # Only workspace/repo hints are needed here. The transcript body is never used,
    # so skip reading and JSONL-parsing it on every SessionStart.
    _, payload_meta = extract_text_from_hook_payload(
        raw_stdin, read_transcript=False
    ) if raw_stdin else ("", {})
    cwd_hint = str(payload_meta.get("cwd") or "") or None
    repo = args.repo or _infer_repo_name(cwd_hint)

    from engraphis.config import settings

    db_path = str(args.db) if args.db is not None else str(settings.db_path)
    # Never create a brand-new empty DB on disk during a read-only SessionStart briefing.
    if _is_missing_local_db(db_path):
        if args.json and not args.hook_mode:
            print(json.dumps({
                "workspace": args.workspace or "default", "repo": repo, "count": 0,
                "cited_ids": [], "context": "",
            }))
        return 0

    service, _ = _open_service(
        args.db,
        hook_mode=args.hook_mode,
        needs_embeddings=bool((args.query or "").strip()),
        use_reranker=True,
        # A SessionStart briefing runs while the MCP server or dashboard routinely
        # holds an active WAL. Store(read_only=True) requires a checkpointed file
        # (mode=ro&immutable=1) and raises otherwise, which `--hook-mode` would
        # swallow into an empty briefing. _is_missing_local_db() above already
        # guarantees this path never creates a new database on disk.
        read_only=False,
    )
    try:
        workspace = _resolve_workspace_name(service, args.workspace, repo=repo, for_write=False)
        result = build_session_briefing(
            service,
            workspace=workspace,
            repo=repo,
            query=args.query or "",
            max_chars=args.max_chars,
            client=args.client,
        )
    finally:
        service.close()

    if args.hook_mode:
        if result["hook_output"]:
            print(json.dumps(result["hook_output"]))
        return 0
    if args.json:
        print(json.dumps(result, indent=2))
    elif result["context"]:
        print(result["context"])
    return 0


def _emit_capture(args: argparse.Namespace, result: dict, *, skipped_stop_loop: bool) -> int:
    if args.hook_mode:
        return 0
    result = dict(result)
    result["skipped_stop_loop"] = skipped_stop_loop
    print(json.dumps(result, indent=2))
    return 0


def _cmd_capture(args: argparse.Namespace) -> int:
    raw_input = ""
    if args.file:
        raw_input = _read_bounded_file(args.file)
    elif args.stdin or not sys.stdin.isatty():
        raw_input = _read_bounded_stdin()

    extracted_text, payload_meta = extract_text_from_hook_payload(raw_input)
    skipped_stop_loop = bool(payload_meta.get("skipped_stop_loop"))
    candidates: list[tuple[str, str]] = []
    extracted = blocked = 0
    if not skipped_stop_loop and extracted_text.strip():
        candidates, extracted, blocked = prepare_capture_candidates(
            extracted_text, secret_mode=args.secret_mode, max_candidates=args.max_candidates
        )
    # Nothing durable (or only secrets): never open the database or load a model.
    if not candidates:
        return _emit_capture(
            args,
            capture_result(
                workspace=args.workspace, repo=args.repo, extracted=extracted,
                rejected_candidate_count=blocked, dry_run=args.dry_run,
            ),
            skipped_stop_loop=skipped_stop_loop,
        )

    from engraphis.config import settings

    cwd_hint = str(payload_meta.get("cwd") or "") or None
    repo = args.repo or _infer_repo_name(cwd_hint)
    db_path = str(args.db) if args.db is not None else str(settings.db_path)
    missing_db = _is_missing_local_db(db_path)
    if args.hook_mode and missing_db:
        return 0
    # Most turns repeat facts already stored. Settle that on a plain SQLite
    # connection so the embedding model is only built for genuinely new candidates.
    if not missing_db and not capture_may_store_new(
        db_path, [digest for _, digest in candidates], workspace=args.workspace, repo=repo
    ):
        return _emit_capture(
            args,
            capture_result(
                workspace=args.workspace, repo=repo, extracted=extracted,
                skipped_duplicates=len(candidates), rejected_candidate_count=blocked,
                dry_run=args.dry_run,
            ),
            skipped_stop_loop=False,
        )

    service, _ = _open_service(args.db, hook_mode=args.hook_mode, needs_embeddings=True)
    try:
        workspace = _resolve_workspace_name(service, args.workspace, repo=repo, for_write=True)
        result = stage_passive_capture(
            service,
            extracted_text,
            workspace=workspace,
            repo=repo,
            secret_mode=args.secret_mode,
            max_candidates=args.max_candidates,
            dry_run=args.dry_run,
        )
    finally:
        service.close()
    return _emit_capture(args, result, skipped_stop_loop=False)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="engraphis hooks",
        description="Install and run Engraphis passive coding-agent memory hooks.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_inst = sub.add_parser("install", help="Install or uninstall client hooks idempotently.")
    p_inst.add_argument("--client", choices=SUPPORTED_CLIENTS, required=True)
    p_inst.add_argument("--settings", default=None, help="Override client settings/hooks JSON path.")
    p_inst.add_argument(
        "--project",
        action="store_true",
        help="Cursor only: write ./.cursor/hooks.json instead of ~/.cursor/hooks.json.",
    )
    p_inst.add_argument(
        "--no-stop",
        action="store_true",
        help="Install the SessionStart briefing only and remove an Engraphis capture hook.",
    )
    p_inst.add_argument("--uninstall", action="store_true", help="Remove Engraphis hooks.")
    p_inst.add_argument("--dry-run", action="store_true", help="Preview changes without writing.")
    p_inst.add_argument(
        "--force",
        action="store_true",
        help="Install even when this Python lives in a disposable uv/uvx cache.",
    )

    p_brief = sub.add_parser("briefing", help="Emit a bounded turn-0 durable memory briefing.")
    p_brief.add_argument("--db", default=None, help="Override SQLite database path.")
    p_brief.add_argument("--workspace", default=None, help="Target workspace name.")
    p_brief.add_argument("--repo", default=None, help="Target repository name.")
    p_brief.add_argument("--query", default="", help="Optional scoping query.")
    p_brief.add_argument("--max-chars", type=int, default=1200)
    p_brief.add_argument("--client", choices=SUPPORTED_CLIENTS, default="claude")
    p_brief.add_argument("--hook-mode", action="store_true", help="Fail-open JSON hook stdout mode.")
    p_brief.add_argument("--json", action="store_true", help="Print the full result as JSON.")

    p_cap = sub.add_parser("capture", help="Stage durable candidates from Stop hook or text.")
    p_cap.add_argument("--db", default=None, help="Override SQLite database path.")
    p_cap.add_argument("--workspace", default=None, help="Target workspace name.")
    p_cap.add_argument("--repo", default=None, help="Target repository name.")
    p_cap.add_argument("--file", default=None, help="Read candidate text from a file.")
    p_cap.add_argument("--stdin", action="store_true", help="Read candidate text from stdin.")
    p_cap.add_argument("--secret-mode", choices=("reject", "redact"), default="reject")
    p_cap.add_argument("--max-candidates", type=int, default=5)
    p_cap.add_argument("--hook-mode", action="store_true", help="Fail-open mode for IDE hooks.")
    p_cap.add_argument("--dry-run", action="store_true")

    return parser


def _dispatch(args: argparse.Namespace) -> int:
    if args.subcommand == "install":
        return _cmd_install(args)
    if args.subcommand == "briefing":
        return _cmd_briefing(args)
    if args.subcommand == "capture":
        return _cmd_capture(args)
    return 2


def _run_hook_mode(raw_argv: list[str], *, arm_deadline: bool) -> int:
    """Run an installed hook command; every outcome exits 0."""
    saved_env = {name: os.environ.get(name) for name in _HOOK_OFFLINE_ENV}
    for name in _HOOK_OFFLINE_ENV:
        os.environ[name] = "1"
    timer = _arm_hook_deadline(_hook_deadline_seconds()) if arm_deadline else None
    try:
        try:
            args, unknown = build_parser().parse_known_args(raw_argv)
        except SystemExit:
            # A stale or mistyped command line in a host settings file must not turn
            # into a blocking exit status (exit 2 keeps a Claude Code turn running).
            return 0
        if unknown:
            print(f"engraphis hooks: ignored {len(unknown)} unrecognized argument(s)",
                  file=sys.stderr)
        if args.subcommand not in _HOOK_SUBCOMMANDS:
            print("engraphis hooks: --hook-mode applies to briefing and capture only",
                  file=sys.stderr)
            return 0
        args.hook_mode = True
        return _dispatch(args)
    except Exception as exc:
        # Fail open so local locks or bad config never wedge a turn; report only the
        # exception type, never its message (it can echo transcript or path content).
        print(f"engraphis hooks: {type(exc).__name__}", file=sys.stderr)
        return 0
    finally:
        if timer is not None:
            timer.cancel()
        for name, value in saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_utf8_stdio()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "--hook-mode" in raw_argv:
        # The wall-clock deadline ends the process, so only arm it for a real hook
        # process (argv from the command line), never for an in-process caller.
        return _run_hook_mode(raw_argv, arm_deadline=argv is None)
    args = build_parser().parse_args(raw_argv)
    try:
        return _dispatch(args)
    except Exception as exc:
        print(f"engraphis hooks: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
