"""v1-dashboard API adapter over the v2 MemoryService (engraphis/service.py).

Serves the restored v1 dashboard on the *v2* engine — same look, real (v2) data.
Every route is under /api and returns plain JSON the dashboard's JS consumes. The open
runtime is single-user and local; hosted Team and managed feature authority live in
Engraphis Cloud.
"""
from __future__ import annotations

import datetime as _datetime
import http.client
import hashlib
import json
import hmac
import logging
import math
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
import weakref
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, SecretStr, StrictBool, StrictInt, ValidationError as PydanticValidationError
from starlette.concurrency import run_in_threadpool

from engraphis import entitlements as _entitlements
from engraphis import licensing
from engraphis.commercial import trial_days_by_plan
from engraphis.config import DEFAULT_RELAY_URL, canonicalize_relay_url, settings
from engraphis.core.documents import remote_or_device_path
from engraphis.core.mutations import MemoryConflict
from engraphis.core.poisoning import prompt_eligible
from engraphis.core.scoring import normalize
from engraphis.service import (
    DEFAULT_CODE_QUERY_CAPACITY,
    GraphIndexRebuilding,
    GraphSceneCapacityExceeded,
    MemoryService,
    MAX_CODE_QUERY_CAPACITY,
    ValidationError,
    WorkspaceBindingError,
)
from engraphis.core.store import _escape_like
from engraphis.core.textutil import jaccard, tokenize
from engraphis.netutil import is_local_request

router = APIRouter(prefix="/api", tags=["dashboard"])
logger = logging.getLogger("engraphis.api")

_service: Optional[MemoryService] = None
_SERVICE_LOCK = threading.RLock()
_AUTOMATION_BOOTSTRAP_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_AUTOMATION_BOOTSTRAP_LOCKS_GUARD = threading.Lock()
_KEYWORD_SCORE_SEMANTICS = {
    "relative_score": (
        "Query-relative lexical Jaccard score, min-max normalized among the returned "
        "keyword-fallback memories. It is not a confidence value or threshold."
    ),
    "absolute_support": (
        "Absolute lexical Jaccard support in [0, 1]. Semantic support is unavailable "
        "while the dashboard is using keyword fallback."
    ),
}


def _automation_bootstrap_lock(organization_id: str, workspace_id: str) -> threading.Lock:
    """Return the process-local serialization lock for one hosted workspace bootstrap.

    The first Automation view sends a bounded but sensitive snapshot to the private service.
    Dashboard tabs often issue concurrent GETs, so durable phase tracking alone cannot prevent
    two requests from both observing an empty phase before either has recorded its upload.
    The local dashboard runs one process; this keyed lock covers that race without broadening a
    workspace lock or changing the private service protocol.
    """

    key = (str(organization_id), str(workspace_id))
    with _AUTOMATION_BOOTSTRAP_LOCKS_GUARD:
        return _AUTOMATION_BOOTSTRAP_LOCKS.setdefault(key, threading.Lock())


def _invalid_request() -> HTTPException:
    """Return the stable public boundary for service-layer validation failures.

    ``ValidationError`` can be raised after processing client-controlled names, ids, and
    paths.  Its message is useful for local diagnostics, but is not a safe API contract:
    it could echo an untrusted value or a future implementation detail.  Keep the HTTP
    response deliberately fixed and never log the error text at API call sites.
    """
    return HTTPException(status_code=400, detail={"error": "invalid request"})


class _HttpCodeIndexConfigurationError(RuntimeError):
    """Raised when the operator's HTTP indexing boundary is unsafe."""


def _http_index_configuration_error() -> HTTPException:
    """Keep operator configuration failures distinct from invalid client paths."""
    return HTTPException(status_code=500, detail={"error": "internal server error"})


def _sanitized_http_exception(status_code: object) -> HTTPException:
    """Keep a downstream HTTP status without propagating its detail or traceback.

    A service dependency can deliberately signal an HTTP status, but its exception
    object and detail are not part of this route's public contract.  Preserve a valid
    error-class status while returning a route-owned, static body.
    """
    if isinstance(status_code, int) and 400 <= status_code <= 599:
        if status_code < 500:
            return HTTPException(status_code=status_code, detail={"error": "request rejected"})
        return HTTPException(status_code=status_code, detail={"error": "internal server error"})
    return HTTPException(status_code=500, detail={"error": "internal server error"})


def service() -> MemoryService:
    """Resolve the request binding or lazily open the standalone local store."""
    from engraphis.service_context import bound_service

    bound = bound_service()
    if bound is not None:
        return bound
    global _service
    with _SERVICE_LOCK:
        if _service is None:
            _service = MemoryService.create(
                settings.db_path, embed_model=settings.embed_model,
                embed_revision=getattr(settings, "embed_revision", "") or None,
                require_immutable_models=bool(
                    getattr(settings, "require_immutable_models", False)
                ),
                embed_dim=settings.embed_dim if settings.embed_dim is not None else 384,
                vector_backend=settings.vector_backend,
                rerank_model=getattr(settings, "rerank_model", "") or None,
                rerank_revision=getattr(settings, "rerank_revision", "") or None,
            )
        return _service


def set_service(svc: Optional[MemoryService]) -> None:
    """Atomically replace the process-wide service after closing the prior instance."""
    global _service
    with _SERVICE_LOCK:
        prev = _service
        if prev is svc:
            return
        if prev is not None:
            try:
                prev.close()
            except Exception as exc:  # noqa: BLE001 - preserve the prior live binding
                logger.error("prior memory service close failed (%s)", type(exc).__name__)
                raise RuntimeError("the prior memory service could not be closed") from None
        _service = svc


def release_service(svc: MemoryService) -> None:
    """Close one app-owned service without clearing a newer process-wide binding."""
    global _service
    with _SERVICE_LOCK:
        try:
            svc.close()
        except Exception as exc:  # noqa: BLE001 - retain a failed live binding for retry
            logger.error("memory service close failed (%s)", type(exc).__name__)
            raise RuntimeError("the memory service could not be closed") from None
        if _service is svc:
            _service = None


def _run(fn, *a, **k):
    """Call a service method, mapping validation errors to 400 and the rest to 500."""
    from engraphis.core.browsing import BrowseCursorStale
    from engraphis.core.read_snapshots import ReadSnapshotBusy, ReadSnapshotTimeout
    from engraphis.managed_processing import ProcessingPolicyChanged
    try:
        return fn(*a, **k)
    except GraphIndexRebuilding as exc:
        logger.info("graph index unavailable (%s, job_id=%s)", type(exc).__name__, exc.job_id)
        raise HTTPException(status_code=409, detail={
            "error": f"graph index rebuilding (job {exc.job_id})",
            "index_state": "rebuilding",
            "job_id": exc.job_id,
        }) from None
    except GraphSceneCapacityExceeded as exc:
        logger.info("graph scene exceeds capacity (%s, resource=%s, count=%s, limit=%s)",
                    type(exc).__name__, exc.resource, exc.count, exc.limit)
        raise HTTPException(status_code=413, detail={
            "code": "GRAPH_CAPACITY",
            "error": "graph scene exceeds the safety limit",
            "safety_state": "capacity_exceeded",
            "degraded": True,
            "truncated": False,
            "resource": exc.resource,
            "count": exc.count,
            "limit": exc.limit,
            "recommended_action": (
                "narrow by repository or entity type, or reduce the workspace graph"
            ),
        }) from None
    except WorkspaceBindingError:
        logger.info("dashboard request rejected by workspace binding")
        raise HTTPException(status_code=403, detail={
            "error": "workspace is not permitted by this instance's configuration",
            "code": "workspace_not_permitted",
        }) from None
    except (ReadSnapshotBusy, ReadSnapshotTimeout) as exc:
        busy = isinstance(exc, ReadSnapshotBusy)
        raise HTTPException(status_code=503 if busy else 504, detail={
            "error": "Memory readers are busy. Retry shortly." if busy else
                     "Memory read exceeded its deadline. Retry or narrow the search.",
            "code": "read_busy" if busy else "read_timeout", "retryable": True,
        }, headers={"Retry-After": "1"}) from None
    except MemoryConflict as exc:
        code = exc.code if exc.code in {
            "memory_conflict", "version_conflict", "operation_conflict", "result_unavailable",
        } else "memory_conflict"
        raise HTTPException(status_code=409, detail={
            "error": "Memory changed or this operation was already used. Refresh before editing.",
            "code": code, "retryable": False,
        }) from None
    except ValidationError:
        logger.info("dashboard request rejected")
        raise _invalid_request() from None
    except ProcessingPolicyChanged:
        raise HTTPException(status_code=409, detail={
            "error": "Processing controls changed while Cloud was responding. Reload and retry.",
            "code": "processing_policy_changed",
        }) from None
    except BrowseCursorStale:
        raise HTTPException(status_code=409, detail={
            "error": "Memory listing changed. Restart from the first page.",
            "code": "cursor_stale",
        }) from None
    except ValueError as exc:
        if _is_embedder_mismatch(exc):
            raise HTTPException(status_code=409, detail={
                "error": "Semantic search needs the embedding model that built your data "
                         "(sentence-transformers / all-MiniLM). Install it once — "
                         "pip install \"sentence-transformers>=2.7\" — then restart the "
                         "dashboard. The Memories, Graph, Overview and Audit tabs work without it.",
                "embedder": True}) from None
        logger.info("dashboard request rejected")
        raise _invalid_request() from None
    except HTTPException as exc:
        logger.info("dashboard dependency rejected request (status=%s)", exc.status_code)
        raise _sanitized_http_exception(exc.status_code) from None
    except Exception as exc:  # noqa: BLE001
        if _is_embedder_mismatch(exc):
            raise HTTPException(status_code=409, detail={
                "error": "Semantic search needs the embedding model that built your data "
                         "(sentence-transformers / all-MiniLM). Install it once — "
                         "pip install \"sentence-transformers>=2.7\" — then restart the "
                         "dashboard. The Memories, Graph, Overview and Audit tabs work without it.",
                "embedder": True})
        logger.error("dashboard operation failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail={"error": "internal server error"})


#: What the dashboard shows when a managed failure carries no usable public copy.
_MANAGED_ERROR_FALLBACK = "managed cloud operation failed"
#: Hard ceiling on the forwarded copy. Every message this boundary forwards is fixed,
#: status-keyed public text (see ``_managed_error_message``), so nothing legitimate comes
#: close; a message that does is by definition not the fixed copy and is dropped.
_MANAGED_ERROR_MAX_CHARS = 300
#: Cooldown for identical managed-cloud warnings. The dashboard UI polls these
#: endpoints on a cadence, so a lapsed account would otherwise write one
#: identical warning per poll. Logging only: ``_record_authoritative_denial``
#: below still runs on every denial.
_MANAGED_WARN_COOLDOWN_SECONDS = 300.0
_managed_warn_last: dict = {}


def _managed_error_message(exc) -> str:
    """Return the public copy a ``CloudFeatureError`` carries, or the generic fallback.

    ``CloudFeatureError`` is the *already redacted* form: every raise site in
    ``cloud_features`` builds its message from fixed copy keyed on a status
    (``_public_http_error`` / ``_public_session_error``) or from a local literal. Provider
    bodies, ``CloudSessionError`` text and local state paths are all dropped before the
    exception is constructed, which is the whole point of that type.

    Flattening it again here cost the customer the only actionable part: a 429 or a 5xx
    ("temporarily busy", "temporarily unavailable" — retry) and a 409 ("could not accept the
    current workspace state" — do not retry, fix the session) all rendered as one fixed
    string, so the dashboard's error branch could not tell an outage from a conflict.

    The bound below is a boundary check, not the redaction: it keeps an unexpected message
    (a future raise site that interpolates something, or a subclass raised elsewhere) from
    becoming an unbounded, control-character-carrying string in a JSON error body.
    """

    message = " ".join(str(exc).split())
    if not message or len(message) > _MANAGED_ERROR_MAX_CHARS:
        return _MANAGED_ERROR_FALLBACK
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in message):
        return _MANAGED_ERROR_FALLBACK
    return message


def _managed_call(fn, *args, feature: Optional[str] = None, **kwargs):
    """Map the public cloud-client protocol onto structured dashboard errors.

    ``feature`` names the capability being attempted so a denial can carry the plan that
    actually sells it. It is consumed here and never forwarded to the cloud client.
    """
    from engraphis.cloud_features import CloudFeatureError

    try:
        return fn(*args, **kwargs)
    except CloudFeatureError as exc:
        # A managed-compute 401/402/403 is an authoritative hosted-service decision,
        # not a local presentation failure.  Keep the persisted session and compatibility
        # cache in step with it before returning the redacted dashboard error; otherwise a
        # lapsed, revoked, or de-authorized account can keep seeing paid features enabled
        # until a later background entitlement poll happens to run.
        if exc.status in {401, 402, 403}:
            _record_authoritative_denial()
        warn_key = (type(exc).__name__, exc.status, bool(exc.transient))
        now = time.monotonic()
        last_warn = _managed_warn_last.get(warn_key)
        if last_warn is None or now - last_warn >= _MANAGED_WARN_COOLDOWN_SECONDS:
            _managed_warn_last[warn_key] = now
            logger.warning("managed cloud operation failed (%s, status=%s, transient=%s)",
                           type(exc).__name__, exc.status, exc.transient)
        else:
            logger.debug("managed cloud operation failed (%s, status=%s, transient=%s)",
                         type(exc).__name__, exc.status, exc.transient)
        reason = getattr(exc, "reason", None)
        detail = {"error": _managed_error_message(exc), "managed_cloud": True,
                  "transient": exc.transient}
        if exc.code in {"consent_required", "cloud_unconfigured"}:
            detail["code"] = exc.code
        if reason:
            detail["reason"] = reason
        if exc.status in {401, 402, 403} and exc.code not in {
            "consent_required", "cloud_unconfigured",
        }:
            # A denied paid action must tell the customer what fixes it. The status alone
            # cannot distinguish a lapsed plan, a full Team seat list, a revoked session,
            # and a role problem; those need four different next steps.
            fallback = (
                "entitlement_expired" if exc.status == 402
                else "token_stale" if exc.status == 401
                else "insufficient_role"
            )
            detail["reason"] = reason or fallback
            detail["account_url"] = licensing.account_url()
            tier = licensing.required_plan(feature) if feature else ""
            if reason == "seat_limit_exceeded":
                tier = "team"
            if tier in ("pro", "team"):
                detail["tier_required"] = tier
                detail["upgrade_url"] = (
                    licensing.upgrade_url(tier)
                    if exc.status == 402
                    else licensing.account_url()
                )
            else:
                # No feature name means no safe plan to sell. The account portal is
                # always correct; guessing "pro" would upsell the wrong product.
                detail["upgrade_url"] = licensing.account_url()
        raise HTTPException(
            status_code=exc.status or 503,
            detail=detail,
        ) from None


def _default_ws() -> Optional[str]:
    try:
        wss = service().list_workspaces().get("workspaces") or []
    except (ValidationError, ValueError):
        logger.info("workspace lookup rejected")
        raise _invalid_request() from None
    except HTTPException as exc:
        raise _sanitized_http_exception(exc.status_code) from None
    except Exception as exc:  # noqa: BLE001 - keep internal store details out of HTTP
        logger.error("workspace lookup failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail={"error": "internal server error"}) from None
    try:
        return next(
            (item["name"] for item in wss if isinstance(item, dict) and item.get("name")),
            None,
        )
    except (KeyError, TypeError):
        logger.error("workspace listing returned malformed data")
        raise HTTPException(status_code=500, detail={"error": "internal server error"}) from None


def _require_ws(workspace: Optional[str] = None) -> str:
    """Resolve an explicitly selected workspace, with a legacy default fallback."""
    if workspace is not None:
        try:
            return service()._clean_ws(workspace)
        except WorkspaceBindingError:
            logger.info("workspace request rejected by binding")
            raise HTTPException(status_code=403, detail={
                "error": "workspace is not permitted by this instance's configuration",
            }) from None
        except (ValidationError, ValueError):
            logger.info("workspace request rejected")
            raise _invalid_request() from None
        except HTTPException as exc:
            raise _sanitized_http_exception(exc.status_code) from None
        except Exception:  # noqa: BLE001 — never carry internal details into the response
            logger.error("workspace validation failed")
            raise HTTPException(status_code=500, detail={"error": "internal server error"}) from None
    ws = _default_ws()
    if not ws:
        raise HTTPException(
            status_code=400,
            detail={"error": "No workspace exists yet. Create one first."},
        )
    return ws


def _mem(m: dict) -> dict:
    """Normalize a v2 memory dict to the fields the dashboard cards render."""
    return {
        "id": m.get("id") or m.get("memory_id") or "",
        "document_id": m.get("id") or m.get("memory_id") or "",
        "version": m.get("version"), "can_revise": m.get("can_revise"),
        "workspace_id": m.get("workspace_id"),
        "repo_id": m.get("repo_id"), "session_id": m.get("session_id"),
        "title": m.get("title") or "",
        "content": m.get("content") or m.get("summary") or "",
        "memory_type": m.get("mtype") or "semantic",
        "scope": m.get("scope") or "",
        "namespace": m.get("workspace") or m.get("scope") or "",
        "score": m.get("score"),
        "relative_score": m.get("relative_score"),
        "absolute_support": m.get("absolute_support"),
        "arm": m.get("arm"),
        "retention": m.get("retention"),
        "pinned": bool(m.get("pinned", False)),
        "importance": m.get("importance"),
        "valid_from": m.get("valid_from"),
        "valid_to": m.get("valid_to"),
        "valid_to_recorded_at": m.get("valid_to_recorded_at"),
        "expired_at": m.get("expired_at"),
        "ingested_at": m.get("ingested_at"),
        "subject_key": m.get("subject_key") or "",
        "claim_kind": m.get("claim_kind") or "",
        "provenance": m.get("provenance") or {},
    }


def _is_embedder_mismatch(exc) -> bool:
    """Recognize the legacy vector-shape failure without returning its text."""
    message = str(exc)
    return "not aligned" in message or ("256" in message and "384" in message)


def _keyword_search(ws, q, limit=20, *, as_of: Optional[float] = None,
                    valid_at: Optional[float] = None,
                    known_at: Optional[float] = None,
                    repo: Optional[str] = None, session_id: Optional[str] = None,
                    include_invalid: bool = False, closed_only: bool = False):
    """Non-semantic fallback: match memories by keyword (title/content LIKE) so the
    Recall/Why/Timeline tabs still return results when the embedder is unavailable."""
    import json as _json
    import sqlite3 as _sql
    terms = (q or "").split()[:6]
    if not terms:
        return []
    current_service = service()
    route = current_service.resolve_workspace(ws, repo=repo, session_id=session_id)
    ws, repo = route["workspace"], route["repo"]
    # Read through the active store rather than opening a second raw SQLite connection.
    # This keeps dashboard reads on the same database/connection semantics as writes,
    # including :memory: databases, SQLCipher, and custom store connectors.
    conn = current_service.store.conn
    try:
        row = conn.execute("SELECT id FROM workspaces WHERE name=?", (ws,)).fetchone()
        if row is None:
            return []
        rid = current_service._lookup_repo(row["id"], repo) if repo else None
        if repo and rid is None:
            return []
        if session_id and current_service.store.get_session(session_id) is None:
            return []
        # Match the public Recall contract even if semantic retrieval cannot run.
        # A model-dimension mismatch must degrade retrieval quality, never silently
        # turn a historical request into a present-time data leak.
        if as_of is not None and valid_at is not None and float(as_of) != float(valid_at):
            raise ValidationError("as_of and valid_at must match when both are supplied")
        world_anchor = float(valid_at if valid_at is not None else as_of) if (
            valid_at is not None or as_of is not None
        ) else time.time()
        system_anchor = float(known_at) if known_at is not None else time.time()
        sql = ("SELECT id, scope, mtype, title, content, summary, pinned, importance, "
               "valid_from, valid_to, valid_to_recorded_at, ingested_at, expired_at, "
               "subject_key, claim_kind, provenance, metadata FROM memories "
               "WHERE workspace_id=?")
        args = [row["id"]]
        if not include_invalid:
            sql += (" AND (valid_from IS NULL OR valid_from<=?) "
                    "AND (valid_to IS NULL OR ?<valid_to "
                    "OR (valid_to_recorded_at IS NOT NULL AND ?<valid_to_recorded_at))")
            args.extend([world_anchor, world_anchor, system_anchor])
        sql += (" AND (ingested_at IS NULL OR ingested_at<=?) "
                "AND (expired_at IS NULL OR ?<expired_at)")
        args.extend([system_anchor, system_anchor])
        if closed_only:
            sql += (" AND valid_to IS NOT NULL AND valid_to<=? "
                    "AND (valid_to_recorded_at IS NULL OR valid_to_recorded_at<=?)")
            args.extend([world_anchor, system_anchor])
        if session_id:
            sql += " AND (scope IN ('workspace','user') OR (scope='session' AND session_id=?)"
            args.append(session_id)
            if rid:
                sql += " OR (scope='repo' AND repo_id=?)"
                args.append(rid)
            sql += ")"
        elif rid:
            sql += " AND (scope IN ('workspace','user') OR (scope='repo' AND repo_id=?))"
            args.append(rid)
        else:
            sql += " AND COALESCE(scope, 'workspace')!='session'"
        sql += " AND (" + " OR ".join(["title LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\'" for _ in terms]) + ")"
        for t in terms:
            args += ["%" + _escape_like(t) + "%", "%" + _escape_like(t) + "%"]
        sql += " ORDER BY COALESCE(last_access, valid_from) DESC"
        rows = conn.execute(sql, args).fetchall()
    except _sql.Error as exc:
        logger.error("dashboard keyword search failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail={"error": "internal server error"}) from None

    def _prov(pp):
        try:
            return _json.loads(pp) if isinstance(pp, str) and pp else {}
        except Exception:  # noqa: BLE001
            return {}
    eligible = []
    for row in rows:
        provenance = _prov(row["provenance"])
        metadata = _prov(row["metadata"])
        if not prompt_eligible(provenance, metadata):
            continue
        eligible.append({
            "id": row["id"], "document_id": row["id"], "title": row["title"] or "",
            "content": row["content"] or row["summary"] or "",
            "memory_type": row["mtype"] or "semantic", "scope": row["scope"] or "",
            "pinned": bool(row["pinned"]), "importance": row["importance"],
            "valid_from": row["valid_from"], "valid_to": row["valid_to"],
            "valid_to_recorded_at": row["valid_to_recorded_at"],
            "ingested_at": row["ingested_at"], "expired_at": row["expired_at"],
            "subject_key": row["subject_key"] or "", "claim_kind": row["claim_kind"] or "",
            "provenance": provenance,
        })
    # Do not cap the SQL candidates first: untrusted recent rows must not consume
    # the caller's result budget and hide eligible fallback evidence.
    requested = int(limit)
    return eligible if requested < 0 else eligible[:requested]


def _score_keyword_recall(query: str, memories: list[dict]) -> list[dict]:
    """Attach truthful lexical-only scores to degraded recall results.

    The fallback has no usable semantic embedder, so its absolute evidence signal is
    lexical Jaccard only. The relative compatibility score follows the normal recall
    contract by min-max normalizing within this response; ties retain the SQL fallback's
    recency order.
    """
    query_tokens = tokenize(query)
    absolute = {
        str(memory.get("id") or index): jaccard(
            query_tokens,
            tokenize(f"{memory.get('title') or ''}\n{memory.get('content') or ''}"),
        )
        for index, memory in enumerate(memories)
    }
    relative = normalize(absolute)
    scored = []
    for index, memory in enumerate(memories):
        key = str(memory.get("id") or index)
        item = dict(memory)
        item["score"] = round(relative.get(key, 0.0), 4)
        item["relative_score"] = item["score"]
        item["absolute_support"] = round(absolute.get(key, 0.0), 4)
        item["arm"] = "lexical"
        scored.append((index, item))
    scored.sort(key=lambda pair: (-pair[1]["relative_score"], pair[0]))
    return [item for _index, item in scored]


def _apply_keyword_mtype_limits(
    memories: list[dict],
    limits: Optional[dict],
    *,
    k: int,
) -> list[dict]:
    """Apply the semantic recall type-cap contract to degraded lexical results."""
    selected = []
    counts: dict[str, int] = {}
    normalized = {str(key): int(value) for key, value in (limits or {}).items()}
    for memory in memories:
        if len(selected) >= max(0, int(k)):
            break
        mtype = str(memory.get("memory_type") or memory.get("mtype") or "semantic")
        limit = normalized.get(mtype)
        if limit is not None and counts.get(mtype, 0) >= limit:
            continue
        selected.append(memory)
        counts[mtype] = counts.get(mtype, 0) + 1
    return selected


# ── health / bootstrap ────────────────────────────────────────────────────────
@router.get("")
def api_index():
    """Small, stable landing document for the API URL printed by the dashboard."""
    from engraphis import __version__
    return {
        "service": "engraphis",
        "version": __version__,
        "health": "/api/health",
        "ready": "/api/ready",
        "openapi": "/api/openapi.json",
    }


@router.get("/health")
def health():
    return {"status": "ok", "engine": "v2"}


@router.get("/build")
def build():
    from engraphis.build_info import build_info
    return _run(build_info, service())


@router.get("/bootstrap")
def bootstrap(include_stats: bool = True):
    from engraphis import __version__
    lic = get_license()
    current_service = service()
    wss = _run(current_service.list_workspaces).get("workspaces") or []
    # A workspace-bound server rejects global aggregate statistics. Bootstrap must
    # first choose one of the already-authorized workspaces so the dashboard can
    # establish WS instead of failing before it renders the workspace switcher.
    scoped_stats_workspace = None
    if current_service.allowed_workspaces is not None and wss:
        scoped_stats_workspace = max(
            wss,
            key=lambda item: (int(item.get("memories") or 0), str(item.get("name") or "")),
        ).get("name")
    if not include_stats:
        bootstrap_stats = None
    elif current_service.allowed_workspaces is not None and not wss:
        # A bound deployment must never fall back to a global aggregate when its
        # allow-list has no visible workspace.  ``stats()`` correctly rejects that
        # request for tenant isolation, but bootstrap is also the dashboard's empty
        # state and must remain loadable so the operator can repair the binding.
        bootstrap_stats = {
            "workspace": None,
            "memories": 0,
            "by_type": {},
            "total_rows": 0,
            "workspaces": 0,
            "sessions": 0,
            "schema_version": getattr(current_service.store, "schema_version", None),
            "prompt_eligibility": {},
            "embedding": {},
        }
    else:
        bootstrap_stats = _run(current_service.stats, workspace=scoped_stats_workspace)
    emb = None
    try:
        from engraphis.backends.embedder_deterministic import DeterministicEmbedder
        e = current_service.engine.embedder
        d = int(getattr(e, "dim", 0))
        semantic = not isinstance(e, DeterministicEmbedder)
        # ``LAST_EMBEDDER_ERROR`` may contain a provider exception. The bootstrap
        # contract exposes capability metadata only, never the failure text.
        emb = {"class": type(e).__name__, "dim": d, "semantic": semantic,
               "model": settings.embed_model}
    except Exception:  # noqa: BLE001
        pass
    return {
        "version": __version__,
        "license": lic,
        "workspaces": wss,
        "stats": bootstrap_stats,
        "embedder": emb,
        # Non-blocking best-known update snapshot; the dashboard renders an "update
        # available" banner from this and a background refresh warms the cache.
        "update": _update_snapshot(),
    }


def _update_snapshot() -> dict:
    """Best-known update snapshot for the dashboard; never raises into bootstrap."""
    try:
        from engraphis import update_check
        return update_check.snapshot()
    except Exception:  # noqa: BLE001 - a convenience feature must not break bootstrap
        return {"enabled": False, "update_available": False}


@router.get("/update")
def api_update(force: bool = False):
    """Update-availability snapshot for the dashboard banner.

    Cached ~24h and fail-silent: reports the newest published release vs the installed
    version. ``?force=1`` bypasses the cache and re-checks now.
    """
    try:
        from engraphis import update_check
        return update_check.check(force=True) if force else update_check.snapshot()
    except Exception:  # noqa: BLE001
        return {"enabled": False, "update_available": False}


# ── workspaces / stats ────────────────────────────────────────────────────────
@router.get("/workspaces")
def workspaces():
    return _run(service().list_workspaces)


class _WorkspaceRoutingReq(BaseModel):
    workspace: str = Field(min_length=1, max_length=200)
    repo: str = Field(min_length=1, max_length=200)
    enabled: StrictBool = True


@router.get("/workspace-routing")
def workspace_routing(repo: str = Query(..., min_length=1, max_length=200)):
    return _run(service().get_workspace_routing, repo)


@router.post("/workspace-routing")
def workspace_routing_set(req: _WorkspaceRoutingReq):
    return _run(service().set_workspace_routing, req.workspace, repo=req.repo,
                enabled=req.enabled)


# ── LLM connection status + test (dashboard "Connect your LLM" card) ───────────

# Provider → sensible default model, so the dashboard's provider picker can prefill a
# working model name without the user needing to know the provider's catalogue.
_LLM_DEFAULT_MODELS = {
    "managed": "nvidia/nemotron-3-ultra-550b-a55b:free",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-sonnet-5-5",
    "google": "gemini-1.5-flash",
    "openrouter": "openai/gpt-4o-mini",
}

_llm_connection_state: dict = {
    "ok": False,
    "provider": "",
    "model": "",
    "tested_at": 0.0,
}
_LLM_PUBLIC_TEST_STATE_FIELDS = (
    "extractor",
    "extractor_enabled",
    "auto_extract",
    "auto_enabled",
    "persisted",
)
_llm_extractor_lock = threading.RLock()
_sync_token_state_lock = threading.RLock()


class _DisabledExtractor:
    """A race-safe equivalent of ``extractor=None`` for live configuration changes.

    ``MemoryEngine.ingest`` checks the attribute and then reads it again for ``extract``.
    Replacing a live extractor with ``None`` between those reads can raise AttributeError;
    a stable no-op object instead returns no facts and lets the engine use its normal
    passthrough fallback.
    """

    @staticmethod
    def extract(text: str, *, context: str = "") -> list:
        return []


_DISABLED_EXTRACTOR = _DisabledExtractor()


def _extractor_enabled() -> bool:
    from engraphis.backends.extractor import LLMExtractor, StructuredLLMExtractor
    engine = service().engine
    extractor = engine.extractor
    if isinstance(extractor, (LLMExtractor, StructuredLLMExtractor)):
        return True
    if extractor is None and getattr(engine, "_auto_extractor_factory", None) is not None:
        from engraphis.llm.client import auto_managed_extractor_allowed
        return auto_managed_extractor_allowed()
    return False


def _close_llm(llm) -> None:
    if llm is not None and hasattr(llm, "close"):
        try:
            llm.close()
        except Exception:  # noqa: BLE001 - cleanup cannot block a settings change
            pass


def _retire_extractor(extractor) -> None:
    """Close an old extractor only after every in-flight request releases it."""
    llm = getattr(extractor, "llm", None)
    if llm is None or not hasattr(llm, "close"):
        return
    try:
        weakref.finalize(extractor, _close_llm, llm)
    except TypeError:
        # A non-weak-referenceable third-party extractor cannot be closed safely here:
        # another request may still be using it. Prefer a bounded, rare resource leak to
        # terminating an in-flight provider call.
        logger.warning("retired LLM extractor could not be finalized safely")


def _set_llm_extractor(enabled: bool, *, persist: bool = True) -> dict:
    """Apply the dashboard extractor switch immediately and, when possible, durably."""
    with _llm_extractor_lock:
        return _set_llm_extractor_locked(enabled, persist=persist)


def _set_llm_extractor_locked(enabled: bool, *, persist: bool) -> dict:
    old = service().engine.extractor
    if enabled:
        from engraphis.backends.extractor import PassthroughExtractor, get_extractor
        new = get_extractor("llm_structured")
        if isinstance(new, PassthroughExtractor):
            raise RuntimeError("structured LLM extractor could not be initialized")
        service().engine.extractor = new
        extractor = "llm_structured"
    else:
        service().engine.extractor = _DISABLED_EXTRACTOR
        extractor = "none"
    if old is not service().engine.extractor:
        _retire_extractor(old)

    settings.extractor = extractor
    settings.llm_auto_extract = bool(enabled)
    os.environ["ENGRAPHIS_EXTRACTOR"] = extractor
    os.environ["ENGRAPHIS_LLM_AUTO_EXTRACT"] = "1" if enabled else "0"
    persisted = False
    if persist:
        try:
            from engraphis.config import persist_project_env
            persist_project_env({
                "ENGRAPHIS_EXTRACTOR": extractor,
                "ENGRAPHIS_LLM_AUTO_EXTRACT": "1" if enabled else "0",
            })
            persisted = True
        except (OSError, ValueError) as exc:
            logger.warning("could not persist LLM extractor setting (%s)", type(exc).__name__)
    return {
        "extractor": extractor,
        "extractor_enabled": bool(enabled),
        "auto_extract": bool(enabled),
        "persisted": persisted,
    }


def _effective_llm_config() -> tuple[str, str, bool, bool]:
    """Return ``(provider, model, key_set, is_managed)`` accounting for Pro/Team managed LLM."""
    from engraphis.llm.client import (
        managed_cloud_llm_available,
        managed_cloud_session_configured,
    )

    raw_provider = (settings.llm_provider or "openai").strip().lower()
    raw_model = settings.llm_model
    has_key = bool(settings.llm_api_key)
    explicit_managed = raw_provider == "managed"
    cloud_ready = False if explicit_managed else managed_cloud_llm_available()
    if explicit_managed or (
        not has_key
        and raw_provider in {"", "openai"}
        and not settings.llm_base_url
        and cloud_ready
    ):
        provider = "managed"
        model = (
            raw_model
            if (raw_model and raw_model != "gpt-4o-mini")
            else _LLM_DEFAULT_MODELS["managed"]
        )
        key_set = managed_cloud_session_configured() if explicit_managed else cloud_ready
        return provider, model, key_set, True
    provider = raw_provider or "openai"
    model = raw_model or _LLM_DEFAULT_MODELS.get(provider, "")
    return provider, model, has_key, False


def _record_llm_test(result: dict) -> None:
    provider, model, _key_set, _is_managed = _effective_llm_config()
    with _llm_extractor_lock:
        _llm_connection_state.update({
            "ok": bool(result.get("ok")),
            "provider": provider,
            "model": model,
            "tested_at": time.time(),
        })


def _public_llm_test_result(result: dict, *, error: str = "") -> dict:
    """Return the strict HTTP allow-list for an LLM connection test.

    Provider replies and arbitrary adapter fields are untrusted external payloads. They
    may be useful inside the process, but must never cross the dashboard API boundary.
    """
    result = result if isinstance(result, dict) else {}
    provider, model, _key_set, _is_managed = _effective_llm_config()
    ok = bool(result.get("ok"))
    public = {"ok": ok, "provider": provider, "model": model}
    for field in _LLM_PUBLIC_TEST_STATE_FIELDS:
        if field in result:
            public[field] = result[field]
    if not ok:
        public["error"] = error or (
            "The provider test failed. Check the configured provider, model, API key, "
            "and network connection."
        )
    return public


def _llm_is_verified(provider: str, model: str) -> bool:
    with _llm_extractor_lock:
        return bool(
            _llm_connection_state.get("ok")
            and _llm_connection_state.get("provider") == provider
            and _llm_connection_state.get("model") == model
        )


@router.get("/llm/status")
def llm_status():
    """Report the configured LLM provider/model/key presence and the active extractor,
    retention-supervision mode, and a ready-to-paste .env snippet for the dashboard's
    "Connect your LLM" card. Never returns the API key or custom provider endpoint —
    only whether each is set."""
    provider, model, key_set, is_managed = _effective_llm_config()
    verified = bool(key_set and _llm_is_verified(provider, model))
    auth_line = (
        "# Included with Pro and Team via your connected Engraphis Cloud session\n"
        if is_managed
        else "ENGRAPHIS_LLM_API_KEY=<your-key>\n"
    )
    return {
        "provider": provider,
        "model": model,
        "key_set": key_set,
        "managed": is_managed,
        "included_allowance_daily": 100 if is_managed else None,
        "custom_base_url_configured": False if is_managed else bool(settings.llm_base_url),
        "extractor": settings.extractor,
        "extractor_enabled": _extractor_enabled(),
        "retention_supervisor": settings.retention_supervisor,
        "auto_extract": bool(settings.llm_auto_extract),
        "configured": key_set and bool(model),
        "working": verified,
        "tested_at": (_llm_connection_state.get("tested_at") if verified else 0.0),
        "default_models": _LLM_DEFAULT_MODELS,
        # A copy-paste .env block so the user doesn't have to memorise var names.
        "env_snippet": (
            f"ENGRAPHIS_LLM_PROVIDER={provider}\n"
            f"ENGRAPHIS_LLM_MODEL={model}\n"
            + auth_line
            + ("ENGRAPHIS_EXTRACTOR=llm_structured\n" if key_set else "# set ENGRAPHIS_EXTRACTOR=llm_structured to use it\n")
            + "ENGRAPHIS_LLM_AUTO_EXTRACT=1\n"
        ),
    }


@router.post("/llm/test")
def llm_test():
    """Live-test the configured LLM with a tiny completion. POST so the dashboard auth
    gate (member+ in team mode) applies — testing spends a fraction of a cent of the
    instance's API credit, so it's not a viewer action. Returns an allow-listed status,
    never the provider reply; failures are mapped to a generic error."""
    _provider, _model, key_set, is_managed = _effective_llm_config()
    if not key_set:
        _record_llm_test({"ok": False})
        missing_error = (
            "No Engraphis Cloud session configured for included managed LLM. Connect your "
            "Pro or Team account with engraphis-connect, or set ENGRAPHIS_LLM_API_KEY."
            if is_managed
            else "No API key configured. Set ENGRAPHIS_LLM_API_KEY in your owner-private ~/.engraphis/config.env and restart."
        )
        return _public_llm_test_result(
            {"ok": False},
            error=missing_error,
        )
    try:
        from engraphis.llm.client import LLMClient
        with LLMClient() as llm:
            result = llm.ping()
        result = result if isinstance(result, dict) else {"ok": False}
        _record_llm_test(result)
        if result.get("ok") and settings.llm_auto_extract:
            result.update(_set_llm_extractor(True))
            result["auto_enabled"] = True
        else:
            result.update({
                "extractor": settings.extractor,
                "extractor_enabled": _extractor_enabled(),
                "auto_extract": bool(settings.llm_auto_extract),
                "auto_enabled": False,
            })
        return _public_llm_test_result(result)
    except Exception as exc:  # noqa: BLE001
        _record_llm_test({"ok": False})
        logger.error("LLM connection test failed (%s)", type(exc).__name__)
        return _public_llm_test_result({"ok": False})


class _ExtractorToggleReq(BaseModel):
    enabled: bool


@router.post("/llm/extractor")
def llm_extractor_toggle(req: _ExtractorToggleReq):
    """Turn structured extraction on/off immediately; enabling requires a live provider."""
    if not req.enabled:
        return {"ok": True, **_set_llm_extractor(False)}
    provider, model, key_set, is_managed = _effective_llm_config()
    if not key_set:
        missing_error = (
            "Connect your Engraphis Cloud Pro or Team account with engraphis-connect "
            "before enabling managed extraction."
            if is_managed
            else "Connect an LLM and set its API key before enabling extraction."
        )
        raise HTTPException(status_code=400, detail={"error": missing_error})
    try:
        from engraphis.llm.client import LLMClient
        with LLMClient() as llm:
            result = llm.ping()
    except Exception as exc:  # noqa: BLE001 - provider clients fail in many library-specific ways
        _record_llm_test({"ok": False})
        logger.error("LLM extractor verification failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=400, detail={
            "error": "The configured LLM could not be verified. Check the provider, "
                     "model, API key, and network connection."}) from None
    result = result if isinstance(result, dict) else {"ok": False}
    _record_llm_test(result)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail={
            "error": "The configured LLM could not be verified. Check the provider, "
                     "model, API key, and network connection."})
    return {"ok": True, "provider": provider,
            "model": model, **_set_llm_extractor(True)}


def _metadata_object(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError, RecursionError):
        return {}


@router.get("/llm/activity")
def llm_activity(workspace: Optional[str] = None,
                 limit: int = Query(default=100, ge=1, le=500)):
    """List memories the LLM extracted, consolidated, or retention-classified.

    This is intentionally a derived audit view: it exposes stored memory outcomes and
    bounded metadata, never prompts, API keys, or raw provider responses.
    """
    ws = workspace or _default_ws()
    if not ws:
        return {"workspace": "", "count": 0, "activities": []}
    try:
        ws = service()._clean_ws(ws)
    except (ValidationError, ValueError):
        logger.info("LLM activity request rejected")
        raise _invalid_request() from None
    row = service().store.conn.execute(
        "SELECT id FROM workspaces WHERE name=?", (ws,)
    ).fetchone()
    if row is None:
        return {"workspace": ws, "count": 0, "activities": []}
    rows = service().store.conn.execute(
        "SELECT id, title, content, mtype, ingested_at, metadata FROM memories "
        "WHERE workspace_id=? AND COALESCE(scope, 'workspace')!='session' "
        "AND valid_to IS NULL AND expired_at IS NULL AND ("
        "metadata LIKE '%\"llm_extraction\"%' OR "
        "metadata LIKE '%\"structured_extraction\"%' OR "
        "metadata LIKE '%\"structured_consolidation\"%' OR "
        "metadata LIKE '%\"retention_supervision\"%') "
        "ORDER BY ingested_at DESC LIMIT ?",
        (row["id"], max(1, min(500, int(limit)))),
    ).fetchall()
    activities = []
    for record in rows:
        metadata = _metadata_object(record["metadata"])
        extraction = metadata.get("llm_extraction")
        consolidation = metadata.get("structured_consolidation")
        retention = metadata.get("retention_supervision")
        if isinstance(extraction, dict):
            action = "extracted"
            detail = extraction
        elif isinstance(consolidation, dict):
            action = "consolidated"
            detail = consolidation
        elif isinstance(retention, dict) and retention.get("source") == "llm":
            action = "retention supervised"
            detail = retention
        elif isinstance(metadata.get("structured_extraction"), dict):
            action = "extracted"
            detail = {"mode": "llm_structured", "legacy": True}
        else:
            continue
        raw_structured = metadata.get("structured_extraction")
        structured = raw_structured if isinstance(raw_structured, dict) else {}
        raw_unverified = metadata.get("unverified_derived_graph")
        unverified = raw_unverified if isinstance(raw_unverified, dict) else {}
        entities = (
            metadata.get("entities")
            or structured.get("entities")
            or unverified.get("entities")
            or []
        )
        relations = (
            metadata.get("relations")
            or structured.get("relations")
            or unverified.get("relations")
            or []
        )
        activities.append({
            "id": record["id"],
            "title": record["title"] or "",
            "content": record["content"] or "",
            "mtype": record["mtype"] or "semantic",
            "ingested_at": record["ingested_at"],
            "action": action,
            "provider": detail.get("provider") or "",
            "model": detail.get("model") or "",
            "mode": detail.get("mode") or "",
            "fact_index": detail.get("fact_index"),
            "fact_count": detail.get("fact_count"),
            "confidence": detail.get("confidence", structured.get("confidence")),
            "entities": entities[:20] if isinstance(entities, list) else [],
            "relations": relations[:10] if isinstance(relations, list) else [],
            "source_count": detail.get("source_count"),
        })
    return {"workspace": ws, "count": len(activities), "activities": activities}


class _CreateWsReq(BaseModel):
    workspace: str
    description: str = ""
    visibility: str = "personal"
    confirmed: bool = False


@router.post("/workspaces/create")
def workspaces_create(req: _CreateWsReq):
    """Create an empty workspace/folder up front (see MemoryService.create_workspace).
    In team mode this is a POST, so the dashboard's auth gate requires the member role or
    above — viewers can't create folders, members and admins can. New folders are personal
    by default. A shared folder needs an explicit ``visibility='shared'`` request plus
    ``confirmed=true``; the owner is taken from the session, never from the request body."""
    return _run(service().create_workspace, req.workspace, req.description,
                visibility=req.visibility, confirmed=req.confirmed)


class _WorkspaceVisibilityReq(BaseModel):
    workspace: str
    visibility: str
    confirmed: bool = False


@router.post("/workspaces/visibility")
def workspaces_visibility(req: _WorkspaceVisibilityReq):
    """Change folder sharing only after the caller explicitly confirms it."""
    return _run(service().set_workspace_visibility, req.workspace, req.visibility,
                confirmed=req.confirmed)


class _RenameWsReq(BaseModel):
    workspace: str
    new_name: str


@router.post("/workspaces/rename")
def workspaces_rename(req: _RenameWsReq):
    return _run(service().rename_workspace, req.workspace, req.new_name)


class _DescribeWsReq(BaseModel):
    workspace: str
    description: str = ""


@router.post("/workspaces/describe")
def workspaces_describe(req: _DescribeWsReq):
    return _run(service().set_workspace_description, req.workspace, req.description)


class _CopyWsReq(BaseModel):
    workspace: str
    new_name: Optional[str] = None


@router.post("/workspaces/copy")
def workspaces_copy(req: _CopyWsReq):
    """Duplicate ``workspace`` into a new one (see MemoryService.copy_workspace). When
    ``new_name`` is omitted the name is auto-generated so the dashboard's Copy button
    is a single click."""
    return _run(service().copy_workspace, req.workspace, req.new_name)


class _DeleteWsReq(BaseModel):
    workspace: str


@router.post("/workspaces/delete")
def workspaces_delete(req: _DeleteWsReq):
    return _run(service().delete_workspace, req.workspace)


class _MergeWsReq(BaseModel):
    source: str
    target: str


@router.post("/workspaces/merge")
def workspaces_merge(req: _MergeWsReq):
    """Fold ``source`` workspace into ``target`` (lossless move, see MemoryService.merge_workspaces)."""
    return _run(service().merge_workspaces, req.source, req.target)


class _MemoryMovePreviewReq(BaseModel):
    workspace: str = Field(min_length=1, max_length=200)
    target_workspace: str = Field(min_length=1, max_length=200)
    memory_ids: list[str] = Field(min_length=1, max_length=500)


class _MemoryMoveReq(_MemoryMovePreviewReq):
    preview_token: str = Field(min_length=1, max_length=200)
    confirmed: StrictBool = False


@router.post("/memories/move-preview")
def memories_move_preview(req: _MemoryMovePreviewReq):
    return _run(service().preview_memory_move, workspace=req.workspace,
                target_workspace=req.target_workspace, memory_ids=req.memory_ids)


@router.post("/memories/move")
def memories_move(req: _MemoryMoveReq):
    return _run(service().move_memories, workspace=req.workspace,
                target_workspace=req.target_workspace, memory_ids=req.memory_ids,
                preview_token=req.preview_token, confirmed=req.confirmed)


class _ImportFolderReq(BaseModel):
    workspace: str
    path: str = Field(max_length=1024)
    file_pattern: str = "*.md"
    memory_type: str = "semantic"
    derive_facts: bool = False


@router.post("/workspaces/import-folder")
def workspaces_import_folder(req: _ImportFolderReq):
    """Import files from a directory on the machine running Engraphis into ``workspace``,
    one memory per file (see MemoryService.import_folder, SECURITY.md §5). Team mode
    restricts this server-local filesystem read to administrators; the allowlisted-root
    traversal guard itself lives in the service layer."""
    return _run(service().import_folder, workspace=req.workspace, path=req.path,
                file_pattern=req.file_pattern, memory_type=req.memory_type,
                derive_facts=req.derive_facts)


_IMPORT_FILES_OPENAPI = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["workspace", "files"],
                    "properties": {
                        "workspace": {"type": "string"},
                        "memory_type": {"type": "string", "default": "semantic"},
                        "derive_facts": {"type": "boolean", "default": False},
                        "files": {
                            "type": "array",
                            "items": {"type": "string", "format": "binary"},
                        },
                    },
                },
            },
        },
    },
}


def _multipart_bool(value: object, *, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"1", "true", "on", "yes"}:
            return True
        if normalized in {"0", "false", "off", "no", ""}:
            return False
    raise HTTPException(status_code=422, detail={
        "error": f"{field} must be a boolean",
    })


async def _import_uploaded_files(
    *, workspace: str, memory_type: str, derive_facts: bool, files: list,
):
    from engraphis.service import (
        MAX_IMPORT_FILES,
        MAX_IMPORT_RESOURCE_BYTES,
        MAX_IMPORT_TOTAL_BYTES,
        _skip_import_path,
    )

    if len(files) > MAX_IMPORT_FILES:
        raise HTTPException(status_code=413, detail={
            "error": f"too many files (max {MAX_IMPORT_FILES})"
        })
    payload = []
    total = 0
    for uploaded in files:
        name = getattr(uploaded, "filename", "") or "untitled"
        declared_size = getattr(uploaded, "size", None)
        if declared_size is not None and (type(declared_size) is not int or declared_size < 0):
            raise HTTPException(status_code=422, detail={"error": "invalid upload size"})
        remaining = MAX_IMPORT_TOTAL_BYTES - total
        if declared_size is not None and declared_size > MAX_IMPORT_RESOURCE_BYTES:
            raise HTTPException(status_code=413, detail={"error": f"{name} is too large"})
        if declared_size is not None and declared_size > remaining:
            raise HTTPException(status_code=413, detail={
                "error": f"upload batch exceeds {MAX_IMPORT_TOTAL_BYTES} bytes"
            })
        if isinstance(name, str) and _skip_import_path(name):
            if declared_size is None:
                raise HTTPException(status_code=422, detail={"error": "upload size is required"})
            # Multipart parsing has already spooled these bytes; skipping reads must
            # still account for the declared resource cost.
            total += declared_size
            # Preserve the service's scanned/skipped report without reading bytes.
            payload.append({"name": name, "data": b""})
            continue
        if not callable(getattr(uploaded, "read", None)):
            raise HTTPException(status_code=422, detail={
                "error": "files must contain uploads",
            })
        raw = await uploaded.read(
            min(MAX_IMPORT_RESOURCE_BYTES, max(0, remaining)) + 1
        )
        if len(raw) > MAX_IMPORT_RESOURCE_BYTES:
            raise HTTPException(status_code=413, detail={
                "error": f"{getattr(uploaded, 'filename', '') or 'file'} is too large"
            })
        if len(raw) > remaining:
            raise HTTPException(status_code=413, detail={
                "error": f"upload batch exceeds {MAX_IMPORT_TOTAL_BYTES} bytes"
            })
        total += max(len(raw), declared_size or 0)
        payload.append({
            "name": name,
            "data": raw,
        })
    return await run_in_threadpool(
        _run,
        service().import_files,
        workspace=workspace,
        files=payload,
        memory_type=memory_type,
        derive_facts=derive_facts,
    )


@router.post("/workspaces/import-files", openapi_extra=_IMPORT_FILES_OPENAPI)
async def workspaces_import_files(request: Request):
    """Parse uploads under transport-level part/file ceilings before service work."""
    from engraphis.service import MAX_IMPORT_FILES, MAX_IMPORT_RESOURCE_BYTES

    async with request.form(
        max_files=MAX_IMPORT_FILES,
        max_fields=3,
        max_part_size=MAX_IMPORT_RESOURCE_BYTES,
    ) as form:
        workspace = form.get("workspace")
        memory_type = form.get("memory_type", "semantic")
        if not isinstance(workspace, str) or not workspace:
            raise HTTPException(status_code=422, detail={
                "error": "workspace is required",
            })
        if not isinstance(memory_type, str):
            raise HTTPException(status_code=422, detail={
                "error": "memory_type must be text",
            })
        return await _import_uploaded_files(
            workspace=workspace,
            memory_type=memory_type,
            derive_facts=_multipart_bool(
                form.get("derive_facts", "false"), field="derive_facts"
            ),
            files=list(form.getlist("files")),
        )


class _PostgresImportReq(BaseModel):
    dsn: str
    workspace: str
    repo: Optional[str] = None
    schemas: Optional[list[str]] = None


@router.post("/resources/postgres")
def resources_postgres(req: _PostgresImportReq):
    return _run(
        service().import_postgres_schema, req.dsn, workspace=req.workspace,
        repo=req.repo, schemas=req.schemas,
    )


class _UpdateMemReq(BaseModel):
    id: str
    workspace: Optional[str] = None
    title: Optional[str] = None
    memory_type: Optional[str] = None
    importance: Optional[float] = None


@router.post("/memory/update")
def memory_update(req: _UpdateMemReq):
    ws = req.workspace or _default_ws()
    return _run(service().update_memory, req.id, workspace=ws,
                title=req.title, mtype=req.memory_type, importance=req.importance)


class _ReorderReq(BaseModel):
    ids: list[str]
    workspace: Optional[str] = None
    repo: Optional[str] = None


@router.post("/memories/reorder")
def memories_reorder(req: _ReorderReq):
    """Persist the Memories tab's drag-to-reorder position for a full id list."""
    ws = req.workspace or _default_ws()
    return _run(service().reorder_memories, req.ids, workspace=ws, repo=req.repo)


@router.get("/stats")
def stats(workspace: Optional[str] = None):
    return _run(service().stats, workspace=workspace)


# ── recall / search ───────────────────────────────────────────────────────────
@router.get("/recall")
def recall(q: str = Query(..., min_length=1, max_length=10_000),
           workspace: Optional[str] = None,
           repo: Optional[str] = None, session_id: Optional[str] = None,
           k: int = Query(default=8, ge=1, le=50),
           mtype: Optional[str] = None, as_of: Optional[float] = None,
           valid_at: Optional[float] = None, known_at: Optional[float] = None,
           token_budget: Optional[int] = Query(default=None, ge=0, le=32_768),
           retrieval_profile: str = "balanced", candidate_depth: str = "fixed",
           response_mode: str = "full",
           diagnostics: bool = False, planning: str = "off",
           mtype_limits: Optional[str] = None):
    selected_workspace = workspace if workspace is not None or repo or session_id else _default_ws()
    route = _run(service().resolve_workspace, selected_workspace, repo=repo, session_id=session_id)
    ws, repo = route["workspace"], route["repo"]
    mtypes = [mtype] if mtype else None
    try:
        parsed_limits = json.loads(mtype_limits) if mtype_limits else None
        if parsed_limits is not None and not isinstance(parsed_limits, dict):
            raise ValueError
    except (TypeError, ValueError, json.JSONDecodeError):
        raise _invalid_request() from None
    try:
        out = service().recall(
            q, workspace=ws, repo=repo, session_id=session_id, k=k, mtypes=mtypes, as_of=as_of,
            valid_at=valid_at, known_at=known_at, reinforce=False,
            token_budget=token_budget, retrieval_profile=retrieval_profile,
            candidate_depth=candidate_depth,
            response_mode=response_mode, diagnostics=diagnostics,
            planning=planning, mtype_limits=parsed_limits,
        )
    except ValidationError:
        logger.info("dashboard recall request rejected")
        raise _invalid_request() from None
    except Exception as exc:  # noqa: BLE001
        if not _is_embedder_mismatch(exc):
            if isinstance(exc, ValueError):
                logger.info("dashboard recall request rejected")
                raise _invalid_request() from None
            logger.error("dashboard recall failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=500, detail={"error": "internal server error"})
        mems = _keyword_search(
            ws, q, -1, as_of=as_of, valid_at=valid_at, known_at=known_at,
            repo=repo, session_id=session_id,
        )
        mems = _score_keyword_recall(q, mems)
        mems = _apply_keyword_mtype_limits(mems, parsed_limits, k=k)
        if response_mode == "compact":
            # Preserve the public compact-response contract even when semantic recall
            # degrades to the keyword path during an embedding migration.
            mems = [
                {
                    key: memory.get(key)
                    for key in (
                        "id", "document_id", "title", "memory_type", "scope", "pinned",
                        "score", "relative_score", "absolute_support", "arm",
                        "importance", "valid_from", "valid_to", "valid_to_recorded_at",
                        "ingested_at", "expired_at", "subject_key", "claim_kind", "provenance",
                    )
                }
                for memory in mems
            ]
        historical = valid_at is not None or known_at is not None or as_of is not None
        effective_budget = (
            token_budget if token_budget is not None else service().engine.recall_engine.token_budget
        )
        return {"query": q, "workspace": ws, "repo": repo,
                "workspace_source": route["source"], "count": len(mems), "context": "",
                "memories": mems, "mode": "keyword", "response_mode": response_mode,
                "retrieval_profile": retrieval_profile,
                "candidate_depth": candidate_depth,
                "planning": planning,
                "mtype_limits": parsed_limits or {},
                "candidate_k_requested": 50, "candidate_k_used": 0,
                "candidate_depth_reason": "keyword fallback",
                "context_revision": hashlib.sha256(
                    b'{"token_counter":"engraphis.regex.v1","packed":[],"context":""}'
                ).hexdigest(),
                "score_semantics": dict(_KEYWORD_SCORE_SEMANTICS),
                "valid_at": valid_at if valid_at is not None else as_of,
                "known_at": known_at, "historical": historical,
                "packed_sources": [],
                "usage": {"budget_tokens": effective_budget, "context_tokens": 0,
                          "source_tokens": 0, "saved_tokens": 0, "savings_ratio": 0.0,
                          "packed_count": 0, "omitted_count": len(mems),
                          "token_counter": "engraphis.regex.v1"},
                "note": "Keyword match — install sentence-transformers for semantic search."}
    payload = dict(out)
    payload.update({
        "query": q,
        "workspace": ws,
        "repo": repo,
        "workspace_source": route["source"],
        "count": out.get("count", 0),
        "context": out.get("context", ""),
        "mode": "semantic",
        "memories": [_mem(m) for m in out.get("memories", [])],
    })
    return payload


class _AnswerReq(BaseModel):
    query: str = Field(min_length=1, max_length=10_000)
    workspace: Optional[str] = None
    repo: Optional[str] = None
    session_id: Optional[str] = None
    k: int = Field(default=8, ge=1, le=50)
    max_citations: int = Field(default=5, ge=1, le=50)
    min_support: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    as_of: Optional[float] = None
    valid_at: Optional[float] = None
    known_at: Optional[float] = None
    token_budget: Optional[int] = Field(default=None, ge=0, le=32_768)
    retrieval_profile: str = "balanced"
    candidate_depth: str = "fixed"
    response_mode: str = "full"
    diagnostics: bool = False
    planning: str = "off"
    mtype_limits: Optional[dict[str, StrictInt]] = None
    jev_assisted: StrictBool = False
    allow_remote: StrictBool = False
    data_classification: Optional[str] = Field(default=None, max_length=16)
    include_retrieval_preview: StrictBool = False


@router.post("/answer")
def answer(req: _AnswerReq):
    """Return a strictly grounded answer with citations, or explicitly abstain.

    Ledger uses this route instead of presenting nearest-neighbour search results as an
    answer. The service owns support scoring, workspace isolation, reinforcement and the
    privacy-safe operation receipt; this adapter only applies the dashboard's bounded
    request model and stable error boundary.
    """
    ws = req.workspace if req.workspace is not None or req.repo or req.session_id else _default_ws()
    out = _run(
        service().grounded_recall,
        req.query,
        workspace=ws,
        repo=req.repo,
        session_id=req.session_id,
        k=req.k,
        as_of=req.as_of,
        valid_at=req.valid_at,
        known_at=req.known_at,
        token_budget=req.token_budget,
        retrieval_profile=req.retrieval_profile,
        candidate_depth=req.candidate_depth,
        response_mode=req.response_mode,
        diagnostics=req.diagnostics,
        planning=req.planning,
        mtype_limits=req.mtype_limits,
        jev_assisted=req.jev_assisted,
        allow_remote=req.allow_remote,
        data_classification=req.data_classification,
        include_retrieval_preview=req.include_retrieval_preview,
        max_citations=req.max_citations,
        min_support=req.min_support,
    )
    out["sources"] = list(out.get("citations") or [])
    if req.include_retrieval_preview:
        out.setdefault("retrieval_preview", [])
    return out


class _JevReviewReq(BaseModel):
    workspace: Optional[str] = None
    repo: Optional[str] = None
    memory_ids: list[str] = Field(default_factory=list)
    claim: str = Field(min_length=1, max_length=1_200)
    allow_remote: StrictBool = False
    data_classification: str = Field(min_length=1, max_length=16)


def _dashboard_jev_backend():
    """Resolve an injected/lazy Jev client without initiating provider traffic."""
    from engraphis.backends.jev_decision import JevDecisionBackend, select_decision_client
    from engraphis.backends.jev_transport import EngraphisCloudDecisionClient

    current_service = service()
    planner = getattr(current_service.engine.recall_engine, "query_planner", None)
    backend = getattr(planner, "decision_backend", None)
    if isinstance(backend, JevDecisionBackend) and (
        backend.client is not None or backend.offline_mode
    ):
        return backend
    selected = settings.decision_backend.strip().lower()
    if selected in {"managed", "auto"}:
        client = EngraphisCloudDecisionClient()
    elif selected == "none" and "ENGRAPHIS_DECISION_BACKEND" not in os.environ:
        client, _provider = select_decision_client(None)
    else:
        client, _provider = select_decision_client(selected)
    return JevDecisionBackend(client=client, model=settings.decision_model)


def _jev_review_projection_parts(memory: dict) -> tuple[str, str]:
    """Return bounded title and content excerpts suitable for an advisory check."""
    title = " ".join(str(memory.get("title") or "").split())[:200]
    content = str(memory.get("content") or memory.get("summary") or "")[:3_500]
    return title, content


def _jev_review_projection(memory: dict) -> str:
    title, content = _jev_review_projection_parts(memory)
    return "\n".join(part for part in (title, content) if part)


def _jev_review_remote_sensitivity_allowed(record: object) -> bool:
    """Honor both current and legacy classifications without allowing downgrades."""
    sensitivity = getattr(record, "sensitivity", "normal")
    if not isinstance(sensitivity, str) or sensitivity.strip().casefold() not in {
        "normal", "sensitive",
    }:
        return False
    metadata = getattr(record, "metadata", None)
    if metadata is None:
        return True
    if not isinstance(metadata, dict):
        return False
    legacy_sensitivity = metadata.get("sensitivity")
    if legacy_sensitivity is None:
        return True
    return (isinstance(legacy_sensitivity, str)
            and legacy_sensitivity.strip().casefold() in {"", "normal", "sensitive"})


def _advisory_payload(result) -> dict:
    payload = {"status": result.status, "confidence": result.confidence}
    if result.status == "decision":
        payload["value"] = result.value
    if result.support_probability is not None:
        payload["probability"] = result.support_probability
    if result.status == "fallback":
        payload["fallback_reason"] = result.fallback_reason or "unavailable"
    if result.status == "uncertain":
        payload["reason"] = "uncertain_result"
    return payload


@router.post("/jev/review")
def jev_review(req: _JevReviewReq):
    """Run read-only Jev evidence and pairwise contradiction checks."""
    if not 1 <= len(req.memory_ids) <= 2 or len(set(req.memory_ids)) != len(req.memory_ids):
        raise HTTPException(status_code=422, detail={
            "error": "select one or two distinct memories",
        })
    if not req.claim.strip():
        raise HTTPException(status_code=422, detail={"error": "claim is required"})
    if req.data_classification not in {"public", "internal"}:
        raise HTTPException(status_code=422, detail={
            "error": "data classification must be public or internal",
        })
    ws = req.workspace or _default_ws()
    if not ws:
        raise HTTPException(status_code=400, detail={"error": "workspace is required"})
    current_service = service()
    inspected = []
    records = []
    for memory_id in req.memory_ids:
        record = _run(
            current_service.read_memory_for_review, memory_id, workspace=ws, repo=req.repo,
        )
        inspected.append({
            "title": record.title, "content": record.content, "summary": record.summary,
        })
        records.append(record)

    blocked_secret = any(not _jev_review_remote_sensitivity_allowed(record)
                         for record in records)
    contradiction = None
    if blocked_secret:
        from engraphis.backends.jev_decision import AdvisoryDecisionResult

        support = AdvisoryDecisionResult("fallback", fallback_reason="sensitive_memory")
        if len(records) == 2:
            contradiction = AdvisoryDecisionResult("fallback", fallback_reason="sensitive_memory")
    else:
        backend = _dashboard_jev_backend()
        allow_remote = req.allow_remote is True
        evidence = "\n\n".join(
            f"SELECTED MEMORY {index + 1}:\n{_jev_review_projection(memory)}"
            for index, memory in enumerate(inspected)
        )[:7_800]
        support = backend.verify_grounded_support_result(
            req.claim[:1_200], evidence, allow_remote=allow_remote,
            data_classification=req.data_classification,
        )
        if len(records) == 2:
            first, second = inspected
            candidate = _jev_review_projection(first)[:3_700]
            existing_title, existing_content = _jev_review_projection_parts(second)
            existing = replace(records[1], title=existing_title, content=existing_content)
            contradiction = backend.classify_contradiction_result(
                candidate, existing, allow_remote=allow_remote,
                data_classification=req.data_classification,
            )

    return {
        "advisory_only": True,
        "read_only": True,
        "remote_consent_granted": req.allow_remote,
        "remote_blocked_reason": "sensitive_memory" if blocked_secret and req.allow_remote else None,
        "data_classification": req.data_classification,
        "memory_ids": list(req.memory_ids),
        "support": _advisory_payload(support),
        "contradiction": (
            _advisory_payload(contradiction) if contradiction is not None
            else {"status": "not_requested", "reason": "select_two_memories"}
        ),
    }


@router.get("/memories")
def memories(workspace: Optional[str] = None, q: Optional[str] = Query(default=None, max_length=10_000),
             limit: int = Query(default=200, ge=1, le=1_000),
             mtype: Optional[str] = Query(default=None),
             cursor: Optional[str] = Query(default=None, max_length=4096),
             repo: Optional[str] = Query(default=None),
             valid_at: Optional[float] = Query(default=None),
             known_at: Optional[float] = Query(default=None)):
    """Browse a bounded page through the canonical scope and temporal boundary."""
    from engraphis.core.browsing import BrowseCursorStale

    ws = workspace or _default_ws()
    if not ws:
        return {"workspace": "", "count": 0, "total_count": 0,
                "memories": [], "next_cursor": None}
    try:
        return _run(service().list_memories, workspace=ws, q=q or "", mtype=mtype,
                    limit=limit, cursor=cursor or "", repo=repo,
                    valid_at=valid_at, known_at=known_at)
    except BrowseCursorStale:
        raise HTTPException(status_code=409, detail={
            "error": "Memory listing changed. Restart from the first page.",
            "code": "cursor_stale",
        }) from None


class _ManagedProcessingReq(BaseModel):
    workspace: str
    enabled: StrictBool
    confirmed: StrictBool = False


@router.get("/managed-processing")
def managed_processing_get(workspace: str):
    return _run(service().managed_processing_policy, workspace)


@router.post("/managed-processing")
def managed_processing_set(req: _ManagedProcessingReq):
    """Enable only after cloud acknowledgement; disable local uploads immediately."""
    from engraphis.cloud_features import CloudFeatureClient, CloudFeatureError
    from engraphis.managed_processing import ProcessingPolicyChanged

    current_service = service()
    ws = _run(current_service._clean_ws, req.workspace)
    _run(current_service._authorize_workspace_control, ws)
    local = _run(current_service.managed_processing_policy, ws)
    if req.enabled and not req.confirmed:
        raise _invalid_request()
    if req.enabled and local["operator_disabled"]:
        raise HTTPException(status_code=403, detail={
            "error": "Managed processing is disabled by this installation's configuration.",
            "code": "processing_operator_disabled",
        })
    if not req.enabled:
        local = _run(current_service.set_managed_processing_policy, ws, enabled=False,
                     remote_sync_pending=True)
    def ensure_current_local_intent():
        current = current_service.managed_processing_policy(ws)
        if (current["revision"] != local["revision"]
                or (req.enabled and current["operator_disabled"])):
            raise ProcessingPolicyChanged(
                "Processing controls changed while Cloud was responding. Reload and retry.")

    try:
        cloud = CloudFeatureClient.from_environment(local["workspace_id"])
        # Enabling never refreshes a stale command into a new approval. Optout may
        # retry a raced remote revision, but only while this local intent is current.
        for attempt in range(3 if not req.enabled else 1):
            before = cloud.get_processing_policy(local["workspace_id"])
            remote_revision = before.get("revision")
            if (isinstance(remote_revision, bool) or not isinstance(remote_revision, int)
                    or remote_revision < 1 or not isinstance(before.get("enabled"), bool)):
                raise CloudFeatureError("Cloud processing policy was not acknowledged.", status=503)
            _run(ensure_current_local_intent)
            try:
                remote = cloud.set_processing_policy(
                    local["workspace_id"], enabled=req.enabled, confirmed=req.confirmed,
                    revision=remote_revision)
            except CloudFeatureError as exc:
                _run(ensure_current_local_intent)
                if not req.enabled and exc.status == 409 and attempt < 2:
                    continue
                raise
            break
        _run(ensure_current_local_intent)
        revision = remote.get("revision")
        if (isinstance(revision, bool) or not isinstance(revision, int)
                or revision != remote_revision + 1 or remote.get("enabled") is not req.enabled):
            raise CloudFeatureError("Cloud processing policy was not acknowledged.", status=503)
    except CloudFeatureError as exc:
        _run(ensure_current_local_intent)
        if not req.enabled:
            return {**local, "remote_sync_pending": True,
                    "notice": "Local uploads are stopped. Cloud confirmation is pending; "
                              "already submitted work may continue until Cloud responds."}
        def rejected(error=exc):
            raise error
        return _managed_call(rejected, feature="automation")
    # Do not hold a database write lock over the network call. Compare the local
    # revision atomically when applying its acknowledgement instead, so a late
    # enable cannot undo an opt-out from another tab or process.
    return _run(current_service.set_managed_processing_policy, ws, enabled=req.enabled,
                confirmed=req.confirmed, remote_revision=revision,
                expected_revision=local["revision"])


@router.get("/repos")
def repos(workspace: Optional[str] = None):
    return _run(service().list_repos, workspace=workspace or _default_ws())


class _ReviseMemoryReq(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    workspace: Optional[str] = None
    repo: Optional[str] = None
    expected_version: str = Field(min_length=1, max_length=100)
    operation_id: str = Field(min_length=1, max_length=200)
    content: Optional[str] = None
    title: Optional[str] = None
    mtype: Optional[str] = None
    importance: Optional[float] = None
    reason: str = ""
    exact_value: Optional[str] = Field(default=None, max_length=4096)
    exact_value_type: str = Field(default="literal", max_length=32)
    exact_value_span: Optional[tuple[StrictInt, StrictInt]] = None
    clear_exact_value: StrictBool = False


@router.post("/memory/revise")
def revise_memory(req: _ReviseMemoryReq):
    return _run(
        service().revise_memory, req.id, workspace=req.workspace or _default_ws(),
        repo=req.repo, expected_version=req.expected_version, operation_id=req.operation_id,
        content=req.content, title=req.title, mtype=req.mtype,
        importance=req.importance, reason=req.reason,
        exact_value=req.exact_value, exact_value_type=req.exact_value_type,
        exact_value_span=req.exact_value_span, clear_exact_value=req.clear_exact_value,
    )


@router.get("/memory/{memory_id}/history")
def memory_history(memory_id: str, workspace: Optional[str] = None,
                   repo: Optional[str] = None, limit: int = Query(50, ge=1, le=200),
                   cursor: str = "", valid_at: Optional[float] = None,
                   known_at: Optional[float] = None):
    out = _run(service().memory_history, memory_id, workspace=workspace or _default_ws(),
               repo=repo, limit=limit, cursor=cursor, valid_at=valid_at, known_at=known_at)
    return {**out, "versions": [_mem(record) for record in out["versions"]]}


@router.get("/memory/{memory_id}")
def memory_detail(memory_id: str, workspace: Optional[str] = None, repo: Optional[str] = None):
    ws = workspace or _default_ws()
    out = _run(service().inspect, memory_id, workspace=ws, repo=repo)
    mem = out.get("memory") or {}
    return {"memory": _mem(mem) if mem else None,
            "chain": [_mem(m) for m in (out.get("chain") or [])],
            "links": out.get("links") or [], "audit": out.get("audit") or []}


# ── bi-temporal: why / timeline / proactive ──────────────────────────────────
@router.get("/why")
def why(q: str = Query(..., min_length=1, max_length=10_000),
        workspace: Optional[str] = None,
        k: int = Query(default=5, ge=1, le=50)):
    ws = workspace or _require_ws()
    try:
        out = service().why(q, workspace=ws, k=k)
    except WorkspaceBindingError:
        logger.info("dashboard why request rejected by workspace binding")
        raise HTTPException(status_code=403, detail={
            "error": "workspace is not permitted by this instance's configuration",
        }) from None
    except ValidationError:
        logger.info("dashboard why request rejected")
        raise _invalid_request() from None
    except Exception as exc:  # noqa: BLE001
        if not _is_embedder_mismatch(exc):
            if isinstance(exc, ValueError):
                logger.info("dashboard why request rejected")
                raise _invalid_request() from None
            logger.error("dashboard why failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=500, detail={"error": "internal server error"})
        mems = _keyword_search(ws, q, k)
        return {"query": q, "workspace": ws, "answer": mems, "supersedes": [],
                "mode": "keyword",
                "note": "Keyword match — install sentence-transformers for semantic search."}
    return {"query": q, "workspace": ws, "mode": "semantic",
            "answer": [_mem(m) for m in out.get("answer", [])],
            "supersedes": [_mem(m) for m in out.get("supersedes", [])]}


@router.get("/timeline")
def timeline(q: str = Query(..., min_length=1, max_length=10_000),
             workspace: Optional[str] = None,
             limit: int = Query(default=20, ge=1, le=100), closed_only: bool = False):
    ws = workspace or _default_ws()
    try:
        out = service().timeline(q, workspace=ws, limit=limit, closed_only=closed_only)
    except WorkspaceBindingError:
        logger.info("dashboard timeline request rejected by workspace binding")
        raise HTTPException(status_code=403, detail={
            "error": "workspace is not permitted by this instance's configuration",
        }) from None
    except ValidationError:
        logger.info("dashboard timeline request rejected")
        raise _invalid_request() from None
    except Exception as exc:  # noqa: BLE001
        if not _is_embedder_mismatch(exc):
            if isinstance(exc, ValueError):
                logger.info("dashboard timeline request rejected")
                raise _invalid_request() from None
            logger.error("dashboard timeline failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=500, detail={"error": "internal server error"})
        mems = _keyword_search(ws, q, limit, include_invalid=True, closed_only=closed_only)
        mems.sort(key=lambda record: record["valid_from"] if record.get("valid_from") is not None
                  else record.get("ingested_at") or 0.0)
        return {"query": q, "workspace": ws, "history": mems, "mode": "keyword",
                "note": "Keyword match — install sentence-transformers for semantic search."}
    return {"query": q, "workspace": ws, "mode": "semantic",
            "history": [_mem(m) for m in out.get("history", [])]}


@router.get("/review-inbox")
def review_inbox(workspace: Optional[str] = None, repo: Optional[str] = None,
                 limit: int = Query(default=6, ge=1, le=99)):
    return _run(service().review_inbox, workspace=workspace or _default_ws(),
                repo=repo, limit=limit)


@router.get("/proactive")
def proactive(workspace: Optional[str] = None,
              k: int = Query(default=10, ge=1, le=50),
              repo: Optional[str] = Query(default=None, max_length=200)):
    """Queryless agenda. The last-session handoff is recorded per repository, so it is
    only populated when ``repo`` names one; otherwise ``handoff`` is ``null``."""
    ws = workspace or _default_ws()
    out = _run(service().recall_proactive, workspace=ws, repo=repo or None, k=k)
    mems = out.get("memories") or out.get("results") or []
    return {"workspace": ws, "memories": [_mem(m) for m in mems],
            "handoff": out.get("handoff") or out.get("last_session") or None}


class _ProactiveContextReq(BaseModel):
    workspace: Optional[str] = None
    repo: Optional[str] = None
    task: str = ""
    agent_state: str = ""
    k: StrictInt = Field(default=10, ge=1, le=50)
    synthesize: bool = False
    token_budget: Optional[StrictInt] = Field(default=None, ge=0, le=32_768)
    response_mode: str = "full"


@router.post("/proactive-context")
def proactive_context(req: _ProactiveContextReq):
    ws = req.workspace or _default_ws()
    return _run(service().proactive_context, workspace=ws, repo=req.repo,
                task=req.task, agent_state=req.agent_state, k=req.k,
                synthesize=req.synthesize, token_budget=req.token_budget,
                response_mode=req.response_mode)


class _AdaptiveContextReq(BaseModel):
    """Host-owned history routing request; intentionally not an MCP tool model."""

    query: str = Field(min_length=1, max_length=100_000)
    history: str = Field(default="", max_length=100_000)
    workspace: Optional[str] = None
    repo: Optional[str] = None
    session_id: Optional[str] = Field(default=None, max_length=200)
    mtypes: Optional[list[str]] = None
    as_of: Optional[float] = None
    valid_at: Optional[float] = None
    known_at: Optional[float] = None
    k: StrictInt = Field(default=8, ge=1, le=50)
    max_context_tokens: StrictInt = Field(default=4096, ge=0, le=32_768)
    retrieval_token_budget: Optional[StrictInt] = Field(default=None, ge=0, le=32_768)
    confidence_floor: float = Field(default=0.25, ge=0.0, le=1.0)
    retrieval_profile: str = "balanced"
    candidate_depth: str = "adaptive"
    diagnostics: bool = False
    planning: str = "off"
    mtype_limits: Optional[dict[str, StrictInt]] = None


@router.post("/adaptive-context")
def adaptive_context(req: _AdaptiveContextReq):
    """Choose bounded context for a host that already owns its conversation history."""
    ws = req.workspace or _default_ws()
    return _run(
        service().adaptive_context,
        req.query,
        req.history,
        workspace=ws,
        repo=req.repo,
        session_id=req.session_id,
        mtypes=req.mtypes,
        as_of=req.as_of,
        valid_at=req.valid_at,
        known_at=req.known_at,
        k=req.k,
        max_context_tokens=req.max_context_tokens,
        retrieval_token_budget=req.retrieval_token_budget,
        confidence_floor=req.confidence_floor,
        retrieval_profile=req.retrieval_profile,
        candidate_depth=req.candidate_depth,
        diagnostics=req.diagnostics,
        planning=req.planning,
        mtype_limits=req.mtype_limits,
    )


@router.get("/audit")
def audit(workspace: Optional[str] = None,
          limit: int = Query(default=100, ge=1, le=500)):
    ws = workspace or _require_ws()
    return _run(service().audit_log, workspace=ws, limit=limit)


@router.get("/receipts")
def receipts(workspace: Optional[str] = None,
             limit: int = Query(default=100, ge=1, le=10_000)):
    ws = workspace or _require_ws()
    return _run(service().receipt_log, workspace=ws, limit=limit)


@router.get("/context-savings")
def context_savings(
    workspace: Optional[str] = None,
    repo: Optional[str] = None,
    from_ts: Optional[float] = None,
    to_ts: Optional[float] = None,
    release_version: Optional[str] = None,
    format: Optional[str] = None,
    group_by: Optional[str] = None,
):
    ws = workspace.strip() if isinstance(workspace, str) else None
    if isinstance(ws, str) and not ws:
        raise _invalid_request()
    return _run(
        service().context_savings,
        workspace=ws,
        repo=repo,
        from_ts=from_ts,
        to_ts=to_ts,
        release_version=release_version,
        format=format,
        group_by=group_by,
    )


@router.get("/receipts/verify")
def receipts_verify(workspace: Optional[str] = None, expected_head: str = "",
                    expected_count: Optional[int] = Query(default=None, ge=0, le=10_000_000)):
    ws = workspace or _require_ws()
    return _run(
        service().verify_receipts, workspace=ws,
        expected_head=expected_head, expected_count=expected_count,
    )


@router.get("/receipts/export")
def receipts_export(workspace: Optional[str] = None):
    ws = workspace or _require_ws()
    from fastapi.responses import JSONResponse
    body = _run(service().export_receipts, workspace=ws)
    # Restrict filename to ASCII to avoid Latin-1 encoding crashes in response
    # headers when workspace names contain non-Latin-1 characters (e.g., CJK).
    safe_ws = "".join(
        c if c.isascii() and (c.isalnum() or c in "-_.") else "_"
        for c in (ws or "workspace")
    ) or "workspace"
    fname = "engraphis-receipts-%s-%s.json" % (
        safe_ws,
        time.strftime("%Y%m%d"),
    )
    return JSONResponse(body, headers={
        "Content-Disposition": 'attachment; filename="%s"' % fname,
    })


# ── governance: pin / retire / secure erase / correct ─────────────────────────
class _IdReq(BaseModel):
    id: str
    workspace: Optional[str] = None
    repo: Optional[str] = None
    reason: str = ""
    pinned: bool = True
    content: str = ""
    target_scope: str = ""
    confirmed: bool = False


@router.post("/pin")
def pin(req: _IdReq):
    ws = req.workspace or _default_ws()
    return _run(service().pin, req.id, workspace=ws, pinned=req.pinned)


@router.post("/retire")
def retire(req: _IdReq):
    ws = req.workspace or _default_ws()
    return _run(service().retire, req.id, workspace=ws, reason=req.reason)


@router.post("/forget", deprecated=True)
def forget(req: _IdReq):
    """Deprecated compatibility route; use POST /api/retire."""
    ws = req.workspace or _default_ws()
    return _run(service().forget, req.id, workspace=ws, reason=req.reason)


@router.post("/secure-erase")
def secure_erase(req: _IdReq):
    """Irreversibly erase one leaked record and its local indexed derivatives."""
    ws = req.workspace or _default_ws()
    return _run(service().secure_erase, req.id, workspace=ws, repo=req.repo,
                confirmed=req.confirmed)


class _CorrectReq(BaseModel):
    id: str
    workspace: Optional[str] = None
    repo: Optional[str] = None
    reason: str = ""
    content: str = ""
    exact_value: Optional[str] = Field(default=None, max_length=4096)
    exact_value_type: str = Field(default="literal", max_length=32)
    exact_value_span: Optional[tuple[StrictInt, StrictInt]] = None
    clear_exact_value: StrictBool = False


@router.post("/correct")
def correct(req: _CorrectReq):
    ws = req.workspace or _default_ws()
    return _run(
        service().correct, req.id, req.content, workspace=ws, repo=req.repo,
        reason=req.reason, exact_value=req.exact_value, exact_value_type=req.exact_value_type,
        exact_value_span=req.exact_value_span, clear_exact_value=req.clear_exact_value,
    )


@router.post("/promote")
def promote(req: _IdReq):
    ws = req.workspace or _default_ws()
    return _run(
        service().promote, req.id, req.target_scope, workspace=ws,
        repo=req.repo, reason=req.reason,
    )


class _MergeReq(BaseModel):
    ids: list[str]
    content: str
    workspace: Optional[str] = None
    title: Optional[str] = None
    memory_type: Optional[str] = None
    scope: Optional[str] = None
    reason: str = "merged in dashboard"


@router.post("/merge")
def merge(req: _MergeReq):
    """Merge several selected memories into one (manual N→1). The sources are retired
    into history (bi-temporally closed, never hard-deleted) and the new memory
    supersedes them — the multi-input sibling of /correct. Validation, workspace
    authorization, and the safety inheritance rules all live in MemoryService.merge."""
    ws = req.workspace or _default_ws()
    return _run(
        service().merge, req.ids, req.content, workspace=ws, title=req.title,
        mtype=req.memory_type, scope=req.scope, reason=req.reason,
    )


# ── agent connect (Team) ───────────────────────────────────────────────────────
# This is the single-user local agent write path. The optional deployment token is
# enforced by dashboard_app; hosted members, roles, seats, and remote agents live in Cloud.
class _RememberReq(BaseModel):
    content: str
    workspace: Optional[str] = None
    repo: Optional[str] = None
    session_id: Optional[str] = None
    mtype: str = "semantic"
    scope: Optional[str] = None
    title: str = ""
    importance: float = 0.0
    keywords: Optional[list] = None
    metadata: Optional[dict] = None
    source: str = "agent"
    trusted: bool = True
    dedupe: bool = True
    retention_class: Optional[str] = None
    retention_reason: str = ""
    valid_from: Optional[float] = None
    subject_key: str = ""
    claim_kind: str = ""


def _request_is_loopback(request: Request) -> bool:
    """Attest a direct local request without trusting proxy-rewritten peers.

    A reverse proxy commonly has a loopback socket peer.  Forwarded requests must not
    inherit local-agent approval authority merely because that proxy is local.
    """
    return is_local_request(request)


@router.post("/remember")
def remember(req: _RememberReq, request: Request):
    return _run(service().remember, req.content, workspace=req.workspace,
                repo=req.repo, session_id=req.session_id,
                mtype=req.mtype, scope=req.scope, title=req.title,
                importance=req.importance, keywords=req.keywords, metadata=req.metadata,
                # This authenticated local API is the customer node's normal write
                # surface. Callers can explicitly mark imported/external material
                # untrusted; that path remains quarantined and ineligible for
                # grounded answers without disabling ordinary local memory writes.
                source=req.source, trusted=req.trusted, resolve_conflicts=req.dedupe,
                retention_class=req.retention_class,
                retention_reason=req.retention_reason,
                valid_from=req.valid_from,
                subject_key=req.subject_key, claim_kind=req.claim_kind,
                _local_agent_operator=(
                    _request_is_loopback(request)
                    and req.source.strip().casefold() == "agent"
                    and req.trusted
                ),
                _ingress="http")


class _IntentRememberReq(BaseModel):
    text: str
    workspace: Optional[str] = None
    repo: Optional[str] = None
    session_id: Optional[str] = None
    title: str = ""
    mtype: str = "semantic"
    scope: Optional[str] = None
    importance: float = 0.0
    metadata: Optional[dict] = None
    retention_class: Optional[str] = None
    retention_reason: str = ""
    valid_from: Optional[float] = None
    subject_key: str = ""
    claim_kind: str = ""


@router.post("/intent/remember")
def intent_remember(req: _IntentRememberReq, request: Request):
    # The local open core accepts its own writes. Hosted remote-agent authorization is a
    # separate server-side Team boundary and is not implemented in this package.
    return _run(
        service().intent_remember, req.text, workspace=req.workspace, repo=req.repo,
        session_id=req.session_id,
        title=req.title, mtype=req.mtype, scope=req.scope, importance=req.importance,
        metadata=req.metadata, retention_class=req.retention_class,
        retention_reason=req.retention_reason,
        valid_from=req.valid_from,
        subject_key=req.subject_key, claim_kind=req.claim_kind,
        _local_agent_operator=_request_is_loopback(request),
        _ingress="http",
    )


class _IntentLinkReq(BaseModel):
    source_id: str
    target_id: str
    workspace: str
    repo: Optional[str] = None
    relation: str = "related"
    layer: Optional[str] = None
    reason: str = ""


@router.post("/intent/link")
def intent_link(req: _IntentLinkReq):
    # Local link creation has no client-side commercial gate.
    return _run(
        service().intent_link, req.source_id, req.target_id, workspace=req.workspace,
        repo=req.repo, relation=req.relation, layer=req.layer, reason=req.reason,
    )


class _IntentRecallReq(BaseModel):
    query: str
    intent: str = "recall"
    workspace: Optional[str] = None
    repo: Optional[str] = None
    session_id: Optional[str] = None
    mtypes: Optional[list] = None
    k: int = 8
    as_of: Optional[float] = None
    valid_at: Optional[float] = None
    known_at: Optional[float] = None
    token_budget: Optional[int] = Field(default=None, ge=0, le=32_768)
    retrieval_profile: str = "balanced"
    candidate_depth: str = "fixed"
    response_mode: str = "compact"
    diagnostics: bool = False
    planning: str = "off"
    mtype_limits: Optional[dict[str, StrictInt]] = None


@router.post("/intent/recall")
def intent_recall(req: _IntentRecallReq):
    ws = req.workspace if req.workspace is not None or req.repo or req.session_id else _default_ws()
    return _run(
        service().intent_recall, req.query, intent=req.intent,
        workspace=ws, repo=req.repo, session_id=req.session_id,
        mtypes=req.mtypes, k=req.k, as_of=req.as_of,
        valid_at=req.valid_at, known_at=req.known_at,
        token_budget=req.token_budget, retrieval_profile=req.retrieval_profile,
        candidate_depth=req.candidate_depth,
        response_mode=req.response_mode, diagnostics=req.diagnostics,
        planning=req.planning, mtype_limits=req.mtype_limits,
    )


# ── consolidate ───────────────────────────────────────────────────────────────
class _ConsolidateReq(BaseModel):
    workspace: Optional[str] = None
    dry_run: bool = True
    infer: bool = False
    structured: bool = False


@router.post("/consolidate")
def consolidate(req: _ConsolidateReq):
    if req.infer:
        raise HTTPException(status_code=501, detail={
            "error": "Dream inference is available through Engraphis Cloud managed compute.",
            "cloud_only": True,
            "feature": "automation",
            "upgrade_url": licensing.upgrade_url(),
        })
    ws = req.workspace or _default_ws()
    return _run(service().consolidate, workspace=ws, dry_run=req.dry_run, infer=req.infer,
                structured=req.structured)


# ── analytics (Pro) ───────────────────────────────────────────────────────────
@router.get("/analytics/portfolio")
def analytics_portfolio():
    """Portfolio computation moved to the hosted analytics surface."""
    raise HTTPException(status_code=501, detail={
        "error": "Portfolio analytics are available in the Engraphis Cloud dashboard.",
        "managed_cloud": True,
    })


@router.get("/analytics")
def analytics(workspace: Optional[str] = None):
    """Submit a consented, bounded workspace snapshot to hosted analytics."""
    from engraphis.cloud_features import run_managed_job

    ws = workspace or _require_ws()
    envelope = _managed_call(run_managed_job, service(), ws, "analytics",
                             feature="analytics")
    result = envelope.get("result", envelope)
    if isinstance(result, dict) and isinstance(envelope, dict):
        if "state" in envelope and "state" not in result:
            result["state"] = envelope["state"]
    return result


@router.get("/analytics/job-result")
def analytics_job_result(job_id: str, workspace: Optional[str] = None):
    """Check the exact submitted Analytics job without another snapshot or run."""
    from engraphis.cloud_features import get_analytics_job_result

    ws = workspace or _require_ws()
    return _managed_call(get_analytics_job_result, service(), ws, job_id,
                         feature="analytics")


@router.get("/analytics/export")
def analytics_export(workspace: Optional[str] = None):
    """Not implemented here; use the same analytics data as JSON instead."""
    raise HTTPException(status_code=501, detail={
        "error": "This build does not generate analytics report files. Use GET /analytics "
                 "for the same data as JSON.",
        "implemented": False,
        "alternative": "/analytics",
    })


@router.get("/analytics/health")
def analytics_health(workspace: Optional[str] = None):
    """Local memory health: decay distribution, orphan count, conflict frequency.

    Unlike the hosted ``/analytics`` endpoint, this runs entirely on the local
    database and is available on every plan. The dashboard's Memory Health
    panel renders these metrics as a histogram and trend indicators.
    """
    ws = workspace or _require_ws()
    return _run(service().memory_health, workspace=ws)


@router.get("/ready")
def ready():
    """Readiness (vs. /health liveness): the service builds — initializing the embedder
    backend — and the DB answers a trivial SELECT. 503 until both hold. Public probe."""
    from engraphis import __version__
    checks = {"db": False, "embedder": False}
    try:
        s = service()
        s.store.conn.execute("SELECT 1").fetchone()
        checks["db"] = True
        checks["embedder"] = getattr(s.engine, "embedder", None) is not None
    except Exception:  # noqa: BLE001
        pass
    is_ready = all(checks.values())
    from fastapi.responses import JSONResponse
    return JSONResponse({"ready": is_ready, "checks": checks, "version": __version__},
                        status_code=200 if is_ready else 503)


# ── workspace export (local, free) ────────────────────────────────────────────
@router.get("/export")
def export(workspace: Optional[str] = None, signed: bool = False,
           canonical: bool = False):
    """Portable v2 workspace dump, including temporal graph/code evidence and receipts.

    This is the free local data-portability path. ``signed=true`` was never
    implemented, so it must not claim availability in Engraphis Cloud either.
    """
    if signed:
        raise HTTPException(status_code=501, detail={
            "error": "Signed compliance exports are not implemented. Omit signed=true for "
                     "the unsigned workspace export, which contains the same data.",
            "implemented": False,
            "alternative": "/export",
        })
    ws = workspace or _default_ws()
    return _run(
        service().export_workspace,
        workspace=ws,
        recovery=True,
        canonical=canonical,
    )


# ── automated maintenance (Pro) ───────────────────────────────────────────────
class _AutomationReq(BaseModel):
    model_config = {"extra": "forbid"}
    enabled: Optional[bool] = None
    cadence_hours: Optional[int] = Field(None, ge=1, le=720)
    workspaces: Optional[list] = None
    dream: Optional[bool] = None
    dream_enabled: Optional[bool] = None
    dream_min_new: Optional[int] = Field(None, ge=2, le=10000)
    dream_idle_minutes: Optional[int] = Field(None, ge=0, le=10080)
    infer: Optional[bool] = None


def _automation_policy_value(policy: dict, field: str, default):
    value = policy.get(field)
    return default if value is None else value


@router.get("/automation")
def automation_get(workspace: Optional[str] = None):
    """Read the cloud-authoritative managed-maintenance policy without mutating it."""
    from engraphis.cloud_features import CloudFeatureClient

    ws = _require_ws(workspace)
    workspace_id = service()._lookup_workspace(ws)
    if not workspace_id:
        raise HTTPException(status_code=404, detail={
            "error": "The selected workspace does not exist.",
            "managed_cloud": True,
        })
    cloud = _managed_call(CloudFeatureClient.from_environment, workspace_id,
                          feature="automation")
    policy = _managed_call(cloud.get_policy, workspace_id, feature="automation")
    try:
        unconfigured = int(policy.get("version", -1)) == 0
    except (AttributeError, TypeError, ValueError, OverflowError):
        unconfigured = False
    recent = _managed_call(cloud.list_jobs, workspace_id, limit=10,
                           feature="automation")
    recent_jobs = recent.get("jobs") if isinstance(recent, dict) else []
    if not isinstance(recent_jobs, list):
        recent_jobs = []
    last_job = recent_jobs[0] if recent_jobs and isinstance(recent_jobs[0], dict) else {}
    return {
        "enabled": bool(_automation_policy_value(policy, "enabled", False)),
        "cadence_minutes": int(_automation_policy_value(policy, "cadence_minutes", 1440)),
        "cadence_hours": max(1, int(_automation_policy_value(policy, "cadence_minutes", 1440)) // 60),
        "workspaces": [ws],
        "dream": bool(_automation_policy_value(policy, "dream_enabled", True)),
        "dream_min_new": int(_automation_policy_value(policy, "dream_min_new", 25)),
        "dream_idle_minutes": int(_automation_policy_value(policy, "dream_idle_minutes", 15)),
        "infer": bool(_automation_policy_value(policy, "infer", False)),
        "last_run": last_job.get("updated_at") or last_job.get("created_at"),
        "recent_jobs": recent_jobs,
        "next_run_at": policy.get("next_run_at"),
        "version": policy.get("version", 0),
        "bootstrap_required": unconfigured,
    }


@router.post("/automation/bootstrap")
def automation_bootstrap(workspace: Optional[str] = None):
    """Explicitly provision a new workspace's hosted snapshot and default policy."""
    from engraphis.cloud_features import (
        CloudFeatureClient,
        automation_bootstrap_phase,
        build_managed_snapshot,
        save_automation_bootstrap_phase,
    )

    ws = _require_ws(workspace)
    bootstrap_workspace_id = service()._lookup_workspace(ws)
    if not bootstrap_workspace_id:
        raise HTTPException(status_code=404, detail={
            "error": "The selected workspace does not exist.",
            "managed_cloud": True,
        })
    cloud = _managed_call(CloudFeatureClient.from_environment, bootstrap_workspace_id,
                          feature="automation")
    default_policy = {
        "enabled": True,
        "cadence_minutes": 1440,
        "dream_enabled": True,
        "dream_min_new": 25,
        "dream_idle_minutes": 15,
        "infer": False,
    }
    with _automation_bootstrap_lock(cloud.organization_id, bootstrap_workspace_id):
        policy = _managed_call(cloud.get_policy, bootstrap_workspace_id,
                               feature="automation")
        try:
            unconfigured = int(policy.get("version", -1)) == 0
        except (AttributeError, TypeError, ValueError, OverflowError):
            unconfigured = False
        if unconfigured:
            phase = automation_bootstrap_phase(
                service(), cloud.organization_id, bootstrap_workspace_id
            )
            if phase != "policy_saved":
                if phase != "snapshot_uploaded":
                    workspace_id, snapshot = _managed_call(
                        build_managed_snapshot, service(), ws, feature="automation"
                    )
                    receipt = _managed_call(
                        cloud.upload_snapshot, workspace_id, snapshot,
                        feature="automation",
                    )
                    generation = (
                        receipt.get("generation", snapshot["generation"])
                        if isinstance(receipt, dict)
                        else snapshot["generation"]
                    )
                    save_automation_bootstrap_phase(
                        service(),
                        cloud.organization_id,
                        bootstrap_workspace_id,
                        "snapshot_uploaded",
                        generation=int(generation),
                    )
                _managed_call(cloud.save_policy, bootstrap_workspace_id, default_policy,
                              feature="automation")
                save_automation_bootstrap_phase(
                    service(),
                    cloud.organization_id,
                    bootstrap_workspace_id,
                    "policy_saved",
                )
    return automation_get(workspace=ws)


@router.post("/automation")
def automation_set(req: _AutomationReq, workspace: Optional[str] = None):
    """Persist scheduling only in the private cloud data store."""
    if req.infer is True:
        raise HTTPException(status_code=422, detail={
            "error": "Hosted relationship inference is not available.",
            "code": "inference_unavailable",
        })
    from engraphis.cloud_features import CloudFeatureClient, build_managed_snapshot

    ws = _require_ws(workspace)
    workspace_id = service()._lookup_workspace(ws)
    if not workspace_id:
        raise HTTPException(status_code=404, detail={
            "error": "The selected workspace does not exist.",
            "managed_cloud": True,
        })
    cloud = _managed_call(CloudFeatureClient.from_environment, workspace_id,
                          feature="automation")
    current = _managed_call(cloud.get_policy, workspace_id, feature="automation")
    cadence_minutes = (
        req.cadence_hours * 60 if req.cadence_hours is not None
        else int(_automation_policy_value(current, "cadence_minutes", 1440))
    )
    enabled = req.enabled if req.enabled is not None else bool(
        _automation_policy_value(current, "enabled", False)
    )
    policy = {
        "enabled": enabled,
        "cadence_minutes": cadence_minutes,
        "dream_enabled": (
            req.dream_enabled
            if req.dream_enabled is not None
            else req.dream
            if req.dream is not None
            else bool(_automation_policy_value(current, "dream_enabled", True))
        ),
        "dream_min_new": req.dream_min_new if req.dream_min_new is not None
        else int(_automation_policy_value(current, "dream_min_new", 25)),
        "dream_idle_minutes": req.dream_idle_minutes if req.dream_idle_minutes is not None
        else int(_automation_policy_value(current, "dream_idle_minutes", 15)),
        "infer": False,
    }
    if enabled:
        # Upload only when managed processing is actually enabled. Merely viewing or
        # disabling a cloud policy must never transfer memory content.
        workspace_id, snapshot = _managed_call(build_managed_snapshot, service(), ws,
                                               feature="automation")
        _managed_call(cloud.upload_snapshot, workspace_id, snapshot,
                      feature="automation")
    saved = _managed_call(cloud.save_policy, workspace_id, policy,
                          feature="automation")
    return {
        **policy,
        **saved,
        "cadence_hours": max(1, policy["cadence_minutes"] // 60),
        "dream": policy["dream_enabled"],
    }


class _MaintenanceReq(BaseModel):
    dry_run: bool = True


@router.post("/maintenance/run")
def maintenance_run(req: _MaintenanceReq, workspace: Optional[str] = None):
    """Submit consolidation to managed compute; results remain generation-bound."""
    from engraphis.cloud_features import run_managed_job

    ws = _require_ws(workspace)
    envelope = _managed_call(run_managed_job, service(), ws, "consolidate",
                             feature="automation")
    result = envelope.get("result", envelope)
    return {
        "dry_run": True,
        "cloud_managed": True,
        "requested_apply": not req.dry_run,
        "workspaces": [ws],
        "runs": [{"workspace": ws, "consolidate": result}],
    }


# ── knowledge graph (entities + relations, scoped to a workspace) ──────────────
@router.get("/graph")
def graph(workspace: Optional[str] = None,
          limit: int = Query(default=2_000, ge=1, le=5_000),
          layers: Optional[str] = None, include_code: bool = False,
          repo: Optional[str] = None, full: bool = False,
          connected_only: bool = False,
          as_of: Optional[float] = None,
          valid_at: Optional[float] = None,
          known_at: Optional[float] = None):
    """Entity-relation network for a workspace — vis-network-ready nodes/edges
    plus type counts, top-connected, and connectivity stats.

    Delegates to :meth:`MemoryService.graph` (engraphis/service.py), which is
    also what the Inspector UI's ``/api/graph`` calls — one implementation, so
    the two UIs render identical graphs and share the same workspace-binding
    isolation guard. Previously this read the DB file directly with its own
    sqlite connection, which bypassed that guard entirely; routing through the
    service closes that gap.
    """
    ws = workspace or _default_ws()
    selected = _graph_csv(layers)
    return _run(
        service().graph, workspace=ws, limit=limit, layers=selected,
        include_code=include_code, repo=repo, backfill=False, full=full,
        connected_only=connected_only,
        as_of=as_of, valid_at=valid_at, known_at=known_at,
    )


def _graph_csv(value: Optional[str]) -> Optional[list[str]]:
    if value is None:
        return None
    items = list(dict.fromkeys(item.strip() for item in value.split(",") if item.strip()))
    if len(items) > 64 or any(len(item) > 200 for item in items):
        raise HTTPException(
            status_code=422,
            detail={"error": "graph filters allow at most 64 values of 200 characters"},
        )
    return items


@router.get("/graph/scene")
def graph_scene(workspace: Optional[str] = None, level: str = "overview",
                presentation: str = Query(default="quality", max_length=16),
                center_id: Optional[str] = None, system_id: Optional[str] = None,
                seeds: Optional[str] = None, repo: Optional[str] = None,
                layers: Optional[str] = None, relations: Optional[str] = None,
                entity_types: Optional[str] = None,
                memory_types: Optional[str] = None,
                as_of: Optional[float] = None,
                valid_at: Optional[float] = None,
                known_at: Optional[float] = None,
                time_from: Optional[float] = None,
                time_to: Optional[float] = None,
                depth: int = Query(default=1, ge=0, le=2),
                min_support: int = Query(default=1, ge=0, le=1_000_000),
                min_confidence: float = Query(default=0.0, ge=0.0, le=1.0),
                include_code: bool = False, code_overlay: Optional[bool] = None,
                connected_only: bool = False,
                include_history: bool = False,
                include_memory_nodes: bool = True,
                include_weak_co_occurs: Optional[bool] = None,
                include_weak_cooccurrence: Optional[bool] = None,
                node_limit: Optional[int] = Query(default=None, ge=1, le=1500),
                edge_limit: Optional[int] = Query(default=None, ge=0, le=3000)):
    """Complete or focused evidence-backed graph scene with deterministic identity."""
    ws = workspace or _require_ws()
    # ``full`` was the public Ledger value before graph scenes split the focused
    # ``overview`` response from the canonical ``complete`` projection. Keep the alias
    # at the HTTP boundary so a browser with a stale graph asset cannot turn a valid full
    # graph request into the generic 400 "invalid request" response. Legacy full scenes
    # excluded memory nodes; preserve that bounded projection even if the stale client omitted
    # the newer ``include_memory_nodes=false`` flag. A repository-scoped code overlay may still
    # add symbols within the same final-node ceiling. Ignore stale overview caps as well:
    # complete scenes enforce their own safety ceiling and must not be sampled.
    legacy_full = level.strip().lower() == "full"
    presentation_value = presentation.strip().lower()
    if presentation_value not in {"quality", "all"}:
        raise HTTPException(status_code=400, detail={
            "error": "presentation must be quality or all",
            "recommended_action": "choose the High quality or All nodes · LOD profile",
        })
    all_presentation = presentation_value == "all"
    scene_level = "complete" if legacy_full or all_presentation else level
    if legacy_full or all_presentation:
        include_memory_nodes = False
        node_limit = None
        edge_limit = None
    weak_cooccurrence = (
        include_weak_cooccurrence
        if include_weak_cooccurrence is not None else
        include_weak_co_occurs
        if include_weak_co_occurs is not None else
        scene_level.strip().lower() == "complete"
    )
    code_enabled = include_code if code_overlay is None else code_overlay
    if scene_level.strip().lower() == "complete" and (node_limit is not None or edge_limit is not None):
        # This is route-owned, parameter-only validation.  It keeps the precise dashboard
        # guidance without ever serializing a service exception.
        raise HTTPException(status_code=400, detail={
            "error": "complete scenes do not accept node_limit or edge_limit; "
                     "use graph filters instead of silently truncating the chart",
        })
    graph_kwargs = {
        "workspace": ws, "level": scene_level,
        "presentation": "all" if all_presentation else "quality",
        "center_id": center_id, "system_id": system_id, "seeds": _graph_csv(seeds),
        "repo": repo, "layers": _graph_csv(layers), "relations": _graph_csv(relations),
        "entity_types": _graph_csv(entity_types), "memory_types": _graph_csv(memory_types),
        "as_of": as_of, "valid_at": valid_at, "known_at": known_at,
        "time_from": time_from, "time_to": time_to, "depth": depth,
        "min_support": min_support, "min_confidence": min_confidence,
        "include_weak_cooccurrence": weak_cooccurrence,
        "include_code": code_enabled, "connected_only": connected_only,
        "include_history": include_history, "include_memory_nodes": include_memory_nodes,
        "node_limit": node_limit, "edge_limit": edge_limit,
    }

    def run_scene():
        def without_code_overlay(reason: str):
            fallback_kwargs = {**graph_kwargs, "include_code": False}
            scene = service().graph_scene(**fallback_kwargs)
            meta = scene.get("meta")
            if isinstance(meta, dict):
                meta["degraded"] = True
                meta["degraded_reason"] = reason
                meta["requested_include_code"] = True
                meta["include_code"] = False
            return scene

        try:
            return service().graph_scene(**graph_kwargs)
        except ValidationError as exc:
            # Code overlay is optional evidence. A broad workspace can exceed the bounded
            # code candidate budget, and older Ledger clients may request it without the
            # repository filter that makes the query safe. Keep the entity graph usable and
            # make the degraded state explicit instead of turning the whole scene into the
            # generic 400 "invalid request" response.
            if not (code_enabled and not repo and "code overlay" in str(exc).lower()
                    and "filter" in str(exc).lower() and "repository" in str(exc).lower()):
                raise
            return without_code_overlay("code_overlay_requires_repository_filter")
        except Exception as exc:  # noqa: BLE001 - optional overlay must not break the graph
            if not code_enabled:
                raise
            logger.error(
                "graph code overlay failed; serving the entity graph (%s)",
                type(exc).__name__,
            )
            return without_code_overlay("code_overlay_failed")

    # Scenes already contain JSON primitives. Avoid FastAPI's recursive generic
    # encoder walking every node/edge before Starlette serializes them again.
    from fastapi.responses import JSONResponse
    return JSONResponse(_run(run_scene))


@router.get("/graph/suggest")
def graph_suggest(q: str = "", query: Optional[str] = None,
                  workspace: Optional[str] = None,
                  repo: Optional[str] = None,
                  memory_types: Optional[str] = None,
                  as_of: Optional[float] = None,
                  valid_at: Optional[float] = None,
                  known_at: Optional[float] = None,
                  time_from: Optional[float] = None,
                  time_to: Optional[float] = None,
                  include_weak_cooccurrence: bool = False,
                  limit: int = Query(default=8, ge=1, le=25)):
    ws = workspace or _require_ws()
    return _run(
        service().graph_suggest, query if query is not None else q,
        workspace=ws, repo=repo, memory_types=_graph_csv(memory_types),
        as_of=as_of, valid_at=valid_at, known_at=known_at,
        time_from=time_from, time_to=time_to,
        include_weak_cooccurrence=include_weak_cooccurrence, limit=limit,
    )


@router.get("/graph/entities/{canonical_id}")
def graph_entity(canonical_id: str, workspace: Optional[str] = None,
                 repo: Optional[str] = None,
                 memory_types: Optional[str] = None,
                 as_of: Optional[float] = None,
                 valid_at: Optional[float] = None,
                 known_at: Optional[float] = None,
                 time_from: Optional[float] = None,
                 time_to: Optional[float] = None,
                 include_weak_cooccurrence: bool = True):
    ws = workspace or _require_ws()
    return _run(
        service().graph_entity, canonical_id, workspace=ws, repo=repo,
        memory_types=_graph_csv(memory_types), as_of=as_of,
        valid_at=valid_at, known_at=known_at,
        time_from=time_from, time_to=time_to,
        include_weak_cooccurrence=include_weak_cooccurrence,
    )


@router.get("/graph/entities/{canonical_id}/memories")
def graph_entity_memories(canonical_id: str, workspace: Optional[str] = None,
                          repo: Optional[str] = None,
                          as_of: Optional[float] = None,
                          valid_at: Optional[float] = None,
                          known_at: Optional[float] = None,
                          member_id: Optional[str] = None,
                          include_history: bool = False):
    """Bounded evidence cards for one graph node, without rebuilding the full inspector."""
    ws = workspace or _require_ws()
    return _run(
        service().graph_entity_evidence, canonical_id, workspace=ws,
        repo=repo,
        as_of=as_of, valid_at=valid_at, known_at=known_at,
        member_id=member_id, include_history=include_history,
    )


@router.get("/graph/path")
def graph_path(source: str, target: str, workspace: Optional[str] = None,
               repo: Optional[str] = None, as_of: Optional[float] = None,
               valid_at: Optional[float] = None,
               known_at: Optional[float] = None,
               memory_types: Optional[str] = None,
               time_from: Optional[float] = None,
               time_to: Optional[float] = None,
               max_hops: int = Query(default=8, ge=1, le=8),
               max_visits: int = Query(default=10_000, ge=1, le=50_000),
               include_weak_cooccurrence: bool = False):
    ws = workspace or _require_ws()
    return _run(
        service().graph_path, source, target, workspace=ws, repo=repo,
        as_of=as_of, valid_at=valid_at, known_at=known_at,
        memory_types=_graph_csv(memory_types),
        time_from=time_from, time_to=time_to,
        max_hops=max_hops, max_visits=max_visits,
        include_weak_cooccurrence=include_weak_cooccurrence,
    )


class _GraphIndexReq(BaseModel):
    workspace: str
    repo: Optional[str] = None
    dry_run: bool = True
    extractor: str = Field(default="regex", pattern=r"^regex$")


class _GraphIndexCancelReq(BaseModel):
    workspace: str


@router.get("/graph/index/status")
def graph_index_status(workspace: Optional[str] = None):
    """Current generation and latest explicit graph-index job for a workspace."""
    return _run(service().graph_index_status, workspace=workspace or _require_ws())


@router.post("/graph/index/jobs")
def graph_index_start(req: _GraphIndexReq):
    """Start an idempotent, persisted graph-index job (dry-run by default)."""
    return _run(
        service().start_graph_index_job,
        workspace=req.workspace,
        repo=req.repo,
        dry_run=req.dry_run,
        extractor=req.extractor,
    )


@router.get("/graph/index/jobs/{job_id}")
def graph_index_job(job_id: str, workspace: Optional[str] = None):
    return _run(
        service().graph_index_job, job_id, workspace=workspace or _require_ws()
    )


@router.post("/graph/index/jobs/{job_id}/cancel")
def graph_index_cancel(job_id: str, req: _GraphIndexCancelReq):
    return _run(
        service().cancel_graph_index_job, job_id, workspace=req.workspace
    )


# ── spec / prompt crawl (studio.prompt style) ──────────────────────────────
class _SpecCrawlReq(BaseModel):
    text: Optional[str] = Field(default=None, max_length=64_000)
    workspace: Optional[str] = None
    repo: Optional[str] = None
    session_id: Optional[str] = None
    source_id: None = None
    crawl_procedural: StrictBool = False
    trace_claims: StrictBool = True
    include_trace: StrictBool = True


@router.post("/spec/crawl")
def spec_crawl(req: _SpecCrawlReq):
    """Crawl a spec or prompt, returning radar coverage, word kinds, links, flags, and replay trace."""
    ws = req.workspace if req.workspace is not None or req.repo or req.session_id else _default_ws()
    return _run(
        service().spec_crawl,
        req.text,
        workspace=ws,
        repo=req.repo,
        session_id=req.session_id,
        crawl_procedural=req.crawl_procedural,
        trace_claims=req.trace_claims,
        include_trace=req.include_trace,
    )


class _SpecCrawlAnswerReq(BaseModel):
    flag: dict
    answer: str = Field(min_length=1, max_length=10_000)
    spec_text: str = Field(min_length=1, max_length=64_000)
    workspace: Optional[str] = None
    repo: Optional[str] = None
    session_id: Optional[str] = None
    save_as_memory: StrictBool = False


@router.post("/spec/crawl/answer")
def spec_crawl_answer(req: _SpecCrawlAnswerReq):
    """Apply a human clarification to an ambiguous spec flag and optionally record it as procedural memory."""
    ws = req.workspace if req.workspace is not None or req.repo or req.session_id else _default_ws()
    return _run(
        service().spec_crawl_answer,
        req.flag,
        req.answer,
        spec_text=req.spec_text,
        workspace=ws,
        repo=req.repo,
        session_id=req.session_id,
        save_as_memory=req.save_as_memory,
    )


class _SpecCrawlMemoriesReq(BaseModel):
    workspace: Optional[str] = None
    repo: Optional[str] = None
    session_id: Optional[str] = None
    memory_ids: Optional[list[str]] = Field(default=None, max_length=150)
    mtypes: Optional[list[str]] = Field(default=None, max_length=4)
    include_trace: StrictBool = True


@router.post("/spec/crawl/memories")
def spec_crawl_memories(req: _SpecCrawlMemoriesReq):
    """Analyze multiple live memory nodes for contradictions, orphans, policy gaps, and cluster health."""
    ws = req.workspace if req.workspace is not None or req.repo or req.session_id else _default_ws()
    return _run(
        service().spec_crawl_memories,
        workspace=ws,
        repo=req.repo,
        session_id=req.session_id,
        memory_ids=req.memory_ids,
        mtypes=req.mtypes,
        include_trace=req.include_trace,
    )


class _SpecCrawlResolveReq(BaseModel):
    action: str = Field(min_length=1, max_length=64)
    node_a: str = Field(min_length=1, max_length=256)
    node_b: str = Field(min_length=1, max_length=256)
    workspace: Optional[str] = None
    repo: Optional[str] = None
    session_id: Optional[str] = None
    confirmed: StrictBool = False


@router.post("/spec/crawl/memories/resolve")
def spec_crawl_resolve(req: _SpecCrawlResolveReq):
    """Execute remediation on memory cluster audit: supersede older conflicting node or link orphan."""
    ws = req.workspace if req.workspace is not None or req.repo or req.session_id else _default_ws()
    return _run(
        service().spec_crawl_resolve,
        action=req.action,
        node_a=req.node_a,
        node_b=req.node_b,
        workspace=ws,
        repo=req.repo,
        session_id=req.session_id,
        confirmed=req.confirmed,
    )



class _CodeIndexReq(BaseModel):
    workspace: str
    repo: str
    root_path: str
    languages: Optional[list] = None


def _http_code_index_path(root_path: str) -> str:
    """Resolve an HTTP indexing target beneath the single operator-owned root.

    The HTTP API is a remote trust boundary, unlike direct local MCP and CLI use.
    Keep its root independent from the broader engine allow-list and pass only the
    checked, canonical path to the service layer.
    """
    configured_root = os.environ.get("ENGRAPHIS_HTTP_INDEX_ROOT", "").strip()
    if not configured_root:
        configured_roots = os.environ.get("ENGRAPHIS_INDEX_ROOTS", "").split(os.pathsep)
        configured_root = next((value.strip() for value in configured_roots if value.strip()), "")
    if configured_root and not os.path.isabs(configured_root):
        raise _HttpCodeIndexConfigurationError("HTTP code index root must be configured absolutely")

    base = os.path.normcase(os.path.realpath(configured_root or os.getcwd()))
    if remote_or_device_path(root_path):
        raise ValidationError("code index root is outside the HTTP index root")
    candidate = os.path.normcase(os.path.realpath(os.path.join(base, root_path)))

    # Keep a separator on both values so /operator/root-copy cannot pass as a
    # child of /operator/root. The root itself remains an allowed target.
    base_prefix = base.rstrip(os.sep) + os.sep
    candidate_with_sep = candidate.rstrip(os.sep) + os.sep
    if not candidate_with_sep.startswith(base_prefix):
        raise ValidationError("code index root is outside the HTTP index root")
    return candidate_with_sep


@router.post("/code/index")
def code_index(req: _CodeIndexReq):
    try:
        root_path = _http_code_index_path(req.root_path)
    except _HttpCodeIndexConfigurationError:
        raise _http_index_configuration_error() from None
    except (ValidationError, ValueError):
        raise _invalid_request() from None
    return _run(
        service().index_repo, workspace=req.workspace, repo=req.repo,
        root_path=root_path, languages=req.languages,
    )


@router.get("/code/search")
def code_search(query: str = Query(..., min_length=1, max_length=100_000),
                workspace: str = Query(..., min_length=1, max_length=200),
                repo: str = Query(..., min_length=1, max_length=200),
                limit: int = Query(default=20, ge=1, le=1_000),
                as_of: Optional[float] = None,
                valid_at: Optional[float] = None,
                known_at: Optional[float] = None):
    return _run(
        service().search_code, query, workspace=workspace, repo=repo, limit=limit,
        as_of=as_of, valid_at=valid_at, known_at=known_at,
    )


class _CodePathReq(BaseModel):
    workspace: str
    repo: str
    source: str
    target: str
    max_depth: int = Field(default=8, ge=1, le=32)
    capacity: int = Field(
        default=DEFAULT_CODE_QUERY_CAPACITY, ge=1, le=MAX_CODE_QUERY_CAPACITY
    )
    as_of: Optional[float] = None
    valid_at: Optional[float] = None
    known_at: Optional[float] = None


@router.post("/code/path")
def code_path(req: _CodePathReq):
    return _run(
        service().code_path, req.source, req.target, workspace=req.workspace,
        repo=req.repo, max_depth=req.max_depth, capacity=req.capacity,
        as_of=req.as_of, valid_at=req.valid_at, known_at=req.known_at,
    )


class _CodeImpactReq(BaseModel):
    workspace: str
    repo: str
    changed_files: list[str] = Field(..., min_length=1, max_length=2_000)
    capacity: int = Field(
        default=DEFAULT_CODE_QUERY_CAPACITY, ge=1, le=MAX_CODE_QUERY_CAPACITY
    )
    as_of: Optional[float] = None
    valid_at: Optional[float] = None
    known_at: Optional[float] = None


@router.post("/code/impact")
def code_impact(req: _CodeImpactReq):
    return _run(
        service().code_impact, req.changed_files,
        workspace=req.workspace, repo=req.repo, capacity=req.capacity,
        as_of=req.as_of, valid_at=req.valid_at, known_at=req.known_at,
    )


@router.get("/code/export")
def code_export(workspace: str, repo: str,
                capacity: int = Query(
                    default=DEFAULT_CODE_QUERY_CAPACITY,
                    ge=1,
                    le=MAX_CODE_QUERY_CAPACITY,
                ),
                as_of: Optional[float] = None,
                valid_at: Optional[float] = None,
                known_at: Optional[float] = None):
    return _run(
        service().export_code_graph, workspace=workspace, repo=repo, capacity=capacity,
        as_of=as_of, valid_at=valid_at, known_at=known_at,
    )


# ── license ───────────────────────────────────────────────────────────────────
# One read-only mirror of the private control plane's plan→feature contract, loaded from
# ``engraphis/entitlement_contract.json``. Plans are lowercase and only ``pro``/``team`` are
# paid; any other value — unknown, empty, or mis-cased — resolves to no features, exactly as
# the server treats it.
#
# The server grants Auto Consolidation and Auto Dreaming under ``automation``; this client
# lists them separately so a paying customer never sees a lock on a capability the plan
# already includes. ``_normalized_features`` expands that alias on the way in.
_AUTOMATION_FEATURES = ("automation", "consolidation", "dreaming")
_PRO_FEATURES = tuple(_entitlements.features_for("pro"))
_HOSTED_ENTITLEMENTS = {
    "free": tuple(_entitlements.features_for("free")),
    "local": tuple(_entitlements.features_for("local")),
    "pro": _PRO_FEATURES,
    "team": tuple(_entitlements.features_for("team")),
}

# Labels for the dashboard's entitlement list; it renders one row per key and ticks the
# ones ``features`` contains. Only capabilities this build can render are labelled, so the
# set of known labels stays equal to the Team plan's grant.
_FEATURE_LABELS = dict(_entitlements.labels())


def entitled_features(plan: str) -> list:
    """Return the feature keys a hosted plan grants.

    Presentation only. This decides which lock badges the dashboard draws, never whether
    an operation is permitted: every paid operation is still authorized by Engraphis
    Cloud and gated on its response status.
    """

    return _entitlements.features_for(plan)


# ── authoritative plan resolution ─────────────────────────────────────────────────────
# The control plane knows the plan; this client has to be told. Inferring "connected ⇒ pro"
# showed a paying TEAM customer a PRO badge and a lock on the Team administration they were
# paying for, so the plan is now read rather than guessed.
#
# the hosted registration response — the body both the hosted registration endpoint and
# ``POST /v1/tokens/refresh`` answer with — carries ``plan``, ``cloud_features`` and
# ``cloud_access_active``. Those are the calls this client already makes, so the plan
# arrives with credentials it was going to mint anyway: ``cloud_session`` persists the
# fields on registration and re-confirms them on every token rotation, and
# ``_session_entitlement`` reads them back. No extra request, no separate cache, correct on
# the first boot after onboarding, and correct offline because the session record outlives
# the connection.
#
# Those fields are OPTIONAL here. A control plane that has not deployed them yet simply
# omits them, and the client falls back to ``GET /v1/entitlements/{organization_id}``,
# which returns the same ``plan`` and ``cloud_features``. Every access token this client
# can mint already carries the ``entitlement:read`` scope that route requires, and the
# route is declared ``require_workspace_binding=False``, so no workspace context is needed.
# That fallback answer is cached in its own file and is *strictly* outranked by the session
# record above, so the two persisted answers can never disagree silently.
#
# Neither answer is ever fetched inline. ``/api/license`` is on the ``/api/bootstrap`` boot
# path, and boot must not make a blocking, credential-bearing network call: a read answers
# from persisted state immediately and, when that state is missing or stale, refreshes it on
# a daemon thread so the next read is right. That background refresh is also what corrects a
# plan the customer changed in the account portal — a Pro→Team upgrade unlocks a tab the
# customer cannot click *until* it is unlocked, so nothing else would ever ask. Every
# Transport and parse failures degrade to the last known plan and finally to the inference
# below. An authoritative 401/402/403 instead removes grants immediately, including while
# its durable state update is blocked. Nothing here can raise into, or delay,
# ``/api/bootstrap``.

#: Cache envelope version; an unrecognised value is discarded rather than trusted.
_ENTITLEMENT_CACHE_SCHEMA = "engraphis-cloud-entitlement/v1"
#: How stale the cached entitlement may get before a read schedules a background refresh.
_ENTITLEMENT_REFRESH_SECONDS = 15 * 60
#: Bounded budget for the background fetch. It never runs on a request thread, but an
#: unbounded dial would still pin a daemon thread and a rotated credential indefinitely.
_ENTITLEMENT_TIMEOUT_SECONDS = 8.0
_ENTITLEMENT_MAX_RESPONSE_BYTES = 64 * 1024
_ENTITLEMENT_REFRESH_LOCK = threading.Lock()
_CLOUD_CONNECT_LOCK = threading.Lock()
_entitlement_refreshing = False
_ENTITLEMENT_RETRY_BASE_SECONDS = 30.0
_ENTITLEMENT_RETRY_MAX_SECONDS = 15 * 60.0
_entitlement_retry_after = 0.0
_entitlement_refresh_failures = 0
# A control-plane 401/402/403 must take effect before either local state write begins.
# The event closes the request/write race and keeps this process fail-closed when the
# state directory is temporarily unwritable. A newer active authoritative record clears it.
_AUTHORITATIVE_DENIAL_PENDING = threading.Event()
_authoritative_denial_at = 0.0
_denied_state_digests: dict = {}
_unpersisted_denial_binding = None
#: Bumped (under ``_ENTITLEMENT_REFRESH_LOCK``) when an in-dashboard connect starts and again
#: once it has replaced the session. A refresh captures it before dialing and discards its
#: answer -- no cache write, no denial, no backoff -- when it changed, so a slow refresh that
#: still carried the old credential cannot settle state against the new session.
_cloud_connect_generation = 0
#: The generation the refresh running on this thread captured; read by the denial path.
_REFRESH_CONTEXT = threading.local()
#: ``POST /api/license/refresh`` dials at most this often per process, whatever the number
#: of open tabs, and its whole round trip (token mint + entitlement read) shares one deadline.
_FORCED_REFRESH_MIN_INTERVAL_SECONDS = 30.0
_FORCED_REFRESH_DEADLINE_SECONDS = 10.0
_forced_refresh_at: Optional[float] = None
#: Same opt-out vocabulary as ``ENGRAPHIS_UPDATE_CHECK`` (see engraphis/update_check.py).
_FALSY_SETTINGS = {"0", "false", "no", "off", "disable", "disabled"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Block redirects on the credential-bearing entitlement read.

    The request carries a live bearer token, so a crafted 30x must not be able to replay
    it at another host.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _entitlement_refresh_enabled() -> bool:
    """Background entitlement refresh is on by default; any falsy value disables it."""

    value = os.environ.get("ENGRAPHIS_CLOUD_ENTITLEMENT_REFRESH", "1").strip().lower()
    return value not in _FALSY_SETTINGS


def _entitlement_cache_path() -> Optional["Path"]:
    """Return the cache leaf beside the cloud session, or ``None`` if unlocatable."""

    try:
        root = os.environ.get("ENGRAPHIS_STATE_DIR", "").strip()
        base = Path(root).expanduser() if root else Path.home() / ".engraphis"
    except (OSError, RuntimeError):  # no resolvable home directory
        return None
    return base / "cloud_entitlement.json"


def _cloud_control_url() -> str:
    """Return the control URL bound to the credential family selected for this call."""
    try:
        from engraphis.cloud_session import credential_bound_control_url

        return str(credential_bound_control_url() or "").strip().rstrip("/")
    except Exception:  # noqa: BLE001 - an unreadable session is simply "not configured"
        return ""


def _configured_organization_id() -> str:
    """Return the organization this installation is bound to *right now*, or ``""``.

    A pinned ``ENGRAPHIS_CLOUD_ORGANIZATION_ID`` wins, exactly as it does in
    ``cloud_session.access_for_workspace``; otherwise the saved session names it. Never
    raises: an unreadable or absent session simply means "unknown", and an unknown
    organization leaves the persisted answers in place rather than blanking a paying
    customer's badge.
    """

    pinned = os.environ.get("ENGRAPHIS_CLOUD_ORGANIZATION_ID", "").strip()
    if pinned:
        return pinned
    try:
        from engraphis import cloud_session
        loader = getattr(cloud_session, "_load", None)
        saved = loader() if loader is not None else None
    except Exception:  # noqa: BLE001 - an unreadable session is simply "not configured"
        return ""
    if not isinstance(saved, dict):
        return ""
    return str(saved.get("organization_id") or "").strip()


def _normalized_plan(value: object) -> str:
    """Map any control-plane plan name onto this client's presentation vocabulary."""

    plan = str(value or "").strip().lower()
    return plan if plan in ("pro", "team") else "local"


#: The control plane's entitlement status vocabulary, mirrored from (read-only)
#: the hosted entitlement contract the hosted status contract and the statuses
#: the hosted subscription endpoint accepts. Presentation only: an unrecognised value is
#: reported as ``""`` rather than guessed at, which degrades the copy to the generic
#: wording instead of asserting something the server never said.
_ENTITLEMENT_STATUSES = frozenset({
    "active", "trialing", "past_due", "canceled", "expired", "revoked", "scheduled",
    "inactive",
})


def _normalized_status(value: object) -> str:
    """Return the control plane's entitlement status, or ``""`` when it said nothing."""

    status = str(value or "").strip().lower()
    return status if status in _ENTITLEMENT_STATUSES else ""


def _epoch_seconds(value: object) -> float:
    """Return an ISO-8601 instant as epoch seconds, or ``0.0``. Never raises.

    The control plane serializes ``trial_ends_at`` as an ISO-8601 UTC timestamp; the
    dashboard renders instants as epoch seconds. Converting once, here, keeps the JS from
    parsing dates the CSP-externalized asset cannot be unit-tested through.

    ``datetime.fromisoformat`` on this package's Python 3.9 floor does not accept the
    trailing ``Z`` that Pydantic emits for UTC, so it is rewritten to the explicit offset
    first. Anything it still cannot parse is reported as "unknown" rather than raising on
    the ``/api/bootstrap`` boot path.

    Numeric input must additionally be *finite*. ``json.loads`` accepts the non-finite
    literals ``Infinity``/``NaN`` and turns an out-of-range value such as ``1e309`` into
    ``inf``, and either one would travel out through ``/api/license`` and ``/api/bootstrap``
    into Starlette's ``JSONResponse``, which raises ``ValueError`` on non-JSON-compliant
    floats — breaking the dashboard's boot path over a malformed cache entry. An
    unrepresentable instant is not a boundary; report it as unknown like any other
    unparseable value.
    """

    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (OverflowError, ValueError):  # an arbitrary-precision JSON integer
            return 0.0
        return number if math.isfinite(number) and number > 0 else 0.0
    if not isinstance(value, str) or not value.strip():
        return 0.0
    text = value.strip()
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = _datetime.datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_datetime.timezone.utc)
    try:
        return float(parsed.timestamp())
    except (OverflowError, OSError, ValueError):
        return 0.0


def _trial_facts(source: object) -> dict:
    """Read the control plane's trial disclosure off any entitlement-shaped mapping.

    the hosted registration response and ``GET /v1/entitlements/{org}`` carry the same four
    fields, so one reader serves both and the two answers cannot be parsed by different
    rules. Every field is optional: a control plane that predates them simply omits them,
    and the honest answer is then "not a trial, none consumed" rather than a claim.

    ``trial_consumed`` is deliberately widened by ``is_trial``: an organization that is on
    a trial has by definition consumed one, so a server that answers only ``is_trial``
    still stops this client offering a second trial the server would refuse.
    """

    if not isinstance(source, dict):
        return {"status": "", "is_trial": False, "trial_consumed": False,
                "trial_ends_at": 0.0}
    is_trial = source.get("is_trial")
    is_trial = bool(is_trial) if isinstance(is_trial, bool) else False
    consumed = source.get("trial_consumed")
    consumed = bool(consumed) if isinstance(consumed, bool) else False
    return {
        "status": _normalized_status(source.get("status")),
        "is_trial": is_trial,
        "trial_consumed": consumed or is_trial,
        # A trial boundary is only meaningful for a trial. Replaying a converted
        # customer's long-past trial end would tell a paying subscriber their access
        # expired last month, which is exactly what the server refuses to do.
        "trial_ends_at": _epoch_seconds(source.get("trial_ends_at")) if is_trial else 0.0,
    }


def _unknown_trial_facts() -> dict:
    """Return the "the control plane has told us nothing" trial answer."""

    return {"status": "", "is_trial": False, "trial_consumed": False, "trial_ends_at": 0.0}


def _normalized_features(values: object, plan: str) -> list:
    """Keep the server's own grant, expanded to the names this dashboard renders.

    The server folds Auto Consolidation and Auto Dreaming into ``automation``; the license
    panel lists them separately, so echoing the server's keys verbatim would leave a Team
    customer looking at two unticked rows for capabilities they are paying for. Anything
    the dashboard cannot render is dropped, so ``features`` stays a subset of
    ``known_features`` even if a future server release adds a key this build predates.
    """

    allowed = set(entitled_features(plan))
    if not isinstance(values, (list, tuple)):
        return entitled_features(plan)
    granted = {str(item).strip().lower() for item in values if isinstance(item, str)}
    if "automation" in granted:
        granted.update(_AUTOMATION_FEATURES)
    # The payload is authoritative for a *subset* of the customer's plan grants, but it
    # must never escalate them.  In particular a stale or malformed Pro response that
    # still lists ``team`` used to unlock the Team UI even though the plan had already
    # changed.  The server still authorizes every operation, but presentation must be
    # conservative too.  Unknown future keys remain hidden as before.
    return sorted(granted & allowed & set(_FEATURE_LABELS))


def _unrecognized_features(values: object, plan: str) -> list:
    """Return server grants this build cannot render, so the dashboard can say so."""

    return _entitlements.unrecognized(values, plan)


def _session_entitlement_snapshot() -> tuple[dict, Optional[str]]:
    """Read the session once; return its entitlement and the digest of those bytes.

    The digest travels with the parse: a caller comparing against the denial baseline
    must judge the exact bytes ``known`` was parsed from, not whatever the file contains
    by the time the comparison runs.
    """

    try:
        from engraphis import cloud_session
        reader = getattr(cloud_session, "saved_entitlement_snapshot", None)
        declared, digest = reader() if reader is not None else ({}, None)
        if not isinstance(declared, dict) or not declared:
            return {}, digest
        # A deployment pinned to ``ENGRAPHIS_CLOUD_ORGANIZATION_ID`` may be pointed at a
        # different organization than the saved session was registered for. Refuse to
        # relabel one customer's plan with another's, exactly as the entitlements read
        # refuses a mis-routed answer.
        pinned = os.environ.get("ENGRAPHIS_CLOUD_ORGANIZATION_ID", "").strip()
        if pinned and pinned != str(declared.get("organization_id") or ""):
            return {}, digest
        plan = _normalized_plan(declared.get("plan"))
        active = bool(declared.get("cloud_access_active"))
        resolved = {
            "plan": plan,
            # The server empties ``cloud_features`` the moment paid access stops being
            # live; mirror that, exactly as the entitlements route's answer does below.
            # An older field-less body leaves ``cloud_features`` absent, and this client's
            # own plan table fills it in.
            "features": _normalized_features(declared.get("cloud_features"), plan)
            if active else [],
            "unrecognized_features": _unrecognized_features(
                declared.get("cloud_features"), plan
            ) if active else [],
            "cloud_access_active": active,
            "organization_id": str(declared.get("organization_id") or ""),
            "fetched_at": float(declared.get("entitlement_checked_at") or 0.0),
        }
        resolved.update(_trial_facts(declared))
        return resolved, digest
    except Exception:  # noqa: BLE001 - a badge must never break /bootstrap
        return {}, None


def _session_entitlement() -> dict:
    """Return the entitlement the control plane put on this client's own session.

    Shaped exactly like ``_read_entitlement_cache`` so both persisted answers feed the
    resolver identically and only their precedence differs. Reads state only — no network —
    and never raises: this is on the ``/api/bootstrap`` boot path.
    """

    return _session_entitlement_snapshot()[0]


def _read_entitlement_cache_snapshot() -> tuple[dict, Optional[str]]:
    """Read the cache once; return its entitlement and the digest of those bytes.

    Same binding rule as ``_session_entitlement_snapshot``: the supersession check must
    judge the bytes ``known`` was parsed from, so the denial-persistence cache rewrite
    landing mid-read cannot pose as a newer active answer.
    """

    path = _entitlement_cache_path()
    if path is None:
        return {}, ""
    digest: Optional[str]
    try:
        from engraphis.private_state import read_private_text
        raw = read_private_text(
            path, max_bytes=_ENTITLEMENT_MAX_RESPONSE_BYTES, allow_missing=True
        )
    except Exception:  # noqa: BLE001 - an unreadable cache is just "nothing known yet"
        return {}, None
    if not raw:
        return {}, ""
    digest = hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return {}, digest
    if not isinstance(value, dict) or value.get("schema") != _ENTITLEMENT_CACHE_SCHEMA:
        return {}, digest
    # Validate rather than coerce the plan: a corrupt value must be *discarded* so the
    # caller falls through to its own inference. Coercing it would quietly downgrade a
    # connected paying customer to the free local core on a damaged file.
    stored_plan = value.get("plan")
    if not isinstance(stored_plan, str) or stored_plan.strip().lower() not in (
        "pro", "team", "local", "free"
    ):
        return {}, digest
    try:
        fetched_at = float(value.get("fetched_at") or 0.0)
    except (TypeError, ValueError, OverflowError):
        fetched_at = 0.0
    # Whose plan is this? The cache lives in the state directory, which outlives a
    # reconnect and is shared by every organization this installation is ever pointed at.
    # Serving it unchecked kept the PREVIOUS organization's Pro/Team badge and feature
    # grants on screen for a whole refresh interval — and indefinitely with
    # ``ENGRAPHIS_CLOUD_ENTITLEMENT_REFRESH=0``. Fail closed and ignore a cache that names
    # anyone else (or names nobody), exactly as ``_session_entitlement`` refuses a session
    # plan recorded for a different organization. The refresh scheduled by the caller then
    # writes the right one.
    # An *unknown* current organization is not permission to trust an organization-scoped
    # cache either. A fresh bootstrap has only a refresh credential and a control URL until
    # the first refresh names the organization, so a reused state directory would otherwise
    # serve the previous organization's paid plan for that whole window -- indefinitely with
    # ``ENGRAPHIS_CLOUD_ENTITLEMENT_REFRESH=0``. Require a match, not merely the absence of
    # a mismatch; the refresh the caller schedules writes the right answer.
    organization_id = str(value.get("organization_id") or "")
    current = _configured_organization_id()
    if not current or organization_id != current:
        return {}, digest
    plan = _normalized_plan(stored_plan)
    # Mirror _session_entitlement: an inactive entitlement publishes no features. Today
    # hosted_plan_summary re-zeroes them downstream, but any future consumer reading
    # _plan_entitlement() directly would otherwise render paid rows on a lapsed account.
    active = bool(value.get("cloud_access_active"))
    resolved = {
        "plan": plan,
        "features": _normalized_features(value.get("features"), plan) if active else [],
        "unrecognized_features": _unrecognized_features(value.get("features"), plan)
        if active else [],
        "cloud_access_active": active,
        "organization_id": organization_id,
        "fetched_at": fetched_at,
    }
    # The trial disclosure is cached under the same wire names the entitlements route uses,
    # so a cache written by an older build simply has none of them and reads back as "not a
    # trial" rather than as a corrupt entry.
    resolved.update(_trial_facts(value))
    return resolved, digest


def _read_entitlement_cache() -> dict:
    """Return the last cached ``GET /v1/entitlements`` answer, or ``{}``. Never raises.

    Secondary to ``_session_entitlement``: this file exists only for a control plane that
    does not yet return the entitlement on registration and refresh.
    """

    return _read_entitlement_cache_snapshot()[0]


def _write_entitlement_cache(entitlement: dict) -> bool:
    """Persist the authoritative entitlement so the next boot starts correct.

    Written through the owner-only atomic helper used for the cloud session itself: the
    plan is not a secret, but it lives in the same private state directory and a partial
    file must never be readable. Never raises — a read-only state directory costs
    freshness across restarts, not the dashboard.
    """

    path = _entitlement_cache_path()
    if path is None:
        return False
    try:
        from engraphis.private_state import atomic_private_text
        atomic_private_text(path, json.dumps({
            "schema": _ENTITLEMENT_CACHE_SCHEMA,
            "plan": entitlement["plan"],
            "features": list(entitlement["features"]),
            "cloud_access_active": bool(entitlement["cloud_access_active"]),
            "organization_id": str(entitlement.get("organization_id") or ""),
            "fetched_at": float(entitlement.get("fetched_at") or time.time()),
            # Persisted under the wire names ``_trial_facts`` reads, so the cache round
            # trips through exactly one parser. ``trial_ends_at`` is already epoch seconds
            # by this point, which that parser also accepts.
            "status": _normalized_status(entitlement.get("status")),
            "is_trial": bool(entitlement.get("is_trial")),
            "trial_consumed": bool(entitlement.get("trial_consumed")),
            "trial_ends_at": float(entitlement.get("trial_ends_at") or 0.0),
        }, sort_keys=True, separators=(",", ":")), harden_parent=True)
        _clear_cloud_allowances_cache()
        return True
    except Exception:  # noqa: BLE001 - losing the cache write must not surface anywhere
        logger.debug("entitlement cache write skipped")
        return False


def _deny_entitlement_cache() -> bool:
    """Clear this cache's grants after an authoritative billing denial.

    ``cloud_session.record_billing_denial`` settles the session record, but an older
    control plane omits the entitlement fields from it entirely — that session stays
    planless, ``saved_entitlement()`` keeps answering ``{}``, and ``_plan_entitlement``
    falls through to *this* cache. Left alone it went on advertising paid features while
    every cloud operation was denied, which is the same disagreement one layer down.

    The plan name is preserved so the UI can still say which plan lapsed; only the access
    flag and the grants are cleared. Never raises: this runs on the refresh thread.

    ``fetched_at`` advances on *every* denial, including the repeat denial that finds the
    cache already settled. That case used to return without writing anything, which left
    ``_plan_entitlement`` serving a stale ``fetched_at`` and
    ``_refresh_entitlement_in_background`` re-scheduling a token refresh on every request
    against an account the control plane had already answered 402 for. A denial is an
    authoritative read; it has to advance the clock exactly as
    ``cloud_session.record_billing_denial`` now does one layer up.
    """

    try:
        _clear_cloud_allowances_cache()
        cached = _read_entitlement_cache()
        if not cached:
            return True
        denied = dict(cached)
        denied["cloud_access_active"] = False
        denied["features"] = []
        # The last status the server named now contradicts this denial, so it stops being
        # renderable copy. The trial facts survive: a lapse does not un-consume a trial or
        # move its boundary, and they are what distinguishes "your free trial ended" from
        # "your subscription lapsed" in the panel this settles.
        denied["status"] = ""
        denied["fetched_at"] = time.time()
        return _write_entitlement_cache(denied)
    except Exception:  # noqa: BLE001 - a denial we cannot persist is still a denial
        logger.warning("entitlement cache denial persistence failed")
        return False


def _persisted_state_digest(source: str) -> Optional[str]:
    """Digest the persisted bytes backing one entitlement source, for change detection.

    ``None`` means "could not determine" and must be treated as "unchanged" — a probe
    failure must never look like the superseding rewrite it cannot prove. Wall-clock
    timestamps cannot order a reconnect against a denial: two writes inside one coarse
    clock tick stamp equal ``entitlement_checked_at``/``fetched_at`` values, so only
    content distinguishes a post-denial reconnect from a pre-denial record.
    """

    try:
        if source == "session":
            from engraphis import cloud_session

            return cloud_session.saved_session_digest()
        if source == "cloud":
            path = _entitlement_cache_path()
            if path is None:
                return ""
            from engraphis.private_state import read_private_text

            raw = read_private_text(
                path, max_bytes=_ENTITLEMENT_MAX_RESPONSE_BYTES, allow_missing=True
            )
            if raw is None:
                return ""
            return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()
    except Exception:  # noqa: BLE001 - an unreadable state file must fail closed
        return None
    return None


def _confirmed_entitlement_digest(known: dict, source_digest: Optional[str]) -> Optional[str]:
    """Fingerprint just the normalized entitlement and its authoritative confirmation time."""
    if source_digest is None:
        return None
    return hashlib.sha256(json.dumps(known, sort_keys=True).encode("utf-8")).hexdigest()


def _mark_authoritative_denial(generation: Optional[int] = None, *, unpersisted_binding=None) -> bool:
    """Make an authoritative cloud denial visible before persistence starts.

    ``generation`` is the connect generation a refresh captured before dialing. When a
    connect has replaced the session since, the denial answered for the old credential and
    is dropped (``False``); nothing is marked or persisted.
    """

    global _authoritative_denial_at, _denied_state_digests, _unpersisted_denial_binding
    with _ENTITLEMENT_REFRESH_LOCK:
        previous = _denied_state_digests
    if unpersisted_binding is not None and (
        unpersisted_binding.identity is None or unpersisted_binding.was_replaced()
    ):
        return False
    denial_at = time.time()
    baseline = {"session": None, "cloud": None}
    with _ENTITLEMENT_REFRESH_LOCK:
        if generation is not None and generation != _cloud_connect_generation:
            return False
        if unpersisted_binding is not None and previous is not _denied_state_digests:
            return False  # a newer denial or connect won during the unlocked identity read
        _authoritative_denial_at = denial_at
        # Publish the fail-closed state before probing either potentially slow or
        # unavailable persisted source. Readers must not observe paid access while a
        # network-mounted state directory is blocking the digest capture below.
        _denied_state_digests = baseline
        _unpersisted_denial_binding = unpersisted_binding
        _AUTHORITATIVE_DENIAL_PENDING.set()
    if unpersisted_binding is None:
        digests = {source: _persisted_state_digest(source) for source in ("session", "cloud")}
    else:
        digests = {
            "session": _confirmed_entitlement_digest(*_session_entitlement_snapshot()),
            "cloud": _confirmed_entitlement_digest(*_read_entitlement_cache_snapshot()),
        }
    with _ENTITLEMENT_REFRESH_LOCK:
        # A later denial owns the newer baseline; never let an older slow probe replace it.
        if _denied_state_digests is baseline:
            _denied_state_digests = digests
    return True


def _clear_superseded_denial(known_source: str, observed_digest: Optional[str], expected: dict) -> bool:
    """Clear the process guard only for an answer parsed from post-denial bytes.

    ``observed_digest`` fingerprints the exact bytes ``known`` was parsed from, captured
    in the same read — never a fresh stat of a file that may have changed since. A
    genuine reconnect rewrites the session (the control plane rotates the refresh
    credential) or the entitlement cache with a fresh answer, so its digest differs from
    the baseline the denial captured. Equal digests mean the active-looking record
    predates the denial — however equal their wall-clock stamps are, and even when the
    denial's own persistence write landed between the parse and this check — and must
    not resurrect grants the control plane just refused. Unknown digests on either side
    (unreadable state at denial or parse time) can never prove supersession, so the
    guard sticks — fail-closed — until the next denial cycle or process restart.
    A process-only denial compares the normalized entitlement and its confirmation time.
    Only the denial observed before the read may be cleared.
    """

    global _authoritative_denial_at
    with _ENTITLEMENT_REFRESH_LOCK:
        baseline = _denied_state_digests.get(known_source)
        if (
            _AUTHORITATIVE_DENIAL_PENDING.is_set()
            and expected is _denied_state_digests
            and baseline is not None
            and observed_digest is not None
            and observed_digest != baseline
        ):
            _AUTHORITATIVE_DENIAL_PENDING.clear()
            _authoritative_denial_at = 0.0
            _clear_cloud_allowances_cache()
            return True
    return False


@contextmanager
def _entitlement_connect_lock(deadline: Optional[float]):
    if deadline is None:
        with _CLOUD_CONNECT_LOCK:
            yield
        return
    from engraphis.http_deadline import remaining_time

    if not _CLOUD_CONNECT_LOCK.acquire(timeout=remaining_time(deadline)):
        raise TimeoutError("entitlement settlement deadline exceeded")
    try:
        remaining_time(deadline)
        yield
    finally:
        _CLOUD_CONNECT_LOCK.release()


def _record_authoritative_denial(binding=None, *, deadline: Optional[float] = None) -> None:
    """Settle an authoritative denial only against the credential that received it."""
    from engraphis.cloud_session import CloudSessionError, entitlement_settlement

    with ExitStack() as locks:
        try:
            locks.enter_context(_entitlement_connect_lock(deadline))
            persist = locks.enter_context(entitlement_settlement(binding, deadline=deadline))
        except (CloudSessionError, OSError):
            # Without serialization we cannot safely touch either file. Readers recheck
            # this revision so a CLI reconnect cannot inherit the process-only denial.
            if binding is not None:
                _mark_authoritative_denial(getattr(_REFRESH_CONTEXT, "generation", None),
                                           unpersisted_binding=binding)
            return
        if persist is not None:
            _settle_authoritative_denial(persist)


def _settle_authoritative_denial(persist) -> None:
    if not _mark_authoritative_denial(getattr(_REFRESH_CONTEXT, "generation", None)):
        logger.info("entitlement denial for a replaced cloud session discarded")
        return
    _clear_cloud_allowances_cache()
    try:
        persist()
    except Exception as exc:  # noqa: BLE001 - the in-process guard remains authoritative
        logger.warning(
            "cloud session denial persistence failed (%s)", type(exc).__name__
        )
    # An older control plane or direct-token deployment may have no entitlement fields in
    # the session record, so the compatibility cache must settle independently.
    if not _deny_entitlement_cache():
        logger.warning("authoritative entitlement denial remains process-local")


def _fetch_authoritative_entitlement(deadline: Optional[float] = None) -> Optional[dict]:
    """Re-read the plan from the control plane. Returns ``None`` when nothing was cached.

    Two steps, in order:

    1. mint a token. ``access_for_workspace`` performs the ordinary token refresh, and a
       control plane that returns the entitlement on the hosted registration response has
       *already answered* by the time it comes back — ``cloud_session`` persisted the plan
       as a side effect of the call. That is the whole refresh; there is nothing to cache
       separately, so this returns ``None`` and the session record stays the one source.
    2. only if that produced no plan — an older control plane — fall back to
       ``GET /v1/entitlements/{organization_id}`` and cache what it says.

    Runs on the background refresh thread, or on the worker thread of the dashboard's forced
    ``POST /api/license/refresh`` -- never on ``/api/bootstrap``. That caller passes a
    monotonic ``deadline`` shared by the token mint and the entitlement read, so a request
    is never held past it. No workspace binding is requested, so the issued token carries
    only the organization-scoped read scopes the entitlements route needs.
    """

    control = _cloud_control_url()
    if not control:
        return None
    binding = None
    try:
        from engraphis.cloud_session import access_for_workspace, capture_entitlement_revision
        from engraphis.hosted_client import (
            build_pinned_https_opener,
            validate_cloud_base_url,
        )
        # Vet the endpoint before minting a credential for it. ``access_for_workspace``
        # validates the control URL on the saved-session path, but short-circuits without
        # validating it when a pinned ``ENGRAPHIS_CLOUD_ACCESS_TOKEN`` is configured — and
        # the pinned opener only replaces urllib's *HTTPS* handler, so an ``http://``
        # value would put a live bearer token on the wire in cleartext to an unvetted,
        # possibly private-range host. Validation also rejects embedded credentials and
        # re-resolves the host, closing the same DNS-rebinding window every other
        # outbound client in this package closes.
        control = validate_cloud_base_url(control)
        binding = capture_entitlement_revision()
        access_token, organization_id, _ = access_for_workspace(
            None, require_compute=False, deadline=deadline, billing_denial_binding=binding
        )
    except Exception as exc:  # noqa: BLE001 - offline, lapsed, revoked, invalid
        # A 402 is the control plane's authoritative answer that billing lapsed -- not a
        # transport hiccup. The saved session outranks this cache, so treating it like any
        # other failure left ``cloud_access_active`` true and kept paid features on the
        # dashboard indefinitely while every hosted call was denied. Persist the denial so
        # the two license surfaces cannot disagree; everything else is still "not now".
        # 401/403 are the control plane's "this session was revoked or deauthorized"
        # (cloud_session._refresh_http_error says exactly that). Falling through left
        # ``cloud_access_active`` true and every paid feature ticked on the dashboard
        # forever, which is the same defect 402 was fixed for.
        if binding is not None and getattr(exc, "status", None) in (401, 402, 403):
            _record_authoritative_denial(binding, deadline=deadline)
        return None
    if not access_token or not organization_id:
        return None
    # Step 1 landed: the refresh above persisted plan/cloud_features/cloud_access_active,
    # which outranks this cache anyway. A second round trip would buy nothing.
    if _session_entitlement():
        return None
    request = urllib.request.Request(
        control + "/v1/entitlements/" + quote(organization_id, safe=""),
        headers={
            "Accept": "application/json",
            "Authorization": "Bearer " + access_token,
            "User-Agent": "Engraphis/1.0 (+https://engraphis.com)",
        },
        method="GET",
    )
    handlers: list = [_NoRedirect()]
    timeout = _ENTITLEMENT_TIMEOUT_SECONDS
    if deadline is not None:
        # The shared deadline bounds the dial, TLS, headers and body as one budget rather
        # than renewing a per-read socket timeout, so a request thread cannot be held past it.
        from engraphis.http_deadline import deadline_handlers
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            return None
        handlers.extend(deadline_handlers(deadline))
    try:
        with build_pinned_https_opener(*handlers).open(
            request, timeout=timeout
        ) as response:
            if deadline is None:
                raw = response.read(_ENTITLEMENT_MAX_RESPONSE_BYTES + 1)
            else:
                from engraphis.http_deadline import read_response
                raw = read_response(
                    response, deadline, max_bytes=_ENTITLEMENT_MAX_RESPONSE_BYTES
                )
    except urllib.error.HTTPError as exc:
        status = exc.code
        # Draining and closing the error body can itself time out or reset, and a sibling
        # ``except`` clause of this ``try`` does not cover an exception raised inside this
        # handler. Leaving it unguarded is how a flaky cloud becomes an unhandled
        # traceback on a background thread. A deadline-bound caller only needs the status.
        try:
            if deadline is None:
                exc.read(_ENTITLEMENT_MAX_RESPONSE_BYTES + 1)
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            try:
                exc.close()
            except (OSError, ValueError, http.client.HTTPException):
                pass
        if status in (401, 402, 403):
            _record_authoritative_denial(binding, deadline=deadline)
        return None
    except Exception:  # noqa: BLE001 - transport, TLS, and URL failures are all "not now"
        return None
    if len(raw) > _ENTITLEMENT_MAX_RESPONSE_BYTES:
        return None
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(body, dict):
        return None
    # Refuse an answer about a different organization than this session is bound to, so a
    # mis-routed or replayed response can never relabel the customer's plan.
    if str(body.get("organization_id") or "") != organization_id:
        return None
    # ``plan`` and ``cloud_access_active`` are required fields of the server's
    # the hosted entitlement response. Demand both rather than defaulting them: a truncated or partial
    # body would otherwise coerce to "free, no access" and cache a paying customer as the
    # free local core. Absent means "no answer", which keeps the previous one.
    declared_plan = body.get("plan")
    active = body.get("cloud_access_active")
    if not isinstance(declared_plan, str) or not declared_plan.strip():
        return None
    if not isinstance(active, bool):
        return None
    plan = _normalized_plan(declared_plan)
    resolved = {
        "plan": plan,
        # The server empties ``cloud_features`` the moment paid access stops being live.
        # Mirroring that re-draws the locks on a lapsed subscription while the badge keeps
        # naming the plan the customer is on, so the dashboard offers the account portal
        # rather than a trial they have already used.
        "features": _normalized_features(body.get("cloud_features"), plan) if active else [],
        "cloud_access_active": active,
        "organization_id": organization_id,
        "fetched_at": time.time(),
    }
    # ``is_trial``/``trial_consumed``/``trial_ends_at``/``status`` are optional here for the
    # same reason the fields above the fallback are: a control plane that predates them
    # omits them, and the honest answer is then "not a trial", not a refusal to cache.
    resolved.update(_trial_facts(body))
    _REFRESH_CONTEXT.fetched_revision = binding
    return resolved


def _refresh_entitlement_in_background(known: dict) -> None:
    """Re-confirm the plan off the request thread. Never blocks, never raises.

    Secondary by design. The plan normally arrives on registration and on every token
    refresh the client already makes, so this exists for the one case nothing else covers:
    a plan changed in the account portal, on an installation whose newly bought tab is
    locked and therefore cannot be clicked to trigger a refresh of its own.

    ``known`` is the answer currently being served (session record, else cached
    entitlement); its age decides whether to re-confirm. At most one refresh is in flight
    per process, and no thread is started at all unless a control-plane endpoint is actually
    configured, so an unconnected process does no background work whatsoever. Failed
    refreshes use bounded exponential backoff, preventing a dashboard read loop from
    amplifying a control-plane outage or repeatedly presenting one rotating credential.
    """

    global _entitlement_refreshing
    if not _entitlement_refresh_enabled():
        return
    age = time.time() - float(known.get("fetched_at") or 0.0)
    # A negative age means the clock moved backwards; re-check rather than trust it.
    if known and 0.0 <= age < _ENTITLEMENT_REFRESH_SECONDS:
        return
    if not _cloud_control_url():
        return
    with _ENTITLEMENT_REFRESH_LOCK:
        if _entitlement_refreshing or time.monotonic() < _entitlement_retry_after:
            return
        _entitlement_refreshing = True
        generation = _cloud_connect_generation
    before = float(known.get("fetched_at") or 0.0)

    try:
        threading.Thread(
            target=_run_entitlement_refresh, args=(before, generation),
            name="engraphis-entitlement", daemon=True,
        ).start()
    except Exception:  # noqa: BLE001 - a thread-starved host keeps the cached answer
        with _ENTITLEMENT_REFRESH_LOCK:
            _entitlement_refreshing = False


def _run_entitlement_refresh(
    before: float, generation: int, deadline: Optional[float] = None
) -> None:
    """Perform one claimed refresh and settle its backoff. Never raises.

    The caller has already claimed ``_entitlement_refreshing``; this releases it. An answer
    that arrives after an in-dashboard connect replaced the session (``generation`` moved)
    is discarded without touching the cache, a denial, or the backoff the connect reset.
    """

    global _entitlement_refreshing
    global _entitlement_refresh_failures
    global _entitlement_retry_after
    refreshed = False
    _REFRESH_CONTEXT.generation = generation
    _REFRESH_CONTEXT.fetched_revision = None
    try:
        fetched = (
            _fetch_authoritative_entitlement() if deadline is None
            else _fetch_authoritative_entitlement(deadline=deadline)
        )
        with _entitlement_connect_lock(deadline):
            if generation == _cloud_connect_generation:
                if fetched is not None:
                    from engraphis.cloud_session import entitlement_settlement

                    with entitlement_settlement(_REFRESH_CONTEXT.fetched_revision, deadline=deadline) as persist:
                        if persist is not None:
                            _write_entitlement_cache(fetched)
                            refreshed = True
                else:
                    current = _session_entitlement() or _read_entitlement_cache()
                    refreshed = float(current.get("fetched_at") or 0.0) > before
    except Exception:  # noqa: BLE001 - a daemon thread must never surface anything
        pass
    finally:
        _REFRESH_CONTEXT.generation = None
        _REFRESH_CONTEXT.fetched_revision = None
        with _ENTITLEMENT_REFRESH_LOCK:
            if generation != _cloud_connect_generation:
                pass
            elif refreshed:
                _entitlement_refresh_failures = 0
                _entitlement_retry_after = 0.0
            else:
                _entitlement_refresh_failures += 1
                delay = min(
                    _ENTITLEMENT_RETRY_BASE_SECONDS
                    * (2 ** min(_entitlement_refresh_failures - 1, 10)),
                    _ENTITLEMENT_RETRY_MAX_SECONDS,
                )
                _entitlement_retry_after = time.monotonic() + delay
            _entitlement_refreshing = False


def _force_entitlement_refresh() -> None:
    """Re-read the plan from the control plane now, on the caller's thread. Never raises.

    The dashboard asks when the owner returns to a tab whose hosted access is not live --
    typically right after starting a trial or subscribing in the account portal -- because
    a read of ``/api/license`` only re-serves persisted state and the background refresh
    waits ``_ENTITLEMENT_REFRESH_SECONDS``. Everything that bounds the background path
    bounds this one too: no network unless a connected session has a control URL, the
    operator kill switch, the one-in-flight slot, and the failure backoff. On top of those,
    forced refreshes are spaced ``_FORCED_REFRESH_MIN_INTERVAL_SECONDS`` apart per process
    and share one ``_FORCED_REFRESH_DEADLINE_SECONDS`` budget. A refused or throttled call
    simply leaves the cached answer in place.
    """

    global _entitlement_refreshing, _forced_refresh_at
    try:
        if not _entitlement_refresh_enabled() or not _cloud_control_url():
            return
        from engraphis import cloud_session

        if not cloud_session.configured(require_compute=False):
            return
        now = time.monotonic()
        with _ENTITLEMENT_REFRESH_LOCK:
            if (
                _entitlement_refreshing
                or now < _entitlement_retry_after
                or (
                    _forced_refresh_at is not None
                    and 0.0 <= now - _forced_refresh_at < _FORCED_REFRESH_MIN_INTERVAL_SECONDS
                )
            ):
                return
            _entitlement_refreshing = True
            _forced_refresh_at = now
            generation = _cloud_connect_generation
    except Exception:  # noqa: BLE001 - a forced refresh is best-effort presentation
        return
    try:
        known = _session_entitlement() or _read_entitlement_cache()
        before = float(known.get("fetched_at") or 0.0)
    except Exception:  # noqa: BLE001 - an unreadable record is simply "never confirmed"
        before = 0.0
    _run_entitlement_refresh(
        before, generation, deadline=now + _FORCED_REFRESH_DEADLINE_SECONDS
    )


def _pending_denial_entitlement() -> Optional[dict]:
    """Resolve a process denial, or reread ordinary state after a credential switch."""
    with _ENTITLEMENT_REFRESH_LOCK:
        baseline = _denied_state_digests
        binding = _unpersisted_denial_binding
        denied_at = _authoritative_denial_at
    # Reads are safe here: only access is overridden. Keeping the last known paid plan
    # lets the UI direct a lapsed Team customer to billing without restoring any grant.
    known, observed_digest = _session_entitlement_snapshot()
    known_source = "session"
    if not known:
        known, observed_digest = _read_entitlement_cache_snapshot()
        known_source = "cloud"
    if binding is not None and binding.was_replaced():
        with _ENTITLEMENT_REFRESH_LOCK:
            if _denied_state_digests is baseline:
                _AUTHORITATIVE_DENIAL_PENDING.clear()
                return None
    try:
        known_checked_at = float(known.get("fetched_at") or 0.0)
    except (TypeError, ValueError, OverflowError):
        known_checked_at = 0.0
    if binding is not None:
        # An unrelated edit to the session file cannot re-confirm a denied credential.
        observed_digest = _confirmed_entitlement_digest(known, observed_digest)
    if (
        known
        and bool(known.get("cloud_access_active"))
        and (binding is None or known_checked_at >= denied_at)
        and _clear_superseded_denial(known_source, observed_digest, baseline)
    ):
        return _resolved_entitlement(known, source=known_source)
    with _ENTITLEMENT_REFRESH_LOCK:
        denial_checked_at = _authoritative_denial_at
    plan = _normalized_plan(known.get("plan")) if known else "pro"
    denied = {
        "plan": plan,
        "features": [],
        "cloud_access_active": False,
        "organization_id": str(known.get("organization_id") or "") if known else "",
        "fetched_at": max(known_checked_at, denial_checked_at),
    }
    denied.update(_trial_facts(known) if known else _unknown_trial_facts())
    _refresh_entitlement_in_background(denied)
    return _resolved_entitlement(denied, source="authoritative_denial")


def _plan_entitlement() -> dict:
    """Resolve the customer's plan without ever blocking on the network.

    Order of precedence. One source wins outright at each step, so the persisted answers
    can never disagree silently:

    1. ``ENGRAPHIS_CLOUD_PLAN`` — an explicit operator override, kept as an escape hatch
       for air-gapped and pinned-token deployments;
    2. the entitlement the control plane returned on this installation's own registration
       or token refresh (``hosted registration response.plan`` / ``.cloud_features`` /
       ``.cloud_access_active``), persisted by ``cloud_session``. Primary: it rides calls
       the client already makes, costs no extra request, is re-confirmed on every token
       rotation, and outlives the connection so it is still right offline;
    3. the cached ``GET /v1/entitlements/{org}`` answer — the compatibility path for a
       control plane that does not return (2) yet, warmed on a background thread;
    4. inference — ``pro`` for a connected installation neither (2) nor (3) has answered
       for, the smallest paid plan, so a paying customer is never shown the free local
       core; ``local`` for an unconnected installation.

    One deployment cannot reach (2) or (3) at all: a pinned ``ENGRAPHIS_CLOUD_ACCESS_TOKEN``
    mints no refresh and so never re-confirms anything. That is precisely what (1) is
    documented for in ``.env.example``.

    Never raises: this feeds ``/api/license`` and therefore ``/api/bootstrap``.
    """

    declared = os.environ.get("ENGRAPHIS_CLOUD_PLAN", "").strip().lower()
    if declared in ("pro", "team", "free", "local"):
        plan = declared if declared in ("pro", "team") else "local"
        # An operator override names a plan, never a trial: it exists for air-gapped and
        # pinned-token deployments that have no control plane to ask. Reporting "no trial,
        # none consumed" is the honest answer, and it is what keeps the trial CTA off a
        # deployment that cannot start one.
        entitlement = {"plan": plan, "features": entitled_features(plan),
                       "source": "environment", "cloud_access_active": plan != "local",
                       "checked_at": 0.0}
        entitlement.update(_unknown_trial_facts())
        return entitlement
    try:
        from engraphis import cloud_session
        connected = cloud_session.configured(require_compute=False)
    except Exception:  # noqa: BLE001 - a badge must never break /bootstrap
        connected = False
    if not connected:
        entitlement = {"plan": "local", "features": [], "source": "local",
                       "cloud_access_active": False, "checked_at": 0.0}
        entitlement.update(_unknown_trial_facts())
        return entitlement
    if _AUTHORITATIVE_DENIAL_PENDING.is_set():
        pending = _pending_denial_entitlement()
        if pending is not None:
            return pending
    session = _session_entitlement()
    if session:
        _refresh_entitlement_in_background(session)
        return _resolved_entitlement(session, source="session")
    cached = _read_entitlement_cache()
    _refresh_entitlement_in_background(cached)
    if cached:
        return _resolved_entitlement(cached, source="cloud")
    # Connected, but the control plane has never answered (first boot after onboarding, or
    # offline since). ``pro`` unlocks what every paid plan includes and leaves only the Team
    # upsell showing; the refresh scheduled above corrects it.
    #
    # It says nothing about a trial either way. Guessing "no trial consumed" here would
    # re-offer the trial CTA to a connected organization the server will refuse -- a
    # connected installation always has an organization, and that organization is on a
    # trial, has spent one, or is paying -- so this reports the trial as consumed and lets
    # the refresh replace the guess with the answer.
    entitlement = {"plan": "pro", "features": entitled_features("pro"),
                   "source": "connected", "cloud_access_active": True, "checked_at": 0.0}
    entitlement.update(_unknown_trial_facts())
    entitlement["trial_consumed"] = True
    return entitlement


def _resolved_entitlement(known: dict, *, source: str) -> dict:
    """Shape one persisted answer into the resolver's return value."""

    resolved = {
        "plan": known["plan"],
        "features": list(known["features"]),
        "unrecognized_features": list(known.get("unrecognized_features") or []),
        "source": source,
        "cloud_access_active": known["cloud_access_active"],
        "checked_at": known["fetched_at"],
    }
    resolved.update(_trial_facts(known))
    return resolved


def _hosted_plan() -> str:
    """Return the hosted plan this installation is on, else ``local``.

    The public client still holds no entitlement authority: this reports what the control
    plane last said (or, failing that, how the installation was provisioned). Forging any
    of its inputs grants nothing — the server authorizes every paid call.
    """

    return _plan_entitlement()["plan"]


#: The unpatched ``_hosted_plan``, captured so ``hosted_plan_summary`` can tell "nobody has
#: replaced the seam" from "somebody has". Calling ``_hosted_plan()`` unconditionally
#: resolved the entitlement a *second* time — two more state-file reads, and a second
#: chance to schedule a background refresh — on every ``/api/license`` and therefore every
#: ``/api/bootstrap`` request, for an answer already sitting in ``entitlement["plan"]``.
_DEFAULT_HOSTED_PLAN = _hosted_plan


def hosted_plan_summary() -> dict:
    """Return the one plan answer every license surface reports.

    ``/api/license`` and the legacy ``/memory/license`` both render this, so the two can
    never again disagree about what the customer has bought.
    """

    entitlement = _plan_entitlement()
    # ``_hosted_plan`` is the single override seam; when a caller replaces it, its answer
    # wins and the feature list falls back to this client's plan table. Left alone it
    # returns exactly ``_plan_entitlement()["plan"]``, so it is consulted only when it has
    # actually been replaced — calling it unconditionally repeated the resolution above
    # verbatim, state-file reads and refresh scheduling included.
    if _hosted_plan is not _DEFAULT_HOSTED_PLAN:
        plan = _hosted_plan()
        if plan != entitlement["plan"]:
            entitlement = {"plan": plan, "features": entitled_features(plan),
                           "source": "override", "cloud_access_active": plan != "local",
                           "checked_at": 0.0}
            entitlement.update(_unknown_trial_facts())
    state = _access_state(entitlement)
    # A grant this client cannot honour is not a grant. When the control plane itself
    # denies access it empties ``cloud_features`` and this is a no-op; when the *disclosed
    # trial boundary* is what ended the access, the last live answer's grants are still
    # sitting in the session record and the cache, and echoing them would tick feature rows
    # every hosted call is about to reject. One rule for both: the features are the ones
    # that are live right now.
    features = list(entitlement["features"]) if state in ("active", "trial") else []
    # A server grant this build cannot render is not a grant either, but silence is how a
    # paying customer ends up staring at a lock over something they bought. Keep it out of
    # ``features`` (the lock-badge loop would tick a row it cannot verify) and surface it
    # separately so the dashboard can ask for an update.
    unrecognized = (
        list(entitlement.get("unrecognized_features") or [])
        if state in ("active", "trial") else []
    )
    return {
        "plan": entitlement["plan"],
        "features": features,
        "unrecognized_features": unrecognized,
        "plan_source": entitlement["source"],
        "cloud_access_active": entitlement["cloud_access_active"],
        "plan_checked_at": entitlement["checked_at"],
        "entitlement_status": entitlement["status"],
        "is_trial": entitlement["is_trial"],
        "trial_consumed": entitlement["trial_consumed"],
        "trial_ends_at": entitlement["trial_ends_at"],
        "access_state": state,
    }


#: Why the customer's hosted features are, or are not, available right now. The dashboard
#: renders one explanation per value; every one of them is a different thing to tell the
#: customer and a different thing to ask them to do.
#:
#: * ``trial`` — a live trial. Say when it ends and offer to buy.
#: * ``active`` — a live paid subscription. Nothing to explain.
#: * ``trial_expired`` — the free trial ran out. Offer to buy; never offer another trial.
#: * ``lapsed`` — a subscription that is no longer live (cancelled, expired, unpaid).
#:   Send the customer to billing, not to a trial they cannot start.
#: * ``inactive`` — no hosted plan at all. This is the only state a trial is offerable in.
#:
#: Before this existed, the last three were indistinguishable on screen: the client kept
#: ``plan="pro"`` with an emptied feature list, so a customer whose trial had ended and a
#: customer whose card had failed both saw a confident PRO badge over rows of locks with
#: no reason given.
_ACCESS_STATES = ("active", "trial", "trial_expired", "lapsed", "inactive")


def _trial_boundary_passed(ends_at: object, now: Optional[float] = None) -> bool:
    """Has the disclosed trial boundary already gone by? Unknown boundaries say no."""

    boundary = _epoch_seconds(ends_at)
    if boundary <= 0:
        return False
    return (time.time() if now is None else float(now)) >= boundary


def _access_state(entitlement: dict, now: Optional[float] = None) -> str:
    """Classify why hosted features are available or locked. Never raises."""

    if entitlement.get("plan") not in ("pro", "team"):
        return "inactive"
    is_trial = bool(entitlement.get("is_trial"))
    if not entitlement.get("cloud_access_active"):
        return "trial_expired" if is_trial else "lapsed"
    # ``cloud_access_active`` is only ever as fresh as the last answer from the control
    # plane, and a cached one can outlive the trial it describes: an installation that
    # stays offline past ``trial_ends_at`` keeps reading back the ``true`` saved while the
    # trial was live. Left alone this reported ``trial`` indefinitely — the dashboard
    # calling a trial live under a printed end date already in the past, and
    # ``/api/license`` advertising paid features every hosted call would be denied. The
    # boundary the server itself disclosed settles it without another request.
    if is_trial and _trial_boundary_passed(entitlement.get("trial_ends_at"), now):
        return "trial_expired"
    return "trial" if is_trial else "active"


@router.get("/license")
def get_license():
    """Hosted plan presentation for the dashboard; Cloud remains the authority.

    ``features`` drives the dashboard's lock badges. Hardcoding it empty drew a "PRO" or
    "TEAM" lock over Analytics, Automation, and Team for customers who had already paid
    for them, and inferring the plan drew a "PRO" badge plus a Team lock over a paying
    Team customer. Both now follow the control plane's own answer once it has been read.
    """
    summary = hosted_plan_summary()
    plan = summary["plan"]
    return {
        "plan": plan,
        "features": summary["features"],
        "known_features": dict(_FEATURE_LABELS),
        # Benefits included with a paid plan that are not gated as hosted feature keys.
        # Informational only: the server still authorizes every call.
        "included_services": _entitlements.included_services(),
        # Keys the control plane granted that this build does not know. They are never
        # rendered as feature rows; the dashboard offers an update instead of a lock.
        "unrecognized_features": summary["unrecognized_features"],
        # Diagnostics for support: which resolution rule produced this plan — one of
        # ``environment`` (the operator override), ``session`` (the entitlement the cloud
        # returned on registration/refresh), ``cloud`` (the cached entitlements read),
        # ``connected`` or ``local`` (inference) — and when the control plane last
        # confirmed it (0 when it never has).
        "plan_source": summary["plan_source"],
        "plan_checked_at": summary["plan_checked_at"],
        "cloud_access_active": summary["cloud_access_active"],
        # Why the hosted features above are, or are not, live. The dashboard renders one
        # explanation per value rather than a plan badge over unexplained locks.
        "access_state": summary["access_state"],
        # The control plane's own entitlement status, when it named one. ``""`` means it
        # has not, or that its last answer was contradicted by a billing denial.
        "entitlement_status": summary["entitlement_status"],
        # The control plane owns the trial, and now says so on the calls this client
        # already makes. Hardcoding these to ``False`` made the dashboard's TRIAL badge
        # unreachable and, because ``used`` never became true, offered "Start your free
        # trial" forever — to active subscribers and to customers whose trial was already
        # spent, both of whom the server answers with ``TrialAlreadyConsumedError``.
        "is_trial": summary["is_trial"],
        "trial": {
            "used": summary["trial_consumed"],
            "active": summary["access_state"] == "trial",
            # Epoch seconds, ``0`` when there is no live trial boundary to disclose. A
            # converted paying customer is deliberately never told about a past one.
            "ends_at": summary["trial_ends_at"],
            # A trial is offerable only to an installation that belongs to no organization
            # yet. ``start_trial`` refuses every organization that already holds an
            # entitlement, so a connected customer — trialling, lapsed, or paying — can
            # only ever be answered 409 by the button.
            "available": (
                not summary["trial_consumed"]
                and summary["access_state"] == "inactive"
                and summary["plan_source"] == "local"
            ),
            "trial_days": licensing.TRIAL_DAYS,
            "days_by_plan": trial_days_by_plan(),
        },
        "cloud_managed": True,
        "trial_seconds": licensing.TRIAL_SECONDS,
        "grace_seconds": licensing.MAX_HOSTED_ACCOUNT_GRACE_SECONDS,
        "grace_scope": "private hosted account continuity only; free local core unaffected",
        "upgrade_url": licensing.upgrade_url(),
        # Pro and Team bill through separate checkout targets. Emitting only the generic
        # URL sent every Team upgrade click to the Pro page.
        "pro_upgrade_url": licensing.upgrade_url("pro", "monthly"),
        "team_upgrade_url": licensing.upgrade_url("team", "monthly"),
        "pro_monthly_upgrade_url": licensing.upgrade_url("pro", "monthly"),
        "pro_annual_upgrade_url": licensing.upgrade_url("pro", "annual"),
        "team_monthly_upgrade_url": licensing.upgrade_url("team", "monthly"),
        "team_annual_upgrade_url": licensing.upgrade_url("team", "annual"),
        # The plan-neutral account entry point, for the actions that are not a purchase —
        # "Open account portal" on a lapsed subscription above all. ``upgrade_url()``
        # cannot serve that: with no argument it resolves ``plan="pro"`` and prefers
        # ``ENGRAPHIS_PRO_UPGRADE_URL``, so wherever the checkout and the portal are
        # configured as distinct pages it is the Pro checkout wearing a neutral name.
        "account_url": licensing.account_url(),
    }


_CLOUD_ALLOWANCES_CACHE_TTL_SECONDS = 60.0
_CLOUD_ALLOWANCES_TIMEOUT_SECONDS = 5.0
_CLOUD_ALLOWANCES_PER_ENDPOINT_TIMEOUT_SECONDS = 2.5
_CLOUD_ALLOWANCES_MAX_BYTES = 64 * 1024
_CLOUD_ALLOWANCES_CACHE_MAX_ENTRIES = 16
_CLOUD_ALLOWANCES_LOCK = threading.Lock()
_CLOUD_ALLOWANCES_CACHE: dict[tuple[str, ...], dict] = {}
_CLOUD_ALLOWANCES_CACHE_GENERATION = 0
_CLOUD_ALLOWANCES_INFLIGHT_LOCKS: dict[tuple[str, ...], threading.Lock] = {}
_CLOUD_ALLOWANCES_VENDOR_RE = re.compile(r"openrouter", re.IGNORECASE)


class _CloudAllowancesNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _clear_cloud_allowances_cache() -> None:
    """Clear the process-local Cloud allowance cache (tests, denials, and reconnects)."""
    global _CLOUD_ALLOWANCES_CACHE_GENERATION
    with _CLOUD_ALLOWANCES_LOCK:
        _CLOUD_ALLOWANCES_CACHE.clear()
        _CLOUD_ALLOWANCES_CACHE_GENERATION += 1


def _cloud_allowances_inflight_lock(key: tuple[str, ...]) -> threading.Lock:
    with _CLOUD_ALLOWANCES_LOCK:
        if len(_CLOUD_ALLOWANCES_INFLIGHT_LOCKS) >= _CLOUD_ALLOWANCES_CACHE_MAX_ENTRIES * 2:
            for existing in [k for k, lk in _CLOUD_ALLOWANCES_INFLIGHT_LOCKS.items() if not lk.locked()]:
                _CLOUD_ALLOWANCES_INFLIGHT_LOCKS.pop(existing, None)
        return _CLOUD_ALLOWANCES_INFLIGHT_LOCKS.setdefault(key, threading.Lock())


def _reject_allowance_json_constant(token: str):
    raise ValueError(f"unsupported JSON constant: {token}")


def _sanitize_allowance_text(value: object, *, max_len: int = 120) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = _CLOUD_ALLOWANCES_VENDOR_RE.sub("managed AI", value).strip()
    return cleaned[:max_len] if cleaned else None


def _nonneg_allowance_int(value: object) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _select_allowance_daily_window(windows: object) -> Optional[dict]:
    if not isinstance(windows, list):
        return None
    for entry in windows:
        if isinstance(entry, dict) and entry.get("seconds") == 86400:
            return entry
    if len(windows) == 1 and isinstance(windows[0], dict) and "seconds" not in windows[0]:
        return windows[0]
    return None


def _first_present(mapping: dict, *keys: str) -> object:
    for key in keys:
        if (value := mapping.get(key)) is not None:
            return value
    return None


# Server-provided ``availability_reason`` values mapped to dedicated dashboard statuses.
# Unknown reasons keep the generic status so a new server code never mislabels a bucket.
_ALLOWANCE_REASON_STATUS = {
    "not_configured": "not_configured",
    "rolling_allowance_exhausted": "exhausted",
}


def _default_allowance_bucket(default_limit: int, status: str) -> dict:
    return {
        "available": False, "remaining": None, "limit": default_limit,
        "used": None, "resets_at": None, "window_seconds": 86400, "status": status,
    }


def _normalize_allowance_bucket(
    payload: Optional[dict], *, remaining_key: str, used_key: str,
    default_limit: int, fallback_status: str = "unavailable",
) -> dict:
    if not isinstance(payload, dict):
        return _default_allowance_bucket(default_limit, fallback_status)
    avail_raw = payload.get("available")
    available = bool(avail_raw) if isinstance(avail_raw, bool) else False
    window = _select_allowance_daily_window(payload.get("windows"))
    sources = (window, payload) if window is not None else (payload,)
    source = sources[0]

    remaining = next(
        (v for src in sources for k in (remaining_key, "remaining")
         if (v := _nonneg_allowance_int(src.get(k))) is not None),
        None,
    )
    limit = next(
        (v for src in sources if (v := _nonneg_allowance_int(src.get("limit"))) is not None),
        default_limit,
    )
    used = next(
        (v for k in (used_key, "used") if (v := _nonneg_allowance_int(source.get(k))) is not None),
        max(0, limit - remaining) if remaining is not None else None,
    )
    resets_raw = next(
        (v for src in sources
         if (v := _first_present(src, "resets_at", "reset_at", "next_release_at")) is not None),
        None,
    )
    if isinstance(resets_raw, (int, float)) and not isinstance(resets_raw, bool) and math.isfinite(resets_raw):
        resets_at: object = resets_raw
    else:
        resets_at = _sanitize_allowance_text(resets_raw, max_len=64)

    window_seconds = _nonneg_allowance_int(source.get("seconds")) or 86400
    if available:
        status = "exhausted" if remaining == 0 else "available"
    else:
        explicit_status = _sanitize_allowance_text(payload.get("status"), max_len=48)
        reason = payload.get("availability_reason")
        reason_status = _ALLOWANCE_REASON_STATUS.get(reason) if isinstance(reason, str) else None
        if reason_status:
            status = reason_status
        elif explicit_status:
            status = explicit_status
        elif remaining == 0 and fallback_status == "unavailable":
            status = "exhausted"
        else:
            status = fallback_status
    return {
        "available": available, "remaining": remaining, "limit": limit, "used": used,
        "resets_at": resets_at, "window_seconds": window_seconds, "status": status,
    }


def _fetch_cloud_usage_json(
    validated_control: str, path: str, access_token: str, deadline: float,
) -> tuple[Optional[dict], str]:
    """Fetch a read-only usage endpoint from the credential-bound Cloud control origin."""
    from engraphis import __version__ as current_version
    from engraphis.hosted_client import _is_loopback_host, build_pinned_https_opener
    from engraphis.http_deadline import deadline_handlers, read_response, remaining_time

    endpoint_deadline = min(deadline, time.monotonic() + _CLOUD_ALLOWANCES_PER_ENDPOINT_TIMEOUT_SECONDS)
    req = urllib.request.Request(
        validated_control.rstrip("/") + path,
        headers={
            "Accept": "application/json",
            "Authorization": "Bearer " + access_token,
            "User-Agent": "Engraphis/%s (+https://engraphis.com)" % current_version,
        },
        method="GET",
    )
    loopback_only = _is_loopback_host(urlsplit(validated_control).hostname or "")
    handlers: list[urllib.request.BaseHandler] = [
        _CloudAllowancesNoRedirect(),
        *deadline_handlers(endpoint_deadline, loopback_only=loopback_only),
    ]
    if loopback_only:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = build_pinned_https_opener(*handlers)
    try:
        timeout_budget = min(remaining_time(endpoint_deadline), _CLOUD_ALLOWANCES_PER_ENDPOINT_TIMEOUT_SECONDS)
        with opener.open(req, timeout=timeout_budget) as resp:
            if getattr(resp, "status", 200) != 200:
                return None, "unavailable"
            raw = read_response(resp, endpoint_deadline, max_bytes=_CLOUD_ALLOWANCES_MAX_BYTES)
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        if code == 402:
            return None, "unauthorized"
        # 401/403 (including llm_insufficient_scope) are credential problems, not billing.
        if code in (401, 403):
            return None, "reconnect_required"
        # An older Cloud without this usage endpoint answers 404; it is reachable.
        return (None, "not_supported") if code == 404 else (None, "unavailable")
    except (OSError, ValueError, TimeoutError, http.client.HTTPException):
        return None, "offline"

    if len(raw) > _CLOUD_ALLOWANCES_MAX_BYTES:
        return None, "unavailable"
    try:
        payload = json.loads(raw.decode("utf-8"), parse_constant=_reject_allowance_json_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, "unavailable"
    return (payload, "ok") if isinstance(payload, dict) else (None, "unavailable")


def _cloud_allowances_session_fingerprint() -> str:
    """Return a non-secret per-person session fingerprint for allowance cache isolation."""
    from engraphis import cloud_session

    try:
        return cloud_session.credential_family_fingerprint()
    except (cloud_session.CloudSessionError, OSError):
        return ""


def _cloud_allowances_cache_key(
    plan: str = "", access_state: str = "", *,
    organization_id: Optional[str] = None, control_url: Optional[str] = None,
) -> tuple[str, str, str, str, str]:
    from engraphis import cloud_session

    org = str(organization_id or "").strip()
    if not org:
        try:
            ent = cloud_session.saved_entitlement() or {}
        except Exception:
            ent = {}
        org = str(ent.get("organization_id") or os.environ.get("ENGRAPHIS_CLOUD_ORGANIZATION_ID", "") or "").strip()
    if control_url is None:
        try:
            control = str(cloud_session.credential_bound_control_url() or "").strip().rstrip("/")
        except Exception:
            control = ""
    else:
        control = str(control_url).strip().rstrip("/")
    return (org, control, plan, access_state, _cloud_allowances_session_fingerprint())


def _read_cached_cloud_allowances(cache_key: tuple[str, ...]) -> Optional[dict]:
    if not cache_key[0] or not cache_key[1] or not cache_key[4]:
        return None
    now_mono = time.monotonic()
    with _CLOUD_ALLOWANCES_LOCK:
        entry = _CLOUD_ALLOWANCES_CACHE.get(cache_key)
        if entry is not None and (now_mono - entry["monotonic"]) < _CLOUD_ALLOWANCES_CACHE_TTL_SECONDS:
            result = json.loads(json.dumps(entry["payload"]))
            result["cached"] = True
            return result
    return None


@router.get("/v2/cloud/allowances")
def get_cloud_allowances(response: Response, refresh: bool = Query(False)):
    """Return live included daily AI LLM (100/day) and Jev (250/day) allowances.

    Offline or unconnected installations return immediately with zero network calls.
    Active Pro/Team sessions query the credential-bound control plane with a bounded
    deadline, cache healthy responses for 60s per session/org, and strip vendor names.
    """
    from engraphis import cloud_session
    from engraphis.hosted_client import CloudUrlUnresolved, validate_cloud_base_url

    deadline = time.monotonic() + _CLOUD_ALLOWANCES_TIMEOUT_SECONDS
    response.headers["Cache-Control"] = "no-store"
    included = _entitlements.included_services()
    llm_limit = int((included.get("managed_llm") or {}).get("calls_per_person_per_day") or 100)
    jev_limit = int((included.get("managed_jev") or {}).get("calls_per_person_per_day") or 250)
    summary = hosted_plan_summary()
    plan = str(summary.get("plan") or "local")
    access_state = str(summary.get("access_state") or "inactive")

    def _fallback(connected: bool, status: str, checked_at: float = 0.0) -> dict:
        return {
            "connected": connected, "plan": plan, "access_state": access_state,
            "cached": False, "checked_at": checked_at,
            "llm": _default_allowance_bucket(llm_limit, status),
            "jev": _default_allowance_bucket(jev_limit, status),
        }

    def _validated_control() -> tuple[str, str]:
        try:
            raw = cloud_session.credential_bound_control_url()
            return (validate_cloud_base_url(raw).rstrip("/"), "") if raw else ("", "unavailable")
        except CloudUrlUnresolved:
            return "", "offline"
        except (cloud_session.CloudSessionError, ValueError):
            return "", "unavailable"

    try:
        is_configured = cloud_session.configured(require_compute=False)
    except Exception:
        is_configured = False
    if not is_configured:
        return _fallback(False, "not_connected")
    if access_state not in ("active", "trial"):
        return _fallback(True, access_state)

    cache_key = _cloud_allowances_cache_key(plan, access_state)
    if not refresh and (cached := _read_cached_cloud_allowances(cache_key)) is not None:
        return cached

    inflight = _cloud_allowances_inflight_lock(cache_key)
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not inflight.acquire(timeout=remaining):
        return _fallback(True, "unavailable")
    try:
        before_key = _cloud_allowances_cache_key(plan, access_state)
        if before_key != cache_key:
            return _fallback(True, "unavailable")
        if not refresh and (
            cached := _read_cached_cloud_allowances(before_key)
        ) is not None:
            return cached
        before_fp = before_key[4]
        with _CLOUD_ALLOWANCES_LOCK:
            before_gen = _CLOUD_ALLOWANCES_CACHE_GENERATION

        checked_at = time.time()
        before, before_err = _validated_control()
        if not before:
            return _fallback(True, before_err or "unavailable", checked_at)
        if not before_fp:
            return _fallback(True, "unavailable", checked_at)
        binding = cloud_session.BillingDenialBinding()
        try:
            access_token, organization_id, _ = cloud_session.access_for_workspace(
                None, require_compute=False, deadline=deadline, billing_denial_binding=binding,
            )
        except (cloud_session.CloudSessionError, TimeoutError, OSError, ValueError) as exc:
            exc_status = getattr(exc, "status", None)
            if _cloud_allowances_session_fingerprint() != before_fp:
                # A revoked refresh credential disappears before its 401/403 reaches
                # this route. Distinguish its own retirement from an account switch.
                if exc_status not in (401, 403) or binding.retired_family_fingerprint != before_fp:
                    return _fallback(True, "unavailable", checked_at)
                try:
                    with cloud_session.entitlement_settlement(binding, deadline=deadline) as current:
                        if current is None:
                            return _fallback(True, "unavailable", checked_at)
                except (cloud_session.CloudSessionError, OSError):
                    return _fallback(True, "unavailable", checked_at)
            if exc_status in (401, 402, 403):
                with _CLOUD_ALLOWANCES_LOCK:
                    _CLOUD_ALLOWANCES_CACHE.pop(before_key, None)
                if exc_status == 402:
                    access_state = "unauthorized"
                return _fallback(True, "unauthorized" if exc_status == 402 else "reconnect_required", checked_at)
            if exc_status == 409:
                # Local session conditions (refresh lock, unsafe or invalid saved session), not
                # a network failure; "could not be reached" would be wrong.
                return _fallback(True, "unavailable", checked_at)
            return _fallback(True, "offline", checked_at)

        after, after_err = _validated_control()
        if (not after or after != before or not access_token
                or _cloud_allowances_session_fingerprint() != before_fp):
            return _fallback(True, after_err or "unavailable", checked_at)

        llm_budget = min(max(0.0, deadline - time.monotonic()) / 2.0, _CLOUD_ALLOWANCES_PER_ENDPOINT_TIMEOUT_SECONDS)
        llm_raw, llm_status = _fetch_cloud_usage_json(after, "/v1/llm/usage", access_token, time.monotonic() + llm_budget)
        if llm_status in ("unauthorized", "reconnect_required"):
            jev_raw, jev_status = None, llm_status
        else:
            jev_deadline = min(deadline, time.monotonic() + _CLOUD_ALLOWANCES_PER_ENDPOINT_TIMEOUT_SECONDS)
            jev_raw, jev_status = _fetch_cloud_usage_json(after, "/v1/jev/usage", access_token, jev_deadline)

        if _cloud_allowances_session_fingerprint() != before_fp:
            return _fallback(True, "unavailable", checked_at)
        if "unauthorized" in (llm_status, jev_status):
            access_state = "unauthorized"
        if {"unauthorized", "reconnect_required"}.intersection((llm_status, jev_status)):
            with _CLOUD_ALLOWANCES_LOCK:
                _CLOUD_ALLOWANCES_CACHE.pop(before_key, None)

        payload = {
            "connected": True, "plan": plan, "access_state": access_state,
            "cached": False, "checked_at": checked_at,
            "llm": _normalize_allowance_bucket(
                llm_raw, remaining_key="remaining_requests", used_key="requests_used",
                default_limit=llm_limit, fallback_status=llm_status if llm_status != "ok" else "unavailable",
            ),
            "jev": _normalize_allowance_bucket(
                jev_raw, remaining_key="remaining_decisions", used_key="decisions_used",
                default_limit=jev_limit, fallback_status=jev_status if jev_status != "ok" else "unavailable",
            ),
        }
        resolved_key = (
            str(organization_id or "").strip() or before_key[0],
            after,
            plan,
            access_state,
            before_fp,
        )
        if (
            llm_status == "ok"
            and jev_status == "ok"
            and resolved_key[0]
            and resolved_key[1]
        ):
            with _CLOUD_ALLOWANCES_LOCK:
                if _CLOUD_ALLOWANCES_CACHE_GENERATION == before_gen:
                    if len(_CLOUD_ALLOWANCES_CACHE) >= _CLOUD_ALLOWANCES_CACHE_MAX_ENTRIES:
                        _CLOUD_ALLOWANCES_CACHE.clear()
                    _CLOUD_ALLOWANCES_CACHE[resolved_key] = {
                        "monotonic": time.monotonic(),
                        "payload": json.loads(json.dumps(payload)),
                    }
        return payload
    finally:
        inflight.release()


@router.post("/license/refresh")
def refresh_license():
    """Re-confirm the hosted plan with Engraphis Cloud now; answers exactly like ``/license``.

    The dashboard calls this when the owner returns to a tab whose hosted access is not
    live, so a trial or subscription started in the account portal unlocks without a
    15-minute wait. Throttled, backed off and bounded server-side; it never raises, and an
    unconnected installation makes no network call at all.
    """

    _force_entitlement_refresh()
    return get_license()


def _hosted_license_detail() -> dict:
    return {
        "error": "Start or manage Pro and Team in the Engraphis Cloud account portal.",
        "cloud_only": True,
        "trial_seconds": licensing.TRIAL_SECONDS,
        # The Pro duration is the legacy single-value boundary; Team is disclosed separately
        # so a client that reads only this refusal still quotes the right Team length.
        "trial_days": licensing.TRIAL_DAYS,
        "days_by_plan": trial_days_by_plan(),
        "grace_seconds": licensing.MAX_HOSTED_ACCOUNT_GRACE_SECONDS,
        "grace_extends_cloud_access": False,
        "upgrade_url": licensing.upgrade_url(),
    }


@router.post("/license/activate")
@router.post("/license/trial")
@router.post("/license/team-trial")
@router.post("/license/trials")
def hosted_license_only():
    raise HTTPException(status_code=501, detail=_hosted_license_detail())


@router.get("/license/trials/{claim_id}")
def hosted_trial_status(claim_id: str):
    del claim_id
    raise HTTPException(status_code=501, detail=_hosted_license_detail())


class _CloudConnectReq(BaseModel):
    # The browser may only redeem a token against the shipped (or operator-configured)
    # control plane. A request-supplied control URL would let any local caller choose
    # where a bearer-equivalent connect token is sent, so unknown fields are refused.
    # Length bounds are checked on the coerced SecretStr in the route handler so a
    # FastAPI/Pydantic HTTP 422 response can never echo a raw connect token in detail.
    model_config = {"extra": "forbid", "hide_input_in_errors": True}

    token: SecretStr
    label: Optional[str] = Field(None, max_length=100)
    workspace: Optional[str] = Field(None, max_length=100)


#: ``device_connect.connect`` opens every failure raised after the control plane redeemed
#: (and so consumed) the single-use token with this phrase. Retrying that token cannot work,
#: and the original copy names a local path, so those 409s get fixed copy of their own.
_CONNECT_TOKEN_SPENT_MARKER = "accepted the token"


def _sanitize_cloud_connect_error(exc: Exception) -> tuple[int, str]:
    raw_status = getattr(exc, "status", 503)
    status_code = raw_status if isinstance(raw_status, int) and 400 <= raw_status <= 599 else 503
    if _CONNECT_TOKEN_SPENT_MARKER in str(exc):
        return (
            status_code,
            "This connect token has already been used; generate a new one in your "
            "account portal.",
        )
    if status_code == 409:
        return (
            409,
            "Local Engraphis state files have unsafe permissions or could not be written. "
            "Check your Engraphis state directory and try again.",
        )
    message = " ".join(str(exc).split())
    if (
        not message
        or len(message) > _MANAGED_ERROR_MAX_CHARS
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in message)
    ):
        message = "Could not connect this device. Check the connect token and try again."
    return status_code, message


def _cloud_connect_sync(
    token: str,
    *,
    installation_label: Optional[str],
    workspace_id: Optional[str],
) -> dict:
    from engraphis import device_connect
    from engraphis.private_state import UnsafeStateFile, private_file_stat

    global _authoritative_denial_at, _denied_state_digests, _cloud_connect_generation
    global _entitlement_refresh_failures, _entitlement_retry_after, _forced_refresh_at
    with _CLOUD_CONNECT_LOCK:
        # Bumped before and after the exchange: any refresh whose lifetime overlaps this
        # connect -- even one that started mid-exchange and read the old credential --
        # discards its answer instead of settling it against the new session.
        with _ENTITLEMENT_REFRESH_LOCK:
            _cloud_connect_generation += 1
        summary = device_connect.connect(
            token,
            installation_label=installation_label,
            workspace_id=workspace_id,
        )

        with _ENTITLEMENT_REFRESH_LOCK:
            _cloud_connect_generation += 1
            _AUTHORITATIVE_DENIAL_PENDING.clear()
            _authoritative_denial_at = 0.0
            _denied_state_digests = {}
            _entitlement_refresh_failures = 0
            _entitlement_retry_after = 0.0
            _forced_refresh_at = None

        cache_path = _entitlement_cache_path()
        if cache_path is not None:
            try:
                if private_file_stat(cache_path, allow_missing=True) is not None:
                    cache_path.unlink(missing_ok=True)
            except (OSError, UnsafeStateFile):
                pass

        safe_summary = {
            "organization_id": summary.get("organization_id") if isinstance(summary, dict) else None,
            "plan": summary.get("plan") if isinstance(summary, dict) else None,
            "cloud_access_active": bool(summary.get("cloud_access_active")) if isinstance(summary, dict) else False,
            "cloud_features": list(summary.get("cloud_features") or []) if isinstance(summary, dict) else [],
        }
        return {
            "ok": True,
            "summary": safe_summary,
            "license": get_license(),
        }


@router.post("/cloud/connect")
async def cloud_connect(request: Request, response: Response):
    """Exchange a connect token from Engraphis Cloud to activate Pro/Team trial or subscription.

    Enables web dashboard pairing without requiring the customer to run terminal commands.
    """
    from engraphis import device_connect

    response.headers["Cache-Control"] = "no-store"
    try:
        raw_body = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(
            status_code=422,
            detail={"error": "Invalid JSON body.", "status": 422},
            headers={"Cache-Control": "no-store"},
        ) from None
    if not isinstance(raw_body, dict):
        raise HTTPException(
            status_code=422,
            detail={"error": "Connect request body must be a JSON object.", "status": 422},
            headers={"Cache-Control": "no-store"},
        )
    try:
        req = _CloudConnectReq.model_validate(raw_body)
    except PydanticValidationError:
        raise HTTPException(
            status_code=422,
            detail={"error": "Invalid cloud connect request.", "status": 422},
            headers={"Cache-Control": "no-store"},
        ) from None
    raw_token = req.token.get_secret_value()
    if not raw_token or len(raw_token) > 512:
        raise HTTPException(
            status_code=422,
            detail={"error": "Connect token must be between 1 and 512 characters.", "status": 422},
            headers={"Cache-Control": "no-store"},
        )
    try:
        return await run_in_threadpool(
            _cloud_connect_sync,
            raw_token,
            installation_label=req.label or None,
            workspace_id=req.workspace or None,
        )
    except device_connect.DeviceConnectError as exc:
        status_code, message = _sanitize_cloud_connect_error(exc)
        raise HTTPException(
            status_code=status_code,
            detail={"error": message, "status": status_code},
            headers={"Cache-Control": "no-store"},
        ) from exc
    except Exception as exc:
        # Never echo exception text to the browser: it can carry local paths or
        # upstream response fragments. The exception type is enough to diagnose.
        logger.warning("cloud connect failed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=500,
            detail={"error": "Could not connect this device. Check the connect token and try again."},
            headers={"Cache-Control": "no-store"},
        ) from exc


@router.post("/ops/backup")
def run_customer_backup():
    """Commercial backup orchestration is hosted and no longer shipped here."""
    raise HTTPException(status_code=501, detail={
        "error": "Managed backups are operated by Engraphis Cloud.",
        "managed_cloud": True,
    })


@router.get("/ops/ready")
def customer_operations_ready():
    """The open local service has no commercial cloud-operations role."""
    return {"ready": True, "local_core": True, "managed_cloud": False}


# ── Cloud sync (Pro) — the dashboard's one-click "Sync now" button ────────────────────
# The heavy lifting is in core/sync.py + the RelayTransport client; these two routes just
# expose it to the dashboard so a user never touches a terminal. Sync is namespaced by
# workspace NAME (every device on the account shares a namespace); identity comes from a
# short-lived, workspace-scoped cloud bearer verified by the relay. See docs/SYNC.md.

#: Last-sync summary, per process, so the button can show "last synced …" without a store.
_SYNC_STATE: dict = {}


def _relay_url() -> str:
    # Falls back to the vendor default only if the operator blanked ENGRAPHIS_RELAY_URL;
    # DEFAULT_RELAY_URL lives in config so the literal is defined in exactly one place.
    return canonicalize_relay_url(settings.relay_url) or DEFAULT_RELAY_URL


@router.get("/sync/status")
def sync_status():
    """Report local sync readiness without disclosing the encryption key."""
    from engraphis.backends.sync_relay import (
        RelayError,
        _new_e2ee_cipher,
        configured_sync_e2ee_key,
        has_sync_token,
        sync_e2ee_key_source,
        sync_read_only,
    )
    from engraphis.cloud_session import CloudSessionError, configured

    has_token = has_sync_token()
    try:
        has_cloud_session = configured(require_compute=False)
    except CloudSessionError:
        has_cloud_session = False
    available = bool(has_token or has_cloud_session)
    # A connected account cannot sync without the separate, user-held E2EE key.
    # Validate the same key shape and optional crypto backend as the relay transport,
    # but return only bounded status labels; never serialize key bytes or input.
    key_source = sync_e2ee_key_source()
    key_state = "missing"
    has_key = False
    encryption_available = False
    try:
        key = configured_sync_e2ee_key()
    except RelayError:
        key_state = "invalid" if key_source != "none" else "missing"
    else:
        has_key = True
        key_state = "ready"
        try:
            _new_e2ee_cipher(key)
        except RelayError:
            pass
        else:
            encryption_available = True
    local_prerequisites_ready = has_key and encryption_available
    return {
        "available": available,
        "ready": available and local_prerequisites_ready,
        "has_key": has_key,
        "key_state": key_state,
        # Where the key came from, without ever including it. The dashboard only offers
        # generation when no key exists; environment-managed deployments keep precedence.
        "key_source": key_source,
        "can_generate_key": key_source == "none",
        "can_rotate_key": key_source == "state_file",
        "encryption_available": encryption_available,
        "local_prerequisites_ready": local_prerequisites_ready,
        "has_cloud_session": has_cloud_session,
        "has_user_token": has_token,
        "read_only": sync_read_only(),
        "token_managed_by_environment": bool(
            os.environ.get("ENGRAPHIS_SYNC_TOKEN", "").strip()),
        "read_only_managed_by_environment": bool(
            os.environ.get("ENGRAPHIS_SYNC_READ_ONLY", "").strip()),
        "plan": "cloud" if has_cloud_session else "local",
        "relay_url": _relay_url(),
        "tier_required": licensing.required_plan("sync"),
        "upgrade_url": licensing.upgrade_url(),
        "last": _SYNC_STATE.get("last"),
    }


class _SyncKeyReq(BaseModel):
    rotate: StrictBool = False


@router.post("/sync/key")
def create_sync_key(req: Optional[_SyncKeyReq] = None):
    """Create a user-held Cloud Sync key once, on this device.

    The key is returned exactly once and written only to the owner-only state directory.
    It is never logged, never re-readable through the API, and never overrides an
    operator-provisioned ``ENGRAPHIS_SYNC_E2EE_KEY``. Rotation is explicit because data
    already synced under the old key cannot be read until every device uses the new one.
    """
    from fastapi.responses import JSONResponse

    from engraphis.backends.sync_relay import (
        SYNC_E2EE_KEY_ENV,
        RelayError,
        has_saved_sync_e2ee_key,
        save_sync_e2ee_key,
    )

    if os.environ.get(SYNC_E2EE_KEY_ENV, "").strip():
        raise HTTPException(status_code=409, detail={
            "error": "Cloud Sync key is managed by %s." % SYNC_E2EE_KEY_ENV,
            "code": "sync_key_managed_by_environment",
        })
    rotate = bool(req.rotate) if req is not None else False
    if has_saved_sync_e2ee_key() and not rotate:
        raise HTTPException(status_code=409, detail={
            "error": "A Cloud Sync key already exists on this device. Rotating it makes "
                     "data synced under the old key unreadable until every device uses "
                     "the new key.",
            "code": "sync_key_exists",
        })
    try:
        key = save_sync_e2ee_key(secrets.token_urlsafe(32))
    except (OSError, RelayError, ValueError):
        raise HTTPException(status_code=503, detail={
            "error": "The Cloud Sync key could not be saved on this device.",
            "code": "sync_key_unwritable",
        }) from None
    return JSONResponse(
        {
            "configured": True,
            "key": key,
            "key_source": "state_file",
            "env_var": SYNC_E2EE_KEY_ENV,
            "restart_required": False,
        },
        headers={"Cache-Control": "no-store"},
    )


def _sync_all(svc) -> dict:
    """Push every workspace's memories to the relay and pull every peer's — the shared
    core behind the dashboard's explicit 'Sync now' action.

    Never raises: a relay/transport failure on one workspace is captured in ``errors``
    (with the HTTP ``status`` when known) so a single bad workspace never aborts the rest,
    Returns the last-sync summary so the caller can surface a bounded error to a human."""
    from engraphis.backends.sync_folder import get_transport
    from engraphis.backends.sync_relay import RelayError, has_sync_token
    from engraphis.cloud_session import CloudSessionError, access_for_workspace
    from engraphis.core.sync import SyncEngine

    # Ordinary workspace listings intentionally hide malformed access envelopes.
    # Sync still needs to see those rows so it can report and skip them instead of
    # either uploading them or claiming there is nothing to sync. Enumerate a
    # sync-specific raw inventory, constrained by the same instance allow-list.
    workspace_rows = svc.store.conn.execute(
        "SELECT name FROM workspaces ORDER BY name"
    ).fetchall()
    allowed_workspaces = getattr(svc, "allowed_workspaces", None)
    wss = [
        {"name": row["name"]}
        for row in workspace_rows
        if allowed_workspaces is None or row["name"] in allowed_workspaces
    ]
    engine = svc.engine
    syncer = SyncEngine(engine.store, embedder=engine.embedder, vector_index=engine.index)
    totals = {"added": 0, "updated": 0, "unchanged": 0, "links_added": 0}
    # Distinct OTHER devices we pulled from, deduped across workspaces: the same peer
    # pushes a bundle per workspace, so summing per-workspace counts would multiply one
    # device by its workspace count. Counting unique device ids gives the true peer total.
    peer_devices: set = set()
    exported, errors = 0, []
    attempted, succeeded = 0, 0
    legacy_token_configured = has_sync_token()
    for w in wss:
        name = w.get("name")
        if not name:
            continue
        row = svc.store.conn.execute(
            "SELECT id, settings FROM workspaces WHERE name=?", (name,)).fetchone()
        if not row:
            continue
        # Fail CLOSED before an off-device upload. This mirrors the service
        # authorization boundary: unreadable settings must never silently turn a
        # possibly-personal folder into a shared one.
        try:
            raw_settings = json.loads(row["settings"] or "{}")
        except (TypeError, ValueError, RecursionError):
            raw_settings = None
        if not isinstance(raw_settings, dict):
            errors.append({
                "workspace": name,
                "error": "workspace settings are unreadable; refusing to sync to the "
                         "shared relay (the folder could be marked personal)",
            })
            continue
        visibility = raw_settings.get("visibility")
        if visibility == "personal":
            # The hosted relay namespace is shared by authorized organization
            # members, not partitioned per local user. Personal folders stay local
            # regardless of which principal initiated this sweep.
            continue
        if visibility not in (None, "shared"):
            errors.append({
                "workspace": name,
                "error": "workspace visibility is invalid; refusing to sync to the "
                         "shared relay",
            })
            continue
        attempted += 1
        try:
            cloud_access = None
            relay_url = _relay_url()
            if not legacy_token_configured:
                target = urlsplit(relay_url)
                canonical = urlsplit(DEFAULT_RELAY_URL)
                if (
                    target.scheme != canonical.scheme
                    or target.hostname != canonical.hostname
                    or (443 if target.port is None else target.port)
                    != (443 if canonical.port is None else canonical.port)
                    or target.username is not None or target.password is not None
                ):
                    errors.append({
                        "workspace": name,
                        "error": "custom relay requires an explicitly origin-bound sync token",
                        "status": 409,
                    })
                    continue
                cloud_access, _, _ = access_for_workspace(name, require_compute=False)
            transport = get_transport(
                "relay",
                base_url=relay_url,
                workspace_id=name,
                access_token=cloud_access,
            )
            from engraphis.backends.sync_relay import sync_read_only
            read_only = sync_read_only()
            rep = syncer.sync(transport, row["id"], push=not read_only)
        except CloudSessionError as exc:
            status = exc.status if 400 <= exc.status <= 599 else 503
            if status in {401, 403}:
                message = "cloud session authorization failed"
            elif status == 409:
                message = "cloud session state is unavailable"
            else:
                message = "cloud session is temporarily unavailable"
            logger.warning(
                "cloud sync session failed (%s, status=%s)", type(exc).__name__, status
            )
            errors.append({"workspace": name, "error": message, "status": status})
            continue
        except RelayError as exc:
            # Record the HTTP status (402 == cloud authorization denied) instead of raising, so
            # one workspace can't abort the sweep; sync_run() promotes a 402 to the button.
            logger.warning("cloud sync relay failed (%s, status=%s)", type(exc).__name__,
                           exc.status)
            errors.append({"workspace": name, "error": "cloud relay synchronization failed",
                           "status": exc.status})
            continue
        except Exception as exc:  # noqa: BLE001 — one bad workspace must not abort the rest
            logger.error("sync workspace failed (%s)", type(exc).__name__)
            errors.append({"workspace": name, "error": "sync workspace failed"})
            continue
        exported += int(rep.get("exported_memories", 0) or 0)
        for a in rep.get("applied") or []:
            dev = a.get("from_device") if isinstance(a, dict) else None
            if (
                isinstance(dev, str)
                and dev
                and dev != "?"
                and "error" not in a
            ):
                peer_devices.add(dev)
        if rep.get("complete") is True:
            succeeded += 1
        else:
            round_errors = rep.get("errors")
            failed_items = len(round_errors) if isinstance(round_errors, list) else 1
            failure = {
                "workspace": name,
                "error": "sync round incomplete",
                "failed_items": max(1, min(failed_items, 10_000)),
            }
            if isinstance(round_errors, list) and round_errors and all(
                isinstance(item, dict) and item.get("status") in {401, 402, 403}
                for item in round_errors
            ):
                failure["error"] = "cloud relay synchronization failed"
                failure["status"] = round_errors[0]["status"]
            errors.append(failure)
        for k in totals:
            totals[k] += int((rep.get("totals") or {}).get(k, 0) or 0)

    return {"at": time.time(), "workspaces": len(wss), "attempted": attempted,
            "succeeded": succeeded, "exported": exported,
            "peers": len(peer_devices), "added": totals["added"],
            "updated": totals["updated"], "unchanged": totals["unchanged"],
            "errors": errors}


@router.post("/sync/run")
async def sync_run():
    """Push this device's memories to the relay and pull every other device's — for every
    workspace. Backs the dashboard 'Sync now' button and requires a scoped cloud session."""
    from engraphis.backends.sync_relay import has_sync_token
    from engraphis.cloud_session import CloudSessionError, configured

    has_token = has_sync_token()
    try:
        has_cloud_session = configured(require_compute=False)
    except CloudSessionError as exc:
        # An unreadable cloud session must not strand installations that still authenticate
        # to the relay with a legacy sync token -- surface it only when there is no other
        # way in, otherwise fall through to the token path as before.
        if not has_token:
            status = exc.status if 400 <= exc.status <= 599 else 503
            raise HTTPException(status_code=status, detail={
                "error": "The saved cloud session is unavailable.",
                "upgrade_url": licensing.upgrade_url(),
            }) from None
        has_cloud_session = False
    if not has_token and not has_cloud_session:
        raise HTTPException(status_code=402, detail={
            "error": "Connect this installation to Engraphis Cloud before syncing.",
            "upgrade_url": licensing.upgrade_url()})

    svc = service()
    import asyncio
    summary = await asyncio.to_thread(_sync_all, svc)
    if summary["workspaces"] == 0:
        raise HTTPException(status_code=400,
                            detail={"error": "Nothing to sync yet — add a memory first."})
    _SYNC_STATE["last"] = summary
    # Promote a total authorization loss to the dashboard's recovery CTA.  Successful
    # empty/read-only workspaces still count as successes, so exported == 0 is not enough:
    # every attempted shared workspace must have failed with an authorization status, and
    # no different workspace error may be hidden behind the recovery prompt.
    authorization_statuses = {401, 402, 403}
    authorization_errors = [
        error for error in summary["errors"]
        if error.get("status") in authorization_statuses
    ]
    if (
        summary["attempted"] > 0
        and summary["succeeded"] == 0
        and len(authorization_errors) == summary["attempted"]
        and len(authorization_errors) == len(summary["errors"])
    ):
        first = authorization_errors[0]
        _record_authoritative_denial()
        recovery_url = licensing.account_url() if has_cloud_session else licensing.upgrade_url()
        raise HTTPException(status_code=first["status"], detail={
            "error": first["error"], "upgrade_url": recovery_url})
    return {"ok": not summary["errors"], "summary": summary}


class _SyncTokenReq(BaseModel):
    token: str = Field(..., min_length=24, max_length=8192)
    read_only: bool = False


@router.post("/sync/token")
def configure_sync_token(req: _SyncTokenReq):
    from engraphis.backends.sync_relay import (
        save_sync_read_only, save_sync_token, sync_read_only)
    env_token = os.environ.get("ENGRAPHIS_SYNC_TOKEN", "").strip()
    if env_token and not hmac.compare_digest(env_token, req.token.strip()):
        raise HTTPException(status_code=409, detail={
            "error": "sync token is managed by ENGRAPHIS_SYNC_TOKEN"})
    env_policy = os.environ.get("ENGRAPHIS_SYNC_READ_ONLY", "").strip()
    if env_policy and sync_read_only() != bool(req.read_only):
        raise HTTPException(status_code=409, detail={
            "error": "read-only policy is managed by ENGRAPHIS_SYNC_READ_ONLY"})
    try:
        with _sync_token_state_lock:
            # A partial update must fail toward no uploads. Persist a restrictive sentinel
            # before replacing the token; relax it only after token persistence succeeds.
            save_sync_read_only(True)
            if not env_token:
                save_sync_token(req.token, relay_origin=_relay_url())
            if not req.read_only:
                save_sync_read_only(False)
    except ValueError as exc:
        logger.info("sync token configuration rejected (%s)", type(exc).__name__)
        raise HTTPException(status_code=400,
                            detail={"error": "invalid sync token configuration"}) from None
    except OSError:
        raise HTTPException(status_code=503, detail={
            "error": "sync token state could not be persisted"})
    return {"configured": True, "read_only": bool(req.read_only),
            "token_managed_by_environment": bool(env_token),
            "read_only_managed_by_environment": bool(env_policy)}


@router.delete("/sync/token")
def remove_sync_token():
    from engraphis.backends.sync_relay import clear_sync_token, has_sync_token, sync_read_only
    try:
        with _sync_token_state_lock:
            clear_sync_token()
    except OSError:
        raise HTTPException(status_code=503, detail={
            "error": "sync token state could not be removed"})
    # An explicit deployment environment token cannot be removed by a dashboard file
    # operation. Report the effective state instead of claiming it disappeared.
    return {"configured": has_sync_token(), "read_only": sync_read_only()}
