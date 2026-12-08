"""Zero-friction passive capture, bounded turn-0 briefings, and client hook management.

Dependency-free core (stdlib only; no FastAPI, MCP, or PyTorch imports at module load)
compatible with Python 3.9+. Designed to pair with :mod:`engraphis.hooks_cli` so coding
agents (Claude Code, Cursor, Command Code) get:

1. Bounded turn-0 session briefings citing only ``prompt_eligible`` memories.
2. Deterministic, fail-closed secret-checked passive capture at session stop / commit,
   staged as ``source="passive-hook"`` (``review_state="pending"``) with normalized-hash
   deduplication across active, pending, quarantined, and retired scope records.
3. Idempotent, backup-first hook installation and uninstallation without touching
   unrelated user hooks. Engraphis entries are identified by their command signature,
   never by a non-schema key, so a host with a strict settings schema keeps loading
   the file.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shlex
import sqlite3
import stat
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from engraphis.core.fsutil import is_link_indirection
from engraphis.core.poisoning import prompt_eligible
from engraphis.core.secrets import SecretDetectedError, redact_secrets, reject_secrets

SUPPORTED_CLIENTS = ("claude", "cursor", "commandcode")
# Names written by pre-release builds of this installer. They are not part of any host
# schema, so new entries never carry them; they are still recognized for upgrade/removal.
BRIEFING_HOOK_NAME = "engraphis-session-briefing"
CAPTURE_HOOK_NAME = "engraphis-passive-capture"
LEGACY_CC_SESSION_KEY = "cc-engraphis-session-start"
HOOK_TIMEOUT_SECONDS = 10
_CAPTURE_SCAN_PAGE = 256
_PREFILTER_BUSY_TIMEOUT_SECONDS = 0.5

# Client -> ((event, subcommand), ...). Cursor's capture event was ``stop`` in an
# earlier pre-release build; uninstall and --no-stop still clean it up.
_CLIENT_EVENTS = {
    "claude": (("SessionStart", "briefing"), ("Stop", "capture")),
    "commandcode": (("SessionStart", "briefing"), ("Stop", "capture")),
    "cursor": (("sessionStart", "briefing"), ("afterAgentResponse", "capture")),
}
_CURSOR_LEGACY_CAPTURE_EVENTS = ("stop",)
_HOOK_SUBCOMMANDS = ("briefing", "capture")

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
# PowerShell treats these as quote characters even inside an argument.
_SMART_QUOTES = "‘’‚‛“”„"
_PS_BARE_ARG_RE = re.compile(r"[A-Za-z0-9_.-]+")
_PORTABLE_EXTRA_CHARS = frozenset("_.:/+~-")
_UV_CACHE_BUCKET_RE = re.compile(r"(?:archive|builds|environments)-v\d+")

# Deterministic signal markers identifying durable engineering knowledge rather than
# transient debug chatter.
_SIGNAL_PATTERNS = (
    re.compile(r"\b(?:decided|decision|architecture|architectural|invariant|convention)\b", re.I),
    re.compile(r"\b(?:never|always|must not|must always|do not|required to)\b", re.I),
    re.compile(r"\b(?:root cause|caused by|fixed by|fix:|workaround|gotcha|migration)\b", re.I),
    re.compile(r"\b(?:supersedes|replaced|deprecated|migrated from|switched from)\b", re.I),
    re.compile(r"\b(?:constraint|policy|security|rollback|runbook|adr)\b", re.I),
)
_NOISE_PREFIXES = (
    "hi ", "hello ", "thanks", "thank you", "sure,", "okay", "ok,", "got it",
    "let me ", "i will ", "i'll ", "running ", "checking ", "looking at ",
    "reading ", "editing ", "searching ", "```", "{", "[",
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LIST_PREFIX_RE = re.compile(r"^(?:[-*+•]\s+|\d+[.)]\s+|>\s+)")
_MIN_CANDIDATE_CHARS = 28
_MAX_CANDIDATE_CHARS = 600


def _strip_format_chars(text: str) -> str:
    """Drop Unicode format characters (category Cf: ZWSP, soft hyphen, BOM, bidi marks).

    They render as nothing, so leaving them in lets ``ghp_<ZWSP>...`` slip past the
    secret detectors while the stored text still reads as the original token.
    """
    if text.isascii():
        return text
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def normalize_candidate_text(text: str) -> str:
    """Strip control and invisible format characters and collapse whitespace stably."""
    cleaned = _strip_format_chars(_CONTROL_RE.sub("", str(text or "")))
    return " ".join(cleaned.split()).strip()


def candidate_content_hash(text: str) -> str:
    """Return a deterministic SHA-256 hex digest of normalized case-folded text."""
    norm = normalize_candidate_text(text).casefold()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def _extract_candidate_pairs(text: str, *, limit: int) -> list[tuple[str, str]]:
    """Return ``(raw_line, canonical_text)`` pairs for high-signal durable statements."""
    if not text or limit < 1:
        return []
    pairs: list[tuple[str, str]] = []
    seen_hashes: set[str] = set()
    in_fence = False

    for raw_line in str(text).splitlines():
        line = normalize_candidate_text(raw_line)
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not line:
            continue
        # Strip leading markdown list/quote prefixes cleanly.
        canonical = _LIST_PREFIX_RE.sub("", line).strip()
        if len(canonical) < _MIN_CANDIDATE_CHARS or len(canonical) > _MAX_CANDIDATE_CHARS:
            continue
        low = canonical.casefold()
        if any(low.startswith(prefix) for prefix in _NOISE_PREFIXES):
            continue
        if not any(rx.search(canonical) for rx in _SIGNAL_PATTERNS):
            continue
        digest = candidate_content_hash(canonical)
        if digest in seen_hashes:
            continue
        seen_hashes.add(digest)
        pairs.append((_LIST_PREFIX_RE.sub("", raw_line.strip()), canonical))
        if len(pairs) >= limit:
            break
    return pairs


def extract_durable_candidates(
    text: str, *, max_candidates: int = 5, scan_pool: Optional[int] = None
) -> list[str]:
    """Extract bounded, high-signal durable engineering statements from raw prose.

    Deterministic and offline (no LLM calls). Splits on newlines/bullets while skipping
    fenced code blocks, short chatter, and intra-batch duplicates.

    ``scan_pool`` widens the extraction window before the ``max_candidates`` cap is
    applied. Callers that deduplicate or filter against existing state must pass a
    larger pool, otherwise repeated tail lines fill the window and starve genuinely
    new candidates out of the batch entirely.
    """
    if max_candidates < 1:
        return []
    limit = max_candidates if scan_pool is None else max(max_candidates, scan_pool)
    return [canonical for _, canonical in _extract_candidate_pairs(text, limit=limit)]


def _secret_variants(*texts: str) -> list[tuple[str, str]]:
    """Return de-duplicated secret-check fields: each text plus its NFKC compatibility form."""
    fields: list[tuple[str, str]] = []
    seen: set[str] = set()
    for text in texts:
        for variant in (text, unicodedata.normalize("NFKC", text)):
            if variant not in seen:
                seen.add(variant)
                fields.append(("content", variant))
    return fields


def _screen_candidate_secrets(raw: str, canonical: str, secret_mode: str) -> Optional[str]:
    """Return text safe to store, or ``None`` when the candidate must be dropped.

    The detectors run on the raw line and on the canonical (control- and Cf-stripped)
    text, plus NFKC forms of both, so invisible or compatibility characters cannot hide
    a credential from one view while the other is what gets stored.
    """
    try:
        reject_secrets(_secret_variants(raw, canonical))
        return canonical
    except SecretDetectedError:
        if secret_mode == "reject":
            return None
    redacted = normalize_candidate_text(redact_secrets(canonical))
    try:
        reject_secrets(_secret_variants(redacted))
    except SecretDetectedError:
        return None
    return redacted


def prepare_capture_candidates(
    text: str, *, secret_mode: str = "reject", max_candidates: int = 5
) -> tuple[list[tuple[str, str]], int, int]:
    """Extract and secret-screen the capture scan pool without touching any database.

    Returns ``(candidates, extracted, rejected_candidate_count)`` where ``candidates`` is the
    ordered ``(text, content_hash)`` list that survived secret screening. The pool is
    deliberately wider than ``max_candidates`` so duplicates cannot starve new facts.
    """
    if secret_mode not in {"reject", "redact"}:
        raise ValueError(f"unsupported secret_mode: {secret_mode!r}")
    if max_candidates < 1:
        return [], 0, 0
    pairs = _extract_candidate_pairs(text, limit=max(max_candidates * 4, 25))
    prepared: list[tuple[str, str]] = []
    seen: set[str] = set()
    blocked = 0
    for raw, canonical in pairs:
        safe = _screen_candidate_secrets(raw, canonical, secret_mode)
        if safe is None:
            blocked += 1
            continue
        digest = candidate_content_hash(safe)
        if digest in seen:
            continue
        seen.add(digest)
        prepared.append((safe, digest))
    return prepared, len(pairs), blocked


def _has_link_indirection(path: Path) -> bool:
    """Return True if *path* or any existing ancestor is a symlink or NTFS junction."""
    absolute = Path(path).absolute()
    for candidate in (absolute, *absolute.parents):
        try:
            info = os.lstat(str(candidate))
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode) or is_link_indirection(info):
            return True
    return False


def _read_jsonl_assistant_tail(path: Path, *, max_messages: int = 6, max_bytes: int = 65536) -> str:
    """Safely read a bounded tail of a regular non-symlink JSONL transcript."""
    if _has_link_indirection(path):
        return ""
    try:
        linfo = os.lstat(str(path))
    except OSError:
        return ""
    if not stat.S_ISREG(linfo.st_mode):
        return ""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return ""
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (st.st_ino and linfo.st_ino and (st.st_dev, st.st_ino) != (linfo.st_dev, linfo.st_ino)):
            return ""
        size = st.st_size
        skipped_head = size > max_bytes
        if skipped_head:
            os.lseek(fd, size - max_bytes, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = max_bytes
        while remaining > 0:
            block = os.read(fd, min(remaining, 16384))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        raw_bytes = b"".join(chunks)
    except OSError:
        return ""
    finally:
        os.close(fd)
    if skipped_head:
        _, _, raw_bytes = raw_bytes.partition(b"\n")
    raw = raw_bytes.decode("utf-8", errors="replace")

    messages: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        # Claude Code JSONL wraps assistant turns as {"type": "assistant", "message": {"role": "assistant", "content": [...]}}.
        if obj.get("content") is None and isinstance(obj.get("message"), dict):
            obj = obj["message"]
        role = str(obj.get("role") or obj.get("type") or "").casefold()
        if role not in {"assistant", "model", "summary"}:
            continue
        content = obj.get("content")
        if isinstance(content, str) and content.strip():
            messages.append(content.strip())
        elif isinstance(content, list):
            parts = [
                str(block.get("text") or "")
                for block in content
                if isinstance(block, dict) and block.get("type") in {"text", "output_text"}
            ]
            joined = "\n".join(p for p in parts if p.strip())
            if joined:
                messages.append(joined)
    return "\n".join(messages[-max_messages:])


def extract_text_from_hook_payload(
    raw_stdin: str, *, read_transcript: bool = True
) -> tuple[str, dict[str, Any]]:
    """Parse Claude Code / Cursor Stop-hook JSON stdin or fall back to plain text.

    Returns ``(extracted_text, meta)``. If ``stop_hook_active`` is True in a JSON hook
    payload, returns empty text with ``meta["skipped_stop_loop"] = True`` to prevent
    recursive hook loops.

    ``read_transcript=False`` skips reading ``transcript_path`` for callers that only
    need the cwd/repo hints, so SessionStart does not parse up to 64 KiB of JSONL
    only to discard the text.
    """
    # Windows PowerShell pipes can prefix stdin with a UTF-8 BOM.
    raw = str(raw_stdin or "").lstrip("﻿").strip()
    if not raw:
        return "", {"format": "empty"}
    if raw.startswith("{"):
        try:
            payload = json.loads(raw)
        except ValueError:
            return raw, {"format": "text"}
        if isinstance(payload, dict):
            cwd_val = payload.get("cwd") or ""
            if not cwd_val and isinstance(payload.get("workspace_roots"), list):
                for root in payload["workspace_roots"]:
                    if isinstance(root, str) and root.strip():
                        cwd_val = root.strip()
                        break
            meta: dict[str, Any] = {
                "format": "json",
                "cwd": cwd_val,
                "hook_event_name": payload.get("hook_event_name") or "",
            }
            if payload.get("stop_hook_active") is True:
                meta["skipped_stop_loop"] = True
                return "", meta
            chunks: list[str] = []
            for key in ("last_assistant_message", "summary", "text", "content", "message"):
                val = payload.get(key)
                if isinstance(val, str) and val.strip():
                    chunks.append(val.strip())
            tpath = payload.get("transcript_path")
            if (
                read_transcript
                and not chunks
                and isinstance(tpath, str)
                and tpath.strip()
            ):
                tail = _read_jsonl_assistant_tail(Path(tpath).expanduser())
                if tail:
                    chunks.append(tail)
            return "\n".join(chunks), meta
    return raw, {"format": "text"}


def format_briefing_hook_output(
    context_text: str, *, client: str = "claude"
) -> dict[str, Any]:
    """Format a turn-0 briefing payload for the target coding-agent hook contract."""
    if not context_text:
        return {}
    if client == "cursor":
        return {"additional_context": context_text}
    return {
        "suppressOutput": False,
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context_text,
        },
    }


def build_session_briefing(
    service: Any,
    *,
    workspace: str,
    repo: Optional[str] = None,
    query: str = "",
    max_chars: int = 1200,
    k: int = 8,
    client: str = "claude",
) -> dict[str, Any]:
    """Build a bounded, read-only turn-0 context briefing from prompt-eligible memories.

    Never invokes ``MemoryService.recall()`` with an empty query; routes empty queries
    through ``recall_proactive()`` and catches missing-scope ``ValidationError`` cleanly.
    """
    from engraphis.service import ValidationError

    bounded_chars = int(max_chars)
    if bounded_chars <= 0:
        return {
            "workspace": workspace,
            "repo": repo,
            "count": 0,
            "cited_ids": [],
            "context": "",
            "hook_output": format_briefing_hook_output("", client=client),
        }
    cleaned_query = str(query or "").strip()
    memories: list[dict[str, Any]] = []

    try:
        if cleaned_query:
            try:
                res = service.recall(
                    cleaned_query,
                    workspace=workspace,
                    repo=repo,
                    k=k,
                    reinforce=False,
                    record_receipt=False,
                    include_untrusted=False,
                )
                memories = list(res.get("memories") or [])
            except ValidationError:
                memories = []
            if not memories and repo:
                res = service.recall(
                    cleaned_query,
                    workspace=workspace,
                    repo=None,
                    k=k,
                    reinforce=False,
                    record_receipt=False,
                    include_untrusted=False,
                    _shared_ancestors_only=True,
                )
                memories = list(res.get("memories") or [])
        else:
            try:
                res = service.recall_proactive(workspace=workspace, repo=repo, k=k)
                memories = list(res.get("memories") or [])
            except ValidationError:
                if repo:
                    res = service.recall_proactive(
                        workspace=workspace, repo=None, k=k, _shared_ancestors_only=True
                    )
                    memories = list(res.get("memories") or [])
                else:
                    memories = []
    except ValidationError:
        memories = []

    eligible: list[dict[str, Any]] = []
    for item in memories:
        if not isinstance(item, dict):
            continue
        prov = item.get("provenance")
        meta = item.get("metadata")
        if not prompt_eligible(prov, meta):
            continue
        if item.get("prompt_eligible") is False:
            continue
        eligible.append(item)

    scope_label = f"{workspace}/{repo}" if repo else workspace
    full_header = f"Engraphis durable memory ({scope_label}):\n"
    header = full_header if len(full_header) + 12 <= bounded_chars else ""
    lines: list[str] = []
    used = len(header)
    cited_ids: list[str] = []

    for item in eligible:
        mem_id = str(item.get("id") or "").strip()
        body = normalize_candidate_text(str(item.get("content") or ""))
        if not body:
            continue
        tag = f"[{mem_id}] " if mem_id else ""
        entry = f"- {tag}{body}"
        remaining = bounded_chars - used - (1 if lines else 0)
        if remaining < 8:
            break
        if len(entry) > remaining:
            entry = (entry[: max(1, remaining - 3)].rstrip() + "...") if remaining > 3 else entry[:remaining]
        lines.append(entry)
        used += len(entry) + (1 if len(lines) > 1 else 0)
        if mem_id:
            cited_ids.append(mem_id)

    context_text = (header + "\n".join(lines)) if lines else ""
    if len(context_text) > bounded_chars:
        context_text = (
            (context_text[: max(1, bounded_chars - 3)].rstrip() + "...")
            if bounded_chars > 3
            else context_text[:bounded_chars]
        )

    return {
        "workspace": workspace,
        "repo": repo,
        "count": len(lines),
        "cited_ids": cited_ids,
        "context": context_text,
        "hook_output": format_briefing_hook_output(context_text, client=client),
    }


def _scope_content_hashes(
    conn: Any, ws_id: str, repo_id: Optional[str], wanted: set[str]
) -> set[str]:
    """Find candidate hashes in the entire eligible history, including retired rows.

    The store's shared connection materializes each result. Page through it and
    retain only matching hashes so scratch space is independent of workspace size.
    """
    scope = "workspace_id = ? AND scope = 'workspace'"
    params = (ws_id,)
    if repo_id:
        scope = "workspace_id = ? AND (scope = 'workspace' OR (scope = 'repo' AND repo_id = ?))"
        params = (ws_id, repo_id)
    # The first page can use the scope index for small workspaces. For later
    # pages seek backward from the previous rowid, avoiding repeated scope sorts.
    columns = "SELECT rowid, content FROM memories"
    order = " ORDER BY rowid DESC LIMIT ?"
    sql = f"{columns} WHERE {scope}{order}"
    page_params = (*params, _CAPTURE_SCAN_PAGE)
    matches: set[str] = set()
    while matches != wanted:
        cur = conn.execute(sql, page_params)
        try:
            page = cur.fetchall()
        finally:
            cur.close()
        for _, content in page:
            if content:
                digest = candidate_content_hash(content)
                if digest in wanted:
                    matches.add(digest)
                    if matches == wanted:
                        return matches
        if len(page) < _CAPTURE_SCAN_PAGE:
            break
        sql = f"{columns} NOT INDEXED WHERE rowid < ? AND {scope}{order}"
        page_params = (page[-1][0], *params, _CAPTURE_SCAN_PAGE)
    return matches


def _existing_workspace_content_hashes(
    service: Any, workspace: str, repo: Optional[str], wanted: set[str]
) -> set[str]:
    """Collect normalized content hashes from rows this capture could collide with.

    Deduplication must respect the scope a memory is stored in. A fact captured in
    ``repo="billing"`` is not recallable from ``repo="checkout"``, so suppressing the
    same invariant there would silently lose it. Restrict the scan to rows the new
    capture can actually shadow: the same repo, or workspace-wide rows that are
    visible from every repo. Workspace-wide captures (``repo`` is ``None``) compare
    against workspace-wide rows only.
    """
    ws_id = service._lookup_workspace(workspace)
    if not ws_id:
        return set()
    conn = getattr(getattr(service, "store", None), "conn", None)
    if conn is None:
        return set()
    repo_id = service._lookup_repo(ws_id, repo) if repo else None
    with service.store.read_snapshot():
        return _scope_content_hashes(conn, ws_id, repo_id, wanted)


def capture_may_store_new(
    db_path: str,
    digests: Sequence[str],
    *,
    workspace: Optional[str],
    repo: Optional[str],
    timeout: float = _PREFILTER_BUSY_TIMEOUT_SECONDS,
) -> bool:
    """Cheaply decide whether a capture could store anything, on a plain SQLite connection.

    Returns ``False`` only when every digest is already stored in *every* workspace the
    capture could resolve to (the explicit one, or ``default`` plus each workspace that
    has a repo of that name, which covers saved project routing). Anything uncertain
    (encrypted or URI databases, a lock, a missing schema) returns ``True`` so the
    caller falls back to the precise service-side dedupe. Never creates or writes the
    database, and never loads an embedding model.
    """
    if not digests:
        return False
    if db_path in {"", ":memory:"} or db_path.startswith("file:"):
        return True
    path = Path(db_path).expanduser()
    try:
        if not path.is_file():
            return True
        uri = path.absolute().as_uri() + "?mode=rw"
        conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    except (sqlite3.Error, OSError, ValueError):
        return True
    wanted = set(digests)
    try:
        conn.execute("PRAGMA query_only = 1")
        conn.execute("BEGIN")
        if workspace and workspace.strip():
            names = [workspace.strip()]
        else:
            names = ["default"]
            if repo:
                for row in conn.execute(
                    "SELECT DISTINCT w.name FROM workspaces w "
                    "JOIN repos r ON r.workspace_id = w.id WHERE r.name = ?",
                    (repo,),
                ):
                    if row[0] not in names:
                        names.append(row[0])
        for name in names:
            row = conn.execute("SELECT id FROM workspaces WHERE name = ?", (name,)).fetchone()
            if row is None:
                return True
            ws_id = row[0]
            repo_id = None
            if repo:
                repo_row = conn.execute(
                    "SELECT id FROM repos WHERE workspace_id = ? AND (name = ? OR id = ?) "
                    "ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END LIMIT 1",
                    (ws_id, repo, repo, repo),
                ).fetchone()
                repo_id = repo_row[0] if repo_row else None
            if _scope_content_hashes(conn, ws_id, repo_id, wanted) != wanted:
                return True
        return False
    except sqlite3.Error:
        return True
    finally:
        conn.close()


def capture_result(
    *,
    workspace: Optional[str],
    repo: Optional[str],
    extracted: int = 0,
    stored_ids: Optional[Sequence[str]] = None,
    quarantined_count: int = 0,
    would_store_count: int = 0,
    skipped_duplicates: int = 0,
    rejected_candidate_count: int = 0,
    skipped_errors: int = 0,
    review_states: Optional[Sequence[str]] = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Build the stable, content-free capture report shape."""
    ids = list(stored_ids or [])
    states = list(review_states or [])
    if len(set(states)) == 1:
        review_state = states[0]
    else:
        review_state = "mixed" if states else "pending"
    return {
        "workspace": workspace,
        "repo": repo,
        "extracted": extracted,
        "stored_count": len(ids),
        "stored_ids": ids,
        "quarantined_count": quarantined_count,
        "would_store_count": would_store_count,
        "skipped_duplicates": skipped_duplicates,
        "rejected_candidate_count": rejected_candidate_count,
        "skipped_errors": skipped_errors,
        "review_states": states,
        "review_state": review_state,
        "dry_run": dry_run,
    }


def stage_passive_capture(
    service: Any,
    text: str,
    *,
    workspace: str,
    repo: Optional[str] = None,
    secret_mode: str = "reject",
    max_candidates: int = 5,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Extract, secret-check, deduplicate, and stage passive memory candidates."""
    from engraphis.service import ValidationError

    candidates, extracted, blocked_count = prepare_capture_candidates(
        text, secret_mode=secret_mode, max_candidates=max_candidates
    )
    if not candidates:
        return capture_result(
            workspace=workspace, repo=repo, extracted=extracted,
            rejected_candidate_count=blocked_count, dry_run=dry_run,
        )
    existing_hashes = _existing_workspace_content_hashes(
        service, workspace, repo, {digest for _, digest in candidates}
    )

    stored_ids: list[str] = []
    review_states: list[str] = []
    would_store = 0
    quarantined_count = 0
    skipped_duplicates = 0
    skipped_errors = 0

    for clean_text, digest in candidates:
        # The scan pool is deliberately wider than the write budget so duplicates and
        # secrets cannot starve new candidates; stop once the budget is spent.
        if len(stored_ids) + quarantined_count + would_store >= max_candidates:
            break
        if digest in existing_hashes:
            skipped_duplicates += 1
            continue

        if dry_run:
            existing_hashes.add(digest)
            would_store += 1
            continue

        try:
            res = service.remember(
                clean_text,
                workspace=workspace,
                repo=repo,
                source="passive-hook",
                metadata={"capture_mode": "passive_hook", "content_hash": digest},
            )
        except SecretDetectedError:
            blocked_count += 1
            continue
        except ValidationError:
            skipped_errors += 1
            continue

        existing_hashes.add(digest)
        op = str(res.get("op") or "").strip().lower()
        if op == "noop":
            skipped_duplicates += 1
            continue
        if op == "quarantined" or str(res.get("review_state") or "") == "quarantined":
            quarantined_count += 1
            review_states.append("quarantined")
            continue
        mem_id = str(res.get("id") or "")
        if mem_id:
            stored_ids.append(mem_id)
            review_states.append(str(res.get("review_state") or "pending"))

    return capture_result(
        workspace=workspace,
        repo=repo,
        extracted=extracted,
        stored_ids=stored_ids,
        quarantined_count=quarantined_count,
        would_store_count=would_store,
        skipped_duplicates=skipped_duplicates,
        rejected_candidate_count=blocked_count,
        skipped_errors=skipped_errors,
        review_states=review_states,
        dry_run=dry_run,
    )


# ── Hook command construction ──────────────────────────────────────────────────


def _reject_unsafe_text(value: str) -> str:
    raw = str(value)
    if _CONTROL_CHARS_RE.search(raw):
        raise ValueError("hook command path contains unsafe control characters")
    if any(ch in raw for ch in _SMART_QUOTES):
        raise ValueError("hook command path contains unsafe typographic quote characters")
    return raw


def _exec_arg(value: str) -> str:
    """Validate one argv element for a shell-free (exec form) hook."""
    raw = _reject_unsafe_text(value)
    if "${" in raw:
        # Claude Code substitutes ${CLAUDE_PROJECT_DIR}-style placeholders in exec form.
        raise ValueError("hook command path contains an unsafe placeholder sequence")
    return raw


def _powershell_arg(value: str) -> str:
    """Quote one argument for PowerShell (single quotes are fully literal)."""
    raw = _reject_unsafe_text(value)
    if _PS_BARE_ARG_RE.fullmatch(raw):
        return raw
    return "'" + raw.replace("'", "''") + "'"


def _posix_arg(value: str) -> str:
    return shlex.quote(_reject_unsafe_text(value))


def _windows_short_path(path: str) -> Optional[str]:
    """Return the 8.3 short form of an existing Windows path, if the volume has one."""
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = getattr(ctypes, "windll").kernel32
        get_short = kernel32.GetShortPathNameW
    except (ImportError, AttributeError, OSError):
        return None
    get_short.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    get_short.restype = wintypes.DWORD
    size = get_short(path, None, 0)
    if not size:
        return None
    buffer = ctypes.create_unicode_buffer(size)
    if not get_short(path, buffer, size):
        return None
    return buffer.value or None


def _is_portable_bare(value: str) -> bool:
    # A leading "~" is tilde-expanded by bash; every other allowed character is literal
    # in cmd.exe, PowerShell, bash and sh alike.
    if not value or value[0] == "~":
        return False
    return all(ch.isalnum() or ch in _PORTABLE_EXTRA_CHARS for ch in value)


def _portable_arg(value: str, *, windows: bool) -> str:
    """Render one argument that runs unchanged in cmd.exe, PowerShell, Git Bash and sh.

    Used when the host's shell is not documented (Command Code). No quoting style is
    valid in all of those shells, so the argument must need none: forward slashes on
    Windows, and the 8.3 short path when a directory name contains spaces.
    """
    raw = _reject_unsafe_text(value)
    if not windows:
        return raw if _is_portable_bare(raw) else shlex.quote(raw)
    candidate = raw.replace("\\", "/")
    if _is_portable_bare(candidate):
        return candidate
    short = _windows_short_path(raw)
    if short:
        candidate = short.replace("\\", "/")
        if _is_portable_bare(candidate):
            return candidate
    raise ValueError(
        "hook command path contains characters that no single quoting works for in "
        "cmd.exe, PowerShell and Git Bash (for example spaces without an 8.3 short "
        f"name): {raw!r}; install Engraphis into an environment whose path has none"
    )


def _resolve_hooks_entrypoint(python_exe: str) -> tuple[str, list[str]]:
    """Resolve a CWD-safe hook command that never prepends '' (CWD) to sys.path.

    Prefer an installed ``engraphis-hooks`` console wrapper sibling of ``python_exe``.
    Otherwise invoke ``engraphis/hooks_cli.py`` by its resolved absolute file path
    (unlike ``python -m``, running a script file by path never adds CWD to ``sys.path``).
    """
    exe_path = Path(python_exe)
    wrapper_name = "engraphis-hooks.exe" if os.name == "nt" else "engraphis-hooks"
    wrapper = exe_path.parent / wrapper_name
    try:
        if wrapper.is_file() and not wrapper.is_symlink():
            return str(wrapper), []
    except OSError:
        pass
    hooks_cli_file = Path(__file__).resolve().with_name("hooks_cli.py")
    return python_exe, [str(hooks_cli_file)]


def _hook_argv(python_exe: str, subcommand: str, client: str) -> list[str]:
    executable, prefix_args = _resolve_hooks_entrypoint(python_exe)
    argv = [executable, *prefix_args, subcommand, "--hook-mode"]
    if subcommand == "briefing":
        argv.extend(["--client", client])
    return argv


def build_hook_entry(
    client: str,
    subcommand: str,
    *,
    python_exe: Optional[str] = None,
    windows: Optional[bool] = None,
) -> dict[str, Any]:
    """Return the hook entry object for ``client`` in a form its shell actually runs.

    * Claude Code: exec form (``command`` + ``args``) so no shell parses the paths; the
      Stop capture runs ``async`` so it never delays the turn.
    * Cursor: PowerShell call-operator form on Windows (Cursor's documented Windows
      shell), POSIX quoting elsewhere.
    * Command Code: its shell is undocumented, so the command needs no quoting at all
      and runs identically in cmd.exe, PowerShell, Git Bash and sh.
    """
    if client not in SUPPORTED_CLIENTS:
        raise ValueError(f"unsupported client: {client!r}; expected one of {SUPPORTED_CLIENTS}")
    if subcommand not in _HOOK_SUBCOMMANDS:
        raise ValueError(f"unsupported hook subcommand: {subcommand!r}")
    on_windows = (os.name == "nt") if windows is None else windows
    argv = _hook_argv(python_exe or sys.executable, subcommand, client)
    if client == "claude":
        safe = [_exec_arg(arg) for arg in argv]
        entry: dict[str, Any] = {
            "type": "command",
            "command": safe[0],
            "args": safe[1:],
            "timeout": HOOK_TIMEOUT_SECONDS,
        }
        if subcommand == "capture":
            entry["async"] = True
        return entry
    if client == "cursor":
        if on_windows:
            command = "& " + " ".join(_powershell_arg(arg) for arg in argv)
        else:
            command = " ".join(_posix_arg(arg) for arg in argv)
        return {"command": command, "timeout": HOOK_TIMEOUT_SECONDS}
    command = " ".join(_portable_arg(arg, windows=on_windows) for arg in argv)
    return {"type": "command", "command": command, "timeout": HOOK_TIMEOUT_SECONDS}


# ── Engraphis entry identification ─────────────────────────────────────────────

_TOKEN_RE = re.compile(r'"([^"]*)"|\'((?:[^\']|\'\')*)\'|(\S+)')


def _command_tokens(entry: Mapping[str, Any]) -> list[str]:
    command = entry.get("command")
    if not isinstance(command, str):
        return []
    args = entry.get("args")
    if isinstance(args, list):
        return [command, *(str(arg) for arg in args if isinstance(arg, (str, int, float)))]
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(command):
        if match.group(1) is not None:
            tokens.append(match.group(1))
        elif match.group(2) is not None:
            tokens.append(match.group(2).replace("''", "'"))
        else:
            tokens.append(match.group(3))
    if tokens and tokens[0] == "&":
        tokens = tokens[1:]
    return tokens


def _path_parts(token: str) -> list[str]:
    return [part for part in re.split(r"[\\/]+", token.casefold()) if part]


def _engraphis_hook_subcommand(entry: Mapping[str, Any]) -> Optional[str]:
    """Return ``briefing``/``capture`` when *entry* runs an Engraphis hook, else None.

    The match is on the command signature: an Engraphis hooks entrypoint (the
    ``engraphis-hooks`` wrapper, ``engraphis/hooks_cli.py``, ``-m engraphis.hooks_cli``
    or ``engraphis hooks``) followed by a hook subcommand and ``--hook-mode``. A user's
    own script that merely mentions "engraphis" or another ``hooks_cli.py`` never
    matches.
    """
    tokens = _command_tokens(entry)
    for index, token in enumerate(tokens):
        parts = _path_parts(token)
        base = parts[-1] if parts else ""
        parent = parts[-2] if len(parts) >= 2 else ""
        if base in {"engraphis-hooks", "engraphis-hooks.exe"}:
            rest = tokens[index + 1:]
        elif base == "hooks_cli.py" and parent == "engraphis":
            rest = tokens[index + 1:]
        elif token == "-m" and tokens[index + 1:index + 2] == ["engraphis.hooks_cli"]:
            rest = tokens[index + 2:]
        elif base in {"engraphis", "engraphis.exe"} and tokens[index + 1:index + 2] == ["hooks"]:
            rest = tokens[index + 2:]
        else:
            continue
        if rest and rest[0] in _HOOK_SUBCOMMANDS and "--hook-mode" in rest[1:]:
            return rest[0]
        return None
    return None


def _is_engraphis_entry(entry: Any, subcommands: Sequence[str] = _HOOK_SUBCOMMANDS) -> bool:
    if not isinstance(entry, dict):
        return False
    name = entry.get("name")
    if name == BRIEFING_HOOK_NAME:
        subcommand: Optional[str] = "briefing"
    elif name == CAPTURE_HOOK_NAME:
        subcommand = "capture"
    else:
        subcommand = _engraphis_hook_subcommand(entry)
    return subcommand is not None and subcommand in subcommands


def _is_legacy_cc_briefing(entry: Any) -> bool:
    """Match the MCP-backed SessionStart hook written by ``scripts/install_cc_hook.py``."""
    if not isinstance(entry, dict):
        return False
    if entry.get("name") == LEGACY_CC_SESSION_KEY:
        return True
    for token in _command_tokens(entry):
        parts = _path_parts(token)
        if len(parts) >= 2 and parts[-1] == "session_start_hook.py" and parts[-2] == "commandcode":
            return True
    return False


def _nested_entries(hooks: Mapping[str, Any], event: str) -> list[Any]:
    wrappers = hooks.get(event)
    if not isinstance(wrappers, list):
        return []
    found: list[Any] = []
    for wrapper in wrappers:
        if isinstance(wrapper, dict) and isinstance(wrapper.get("hooks"), list):
            found.extend(wrapper["hooks"])
    return found


def _rewrite_nested_event(
    hooks: dict[str, Any],
    event: str,
    is_ours: Callable[[Any], bool],
    replacement: Optional[dict[str, Any]],
) -> int:
    """Drop entries matching *is_ours* from a ``[{matcher?, hooks: [...]}]`` event.

    With a *replacement*, it takes the place of the first removed entry (keeping the
    user's wrapper and matcher), or is appended in a new wrapper. Wrappers emptied only
    by this removal are dropped; everything else is preserved verbatim. Returns the
    number of entries removed.
    """
    wrappers = hooks.get(event)
    if wrappers is None:
        wrappers = []
    elif not isinstance(wrappers, list):
        raise ValueError(f"hooks.{event} must be a list")
    removed = 0
    placed = replacement is None
    kept: list[Any] = []
    for wrapper in wrappers:
        if not isinstance(wrapper, dict) or not isinstance(wrapper.get("hooks"), list):
            kept.append(wrapper)
            continue
        entries: list[Any] = []
        touched = False
        for entry in wrapper["hooks"]:
            if is_ours(entry):
                touched = True
                removed += 1
                if not placed:
                    entries.append(replacement)
                    placed = True
                continue
            entries.append(entry)
        if not touched:
            kept.append(wrapper)
        elif entries:
            updated = dict(wrapper)
            updated["hooks"] = entries
            kept.append(updated)
    if replacement is None and not removed:
        return 0
    if not placed:
        kept.append({"hooks": [replacement]})
    if kept:
        hooks[event] = kept
    elif event in hooks:
        del hooks[event]
    return removed


def _rewrite_flat_event(
    hooks: dict[str, Any],
    event: str,
    is_ours: Callable[[Any], bool],
    replacement: Optional[dict[str, Any]],
) -> int:
    """Cursor-style ``event: [entry, ...]`` variant of :func:`_rewrite_nested_event`."""
    entries = hooks.get(event)
    if entries is None:
        entries = []
    elif not isinstance(entries, list):
        raise ValueError(f"hooks.{event} must be a list")
    removed = 0
    placed = replacement is None
    kept: list[Any] = []
    for entry in entries:
        if is_ours(entry):
            removed += 1
            if not placed:
                kept.append(replacement)
                placed = True
            continue
        kept.append(entry)
    if replacement is None and not removed:
        return 0
    if not placed:
        kept.append(replacement)
    if kept:
        hooks[event] = kept
    elif event in hooks:
        del hooks[event]
    return removed


# ── Settings files ─────────────────────────────────────────────────────────────


def default_client_settings_path(
    client: str,
    *,
    home: Optional[Path] = None,
    cwd: Optional[Path] = None,
    project: bool = False,
    environ: Optional[Mapping[str, str]] = None,
) -> Path:
    """Resolve the hook settings file a client actually reads.

    Claude Code honors ``CLAUDE_CONFIG_DIR``; Command Code honors
    ``COMMANDCODE_SETTINGS_PATH``; Cursor defaults to the user-level
    ``~/.cursor/hooks.json`` and uses ``<cwd>/.cursor/hooks.json`` with ``project``.
    """
    env = os.environ if environ is None else environ
    base_home = home or Path.home()
    if client == "claude":
        config_dir = str(env.get("CLAUDE_CONFIG_DIR") or "").strip()
        root = Path(config_dir).expanduser() if config_dir else base_home / ".claude"
        return root / "settings.json"
    if client == "commandcode":
        override = str(env.get("COMMANDCODE_SETTINGS_PATH") or "").strip()
        return Path(override).expanduser() if override else base_home / ".commandcode" / "settings.json"
    if client == "cursor":
        if project:
            return (cwd or Path.cwd()) / ".cursor" / "hooks.json"
        return base_home / ".cursor" / "hooks.json"
    raise ValueError(f"unsupported client: {client!r}; expected one of {SUPPORTED_CLIENTS}")


def ephemeral_python_reason(
    python_exe: str, *, environ: Optional[Mapping[str, str]] = None
) -> Optional[str]:
    """Explain why *python_exe* lives in a disposable uv/uvx cache, or return None.

    A hook pinned to a ``uvx`` interpreter breaks as soon as uv prunes its cache.
    """
    env = os.environ if environ is None else environ
    path = Path(python_exe).absolute()
    cache_dir = str(env.get("UV_CACHE_DIR") or "").strip()
    if cache_dir:
        try:
            path.relative_to(Path(cache_dir).expanduser().absolute())
            return f"{python_exe} is inside UV_CACHE_DIR"
        except ValueError:
            pass
    parts = [part.casefold() for part in path.parts]
    for index, part in enumerate(parts):
        if part == "uv" and index + 1 < len(parts) and parts[index + 1] == "cache":
            return f"{python_exe} is inside the uv cache"
        if _UV_CACHE_BUCKET_RE.fullmatch(part) and "uv" in parts[:index]:
            return f"{python_exe} is inside an ephemeral uv environment"
    return None


def _utc_stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _assert_not_symlink(path: Path, action: str) -> None:
    if _has_link_indirection(path):
        raise ValueError(f"refusing to {action} symlinked hook config: {path}")


def _backup_first_write(settings_path: Path) -> Optional[Path]:
    """Copy the current settings file to a new timestamped backup before a change."""
    _assert_not_symlink(settings_path, "modify")
    if not settings_path.exists():
        return None
    stem = f"{settings_path.name}.bak-engraphis-{_utc_stamp()}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for attempt in range(100):
        backup = settings_path.with_name(stem if attempt == 0 else f"{stem}-{attempt}")
        try:
            fd = os.open(str(backup), flags, 0o600)
        except FileExistsError:
            continue
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(settings_path.read_bytes())
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            try:
                backup.unlink()
            except OSError:
                pass
            raise
        return backup
    raise FileExistsError(f"could not allocate a backup name next to {settings_path}")


def _fsync_directory(directory: Path) -> None:
    """Best-effort persist of a rename; Windows has no directory descriptors."""
    if os.name == "nt":
        return
    try:
        descriptor = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    """Replace *path* atomically, keeping its permission bits and syncing the directory."""
    _assert_not_symlink(path, "overwrite")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, sort_keys=False) + "\n"
    try:
        mode: Optional[int] = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        mode = None
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(str(tmp_path), mode)
        os.replace(str(tmp_path), str(path))
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    _fsync_directory(path.parent)


def _read_json_object(path: Path) -> dict[str, Any]:
    _assert_not_symlink(path, "read")
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8-sig").strip() or "{}"
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return parsed


def _hooks_object(data: dict[str, Any], settings_path: Path) -> dict[str, Any]:
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError(f"{settings_path}: 'hooks' must be an object")
    return hooks


def _commit_settings(
    settings_path: Path, before: str, data: Mapping[str, Any], dry_run: bool
) -> tuple[bool, Optional[Path]]:
    changed = json.dumps(data, sort_keys=True) != before
    if not changed or dry_run:
        return changed, None
    backup = _backup_first_write(settings_path)
    _atomic_write_json(settings_path, data)
    return changed, backup


def install_client_hooks(
    client: str,
    settings_path: Path,
    *,
    python_exe: Optional[str] = None,
    include_stop: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Idempotently install Engraphis briefing + capture hooks for ``client``.

    Existing Engraphis entries (matched by command signature) are upgraded in place;
    every other entry is left untouched. ``include_stop=False`` installs the briefing
    only and removes a previously installed Engraphis capture hook. The file is only
    rewritten (after a timestamped backup) when its content actually changes.
    """
    if client not in SUPPORTED_CLIENTS:
        raise ValueError(f"unsupported client: {client!r}; expected one of {SUPPORTED_CLIENTS}")
    exe = python_exe or sys.executable
    data = _read_json_object(settings_path)
    before = json.dumps(data, sort_keys=True)
    installed_events: list[str] = []
    removed_events: list[str] = []
    skipped_events: list[str] = []

    if client == "cursor":
        data.setdefault("version", 1)
        rewrite = _rewrite_flat_event
    else:
        rewrite = _rewrite_nested_event
    hooks = _hooks_object(data, settings_path)

    def remove_cursor_legacy_capture() -> int:
        count = 0
        if client == "cursor":
            for legacy_event in _CURSOR_LEGACY_CAPTURE_EVENTS:
                if isinstance(hooks.get(legacy_event), list):
                    count += _rewrite_flat_event(hooks, legacy_event, _is_engraphis_entry, None)
        return count

    for event, subcommand in _CLIENT_EVENTS[client]:
        def is_ours(entry: Any, _sub: str = subcommand) -> bool:
            return _is_engraphis_entry(entry, (_sub,))

        if subcommand == "capture" and not include_stop:
            removed = remove_cursor_legacy_capture()
            if isinstance(hooks.get(event), list):
                removed += rewrite(hooks, event, is_ours, None)
            if removed:
                removed_events.append(event)
            continue
        if (
            client == "commandcode"
            and subcommand == "briefing"
            and any(_is_legacy_cc_briefing(e) for e in _nested_entries(hooks, event))
        ):
            # install_cc_hook.py already briefs this session; never brief twice.
            if rewrite(hooks, event, is_ours, None):
                removed_events.append(event)
            skipped_events.append(event)
            continue
        entry = build_hook_entry(client, subcommand, python_exe=exe)
        rewrite(hooks, event, is_ours, entry)
        if subcommand == "capture":
            remove_cursor_legacy_capture()
        installed_events.append(event)

    changed, backup = _commit_settings(settings_path, before, data, dry_run)
    return {
        "action": "install",
        "client": client,
        "settings_path": str(settings_path),
        "installed_events": installed_events,
        "removed_events": removed_events,
        "skipped_events": skipped_events,
        "changed": changed,
        "backup": str(backup) if backup else None,
        "dry_run": dry_run,
    }


def uninstall_client_hooks(
    client: str,
    settings_path: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Remove only Engraphis hook entries (by command signature) from every event."""
    if client not in SUPPORTED_CLIENTS:
        raise ValueError(f"unsupported client: {client!r}; expected one of {SUPPORTED_CLIENTS}")
    if not settings_path.exists():
        return {
            "action": "uninstall",
            "client": client,
            "settings_path": str(settings_path),
            "removed": 0,
            "backup": None,
            "dry_run": dry_run,
        }

    data = _read_json_object(settings_path)
    before = json.dumps(data, sort_keys=True)
    hooks = data.get("hooks")
    removed = 0
    if isinstance(hooks, dict):
        rewrite = _rewrite_flat_event if client == "cursor" else _rewrite_nested_event
        for event in list(hooks):
            if not isinstance(hooks.get(event), list):
                continue
            removed += rewrite(hooks, event, _is_engraphis_entry, None)

    _, backup = _commit_settings(settings_path, before, data, dry_run)
    return {
        "action": "uninstall",
        "client": client,
        "settings_path": str(settings_path),
        "removed": removed,
        "backup": str(backup) if backup else None,
        "dry_run": dry_run,
    }
