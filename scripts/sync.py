#!/usr/bin/env python3
"""Cloud sync as a local command — your machine, your folder, your keys.

Point two or more devices at one shared folder (Dropbox / iCloud / OneDrive /
Syncthing / a network drive / a git repo) and sync your Engraphis memory store
across all of them, with deterministic conflict resolution — no "conflicted copy"
files, no lost notes. Examples::

    # Preview what a sync would change (recommended first run — never writes)
    python -m scripts.sync --db engraphis.db --workspace acme --remote "D:/Dropbox/engraphis" --dry-run

    # Sync for real: publish this device's snapshot, pull + merge every other device's
    python -m scripts.sync --db engraphis.db --workspace acme --remote "D:/Dropbox/engraphis"

Schedule it (cron)::      */15 * * * *  cd /path/to/repo && python -m scripts.sync --db engraphis.db --workspace acme --remote ~/Dropbox/engraphis
Schedule it (Windows)::   schtasks /Create /SC MINUTE /MO 15 /TN EngraphisSync /TR "python -m scripts.sync --db C:\\path\\engraphis.db --workspace acme --remote C:\\Users\\me\\Dropbox\\engraphis"

Shared-folder sync is a local transport. Managed-relay sync uses a scoped, expiring token;
the private cloud service is the sole authority for hosted entitlement and access.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit

from engraphis.config import DEFAULT_RELAY_URL, settings
from engraphis.core.engine import MemoryEngine
from engraphis.core.sync import MAX_SYNC_GENERATION, SyncEngine, SyncError
from engraphis.service import MemoryService


def _service(db_path: str) -> MemoryService:
    """Open the operational database through the configured application factory."""
    return MemoryService.create(
        db_path,
        embed_model=settings.embed_model or None,
        embed_revision=getattr(settings, "embed_revision", "") or None,
        require_immutable_models=bool(getattr(settings, "require_immutable_models", False)),
        embed_dim=settings.embed_dim or 384,
        vector_backend=settings.vector_backend,
        rerank_model=getattr(settings, "rerank_model", "") or None,
        rerank_revision=getattr(settings, "rerank_revision", "") or None,
    )


def _relay_origin(value: object) -> str:
    """Return a comparison-only canonical origin without reflecting a supplied URL."""
    try:
        parsed = urlsplit(str(value or "").strip())
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            return ""
        # Force parsing of a malformed port before credentials are considered.
        _ = parsed.port
        return "%s://%s" % (parsed.scheme.lower(), parsed.netloc.lower())
    except ValueError:
        return ""

def _open_read_only(db_path: str) -> sqlite3.Connection:
    """Open an existing database strictly read-only; never create or migrate it."""
    pos = quote(str(Path(db_path).absolute()).replace("\\", "/"), safe="/:")
    conn = sqlite3.connect("file:%s?mode=ro" % pos, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _try_value(conn: sqlite3.Connection, sql: str, params: tuple = ()):
    try:
        row = conn.execute(sql, params).fetchone()
    except sqlite3.Error:
        return None
    return None if row is None else row[0]


def _checkpoint_key(workspace_id: str, repo_id, device_id: str) -> str:
    """Mirror SyncEngine._checkpoint_key so --status reads the exact local cursor."""
    scope = hashlib.sha256(
        (str(workspace_id) + "\0" + str(repo_id or "")).encode("utf-8")
    ).hexdigest()[:24]
    device = hashlib.sha256(device_id.encode("utf-8")).hexdigest()[:24]
    return "sync_snapshot:%s:%s" % (scope, device)


def _scoped_counts(
    conn: sqlite3.Connection, workspace_id: str, *,
    repo_id: str | None = None,
) -> tuple[int | None, int | None]:
    """Count memories and tombstones for the requested status scope.

    A resolved ``--repo`` scopes both counts to that repository's rows so a
    sibling repository's data is never reported; without ``--repo`` the whole
    workspace is counted.
    """
    memory_sql = "SELECT COUNT(*) FROM memories WHERE workspace_id=?"
    tombstone_sql = "SELECT COUNT(*) FROM memory_tombstones WHERE workspace_id=?"
    params: tuple = (workspace_id,)
    if repo_id is not None:
        memory_sql += " AND repo_id=?"
        tombstone_sql += " AND repo_id=?"
        params = (workspace_id, repo_id)
    return (
        _try_value(conn, memory_sql, params),
        _try_value(conn, tombstone_sql, params),
    )


def _status(args: argparse.Namespace) -> int:
    """Print LOCAL sync state only: no network I/O, no writes, always exit 0.

    Reads the ``sync_state`` table directly instead of going through
    MemoryService/Store, because opening the store would create or migrate an
    absent database and ``Store.device_id()`` mints a device id when missing —
    both mutations a status query must never perform. Fields that genuinely do
    not exist locally are omitted rather than fabricated.
    """
    lines: list = []
    found = False
    try:
        conn = _open_read_only(args.db)
    except (OSError, ValueError, sqlite3.Error):
        conn = None
    if conn is not None:
        try:
            ws_row = _try_value(
                conn, "SELECT id FROM workspaces WHERE name=?", (args.workspace,))
            device_id = _try_value(
                conn, "SELECT value FROM sync_state WHERE key='device_id'")
            lines.append("db: %s" % Path(args.db).absolute())
            lines.append("workspace: %s" % args.workspace)
            if ws_row is not None:
                found = True
                repo_id = None
                if args.repo:
                    repo_id = _try_value(
                        conn,
                        "SELECT id FROM repos WHERE workspace_id=? AND name=?",
                        (ws_row, args.repo),
                    )
                repo_missing = bool(args.repo) and repo_id is None
                if device_id:
                    lines.append("device_id: %s" % device_id)
                if device_id and not repo_missing:
                    # The workspace checkpoint may only stand in for the
                    # requested scope while that scope exists locally.
                    raw = _try_value(
                        conn,
                        "SELECT value FROM sync_state WHERE key=?",
                        (_checkpoint_key(ws_row, repo_id, device_id),),
                    )
                    try:
                        ckpt = json.loads(raw) if isinstance(raw, str) else None
                        generation = ckpt["generation"]
                        state_hash = ckpt["state_hash"]
                    except (KeyError, TypeError, ValueError, RecursionError):
                        generation, state_hash = None, None
                    if (
                        isinstance(generation, int)
                        and not isinstance(generation, bool)
                        and 1 <= generation <= MAX_SYNC_GENERATION
                        and isinstance(state_hash, str)
                        and re.fullmatch(r"[0-9a-f]{64}", state_hash)
                    ):
                        lines.append("last_generation: %d" % generation)
                        lines.append("last_state_hash: %s" % state_hash)
                if repo_missing:
                    # --repo named a repository this workspace does not have:
                    # report an explicitly empty scope rather than letting the
                    # workspace checkpoint describe it.
                    lines.append("repo: %s (not found locally)" % args.repo)
                    memories, tombstones = 0, 0
                else:
                    memories, tombstones = _scoped_counts(
                        conn, ws_row, repo_id=repo_id,
                    )
                if memories is not None:
                    lines.append("memories: %d" % memories)
                if tombstones is not None:
                    lines.append("tombstones: %d" % tombstones)
            from engraphis.team_delta import read_team_delta_status_entries

            for entry in read_team_delta_status_entries(conn, args.workspace, repo=args.repo):
                found = True
                lines.append(
                    "team_delta: origin=%s cursor=%s tombstone_since=%d"
                    % (entry["origin"], entry["cursor"] or "<start>", entry["tombstone_since"])
                )
        finally:
            conn.close()
    remote = args.remote
    relay = args.relay or settings.relay_url
    if remote:
        lines.append("remote: %s" % remote)
    if relay:
        lines.append("relay: %s" % relay)
    if not found:
        print("no local sync state")
        return 0
    print("\n".join(lines))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Sync an Engraphis workspace across devices.")
    ap.add_argument("--db", required=True, help="Path to the v2 database file.")
    ap.add_argument("--workspace", required=True, help="Workspace name to sync.")
    # Pick exactly one transport: a shared folder (self-hosted, free) or the managed relay.
    ap.add_argument("--remote", metavar="DIR",
                    help="Shared folder both devices can see (Dropbox/iCloud/Syncthing/…).")
    ap.add_argument("--relay", "--relay-url", dest="relay", nargs="?", const="",
                    metavar="URL",
                    help="Managed cloud relay root (e.g. https://relay.engraphis.com). "
                         "Bare --relay uses ENGRAPHIS_RELAY_URL. Mutually exclusive with --remote.")
    ap.add_argument("--team", "--team-url", dest="team", nargs="?", const="",
                    metavar="URL",
                    help="Hosted Team API root for incremental delta sync. "
                         "Bare --team uses ENGRAPHIS_TEAM_URL. Mutually exclusive with --remote and --relay.")
    ap.add_argument("--propose", action="store_true",
                    help="With --team, also push eligible local candidates to the Team review queue.")
    ap.add_argument("--propose-source", default="passive-hook",
                    help="Source filter for --team --propose (default: passive-hook; use 'all' for any eligible source).")
    # Credentials and the long-lived workspace E2EE key must not appear in argv,
    # process listings, shell history, terminal scrollback, or exception reprs. Relay
    # credentials come from owner-only state/cloud session or the origin-bound
    # ENGRAPHIS_SYNC_TOKEN environment pair; the E2EE key comes from
    # ENGRAPHIS_SYNC_E2EE_KEY (normally injected by a secrets manager).
    ap.add_argument("--read-only", action="store_true",
                    help="Pull only; required for a viewer token without sync:write.")
    ap.add_argument("--repo", default=None, help="Restrict the sync to one repo name.")
    ap.add_argument("--dry-run", action="store_true",
                    help="Report what would change; write nothing (locally or to the remote).")
    ap.add_argument("--status", action="store_true",
                    help="Print local sync state only; no network I/O, no writes.")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if any(
        item == flag or item.startswith(flag + "=")
        for item in raw_argv
        for flag in ("--relay-token", "--relay-e2ee-key", "--team-token")
    ):
        print(
            "error: relay and team secrets must be provided through owner-only state or "
            "the documented environment channels",
            file=sys.stderr,
        )
        return 2

    args = ap.parse_args(raw_argv)
    if args.status:
        return _status(args)

    # Exactly one transport must be selected.
    use_relay = args.relay is not None
    use_team = args.team is not None
    selected_transports = int(bool(args.remote)) + int(use_relay) + int(use_team)
    if selected_transports != 1:
        print("error: choose exactly one of --remote <folder>, --relay [<url>], or --team [<url>]",
              file=sys.stderr)
        return 2
    if args.propose and not use_team:
        print("error: --propose is only valid with --team", file=sys.stderr)
        return 2

    if use_team:
        return _sync_team(args)
    service = _service(args.db)
    try:
        return _sync(args, service.engine, use_relay=use_relay)
    finally:
        service.close()


def _team_session_token_provider(workspace: str):
    """Return a callable minting a workspace-bound access token from the cloud session.

    The Team runtime verifies the same issuer and audience as the control plane that
    mints these tokens; they live minutes, so the caller refreshes once on HTTP 401.
    """
    from engraphis.cloud_session import CloudSessionError, access_for_workspace
    from engraphis.team_delta import TeamDeltaError

    def provide() -> str:
        try:
            token, _organization, _compute = access_for_workspace(
                workspace, require_compute=False
            )
        except CloudSessionError as exc:
            raise TeamDeltaError(
                "no Team credential: set ENGRAPHIS_TEAM_TOKEN and "
                "ENGRAPHIS_TEAM_TOKEN_ORIGIN, or connect this installation to "
                f"Engraphis Cloud (engraphis-connect). {exc}"
            ) from None
        return token

    return provide


def _team_credentials(team_url: str, workspace: str):
    """Resolve ``(bearer, refresh_provider)`` for a Team URL, or raise ``TeamDeltaError``.

    ``ENGRAPHIS_TEAM_TOKEN`` is static and must be bound to the target origin by
    ``ENGRAPHIS_TEAM_TOKEN_ORIGIN``. Without it, a cloud-session access token is used,
    and only for the canonical Team edge or an origin the operator bound explicitly.
    """
    from engraphis.team_delta import (
        DEFAULT_TEAM_URL,
        TeamDeltaError,
        _validated_bearer,
        canonical_origin,
        validate_team_origin_binding,
    )

    bound_origin = os.environ.get("ENGRAPHIS_TEAM_TOKEN_ORIGIN")
    static_token = os.environ.get("ENGRAPHIS_TEAM_TOKEN", "").strip()
    if static_token:
        validate_team_origin_binding(team_url, bound_origin)
        return _validated_bearer(static_token), None
    if bound_origin and bound_origin.strip():
        validate_team_origin_binding(team_url, bound_origin)
    elif canonical_origin(team_url) != canonical_origin(DEFAULT_TEAM_URL):
        raise TeamDeltaError(
            "a custom Team URL needs ENGRAPHIS_TEAM_TOKEN_ORIGIN (and usually "
            "ENGRAPHIS_TEAM_TOKEN); cloud-session credentials are only sent to "
            f"{DEFAULT_TEAM_URL} unless that origin is bound explicitly"
        )
    provider = _team_session_token_provider(workspace)
    return _validated_bearer(provider()), provider


def _team_warnings(pull_report: dict) -> list[str]:
    warnings = []
    blocked = int(pull_report.get("blocked_items") or 0)
    applied = sum(int(pull_report.get(key) or 0) for key in ("added", "updated", "unchanged"))
    if blocked and not applied:
        warnings.append(
            f"warning: all {blocked} pulled Team item(s) were blocked locally "
            "(missing approval or sensitivity attestation, repo mismatch, secret, or "
            "poisoning signal); nothing was cached"
        )
    if pull_report.get("has_more"):
        warnings.append(
            "warning: more Team changes remain after this run; run engraphis-sync --team "
            "again to continue from the saved cursor"
        )
    return warnings


def _sync_team(args: argparse.Namespace) -> int:
    from engraphis.backends.sync_relay import sync_read_only
    from engraphis.team_delta import (
        TeamDeltaError,
        pull_team_delta,
        push_team_proposals,
        resolve_team_url,
    )

    try:
        team_url = resolve_team_url(args.team)
    except (TeamDeltaError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    read_only = bool(args.read_only or sync_read_only())
    if args.propose and read_only:
        print(
            "error: --propose cannot run while --read-only or device read-only sync policy is active",
            file=sys.stderr,
        )
        return 2

    try:
        team_bearer, refresh_bearer = _team_credentials(team_url, args.workspace)
    except (TeamDeltaError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    service = _service(args.db)
    propose_report = None
    propose_error = None
    try:
        try:
            pull_report = pull_team_delta(
                service,
                workspace=args.workspace,
                team_url=team_url,
                bearer=team_bearer,
                repo=args.repo,
                dry_run=args.dry_run,
                refresh_bearer=refresh_bearer,
            )
        except (TeamDeltaError, ValueError) as exc:
            print(f"error: team delta sync failed: {exc}", file=sys.stderr)
            return 2
        if args.propose:
            try:
                propose_report = push_team_proposals(
                    service,
                    workspace=args.workspace,
                    team_url=team_url,
                    bearer=team_bearer,
                    repo=args.repo,
                    source_filter=args.propose_source,
                    dry_run=args.dry_run,
                    refresh_bearer=refresh_bearer,
                )
            except (TeamDeltaError, ValueError) as exc:
                propose_error = str(exc)
    finally:
        service.close()

    # The pull already changed local state, so report it even when the push failed.
    combined: dict = {"pull": pull_report}
    if propose_report is not None:
        combined["propose"] = propose_report
    elif propose_error is not None:
        combined["propose"] = {"mode": "team_delta_propose", "error": propose_error}
    print(json.dumps(combined, indent=2))
    for warning in _team_warnings(pull_report):
        print(warning, file=sys.stderr)
    if propose_error is not None:
        print(f"error: team proposal push failed: {propose_error}", file=sys.stderr)
        return 2
    if pull_report.get("tombstone_errors", 0) > 0 or (
        propose_report is not None and propose_report.get("failed_proposals", 0) > 0
    ):
        return 1
    return 0


def _sync(args: argparse.Namespace, engine: MemoryEngine, *,
          use_relay: bool) -> int:
    # Local folder sync needs no commercial authority. The managed relay checks its scoped
    # cloud token server-side for organization, workspace, expiry, scopes, and entitlement.
    from engraphis.backends.sync_relay import RelayError, has_sync_token, sync_read_only
    relay_token = None

    wid_row = engine.store.conn.execute(
        "SELECT id, settings FROM workspaces WHERE name=?", (args.workspace,)).fetchone()
    if not wid_row:
        print(f"error: no workspace named '{args.workspace}' in {args.db}", file=sys.stderr)
        return 2
    rid = None
    if args.repo:
        rid_row = engine.store.conn.execute(
            "SELECT id FROM repos WHERE workspace_id=? AND name=?",
            (wid_row["id"], args.repo)).fetchone()
        if not rid_row:
            print(f"error: no repo named '{args.repo}' in workspace '{args.workspace}'",
                  file=sys.stderr)
            return 2
        rid = rid_row["id"]

    from engraphis.backends.sync_folder import get_transport

    if use_relay:
        # Fail CLOSED before an off-device upload. This mirrors the service
        # authorization boundary: unreadable settings must never silently turn a
        # possibly-personal folder into a shared one.
        try:
            workspace_settings = json.loads(wid_row["settings"] or "{}")
        except (TypeError, ValueError, RecursionError):
            workspace_settings = None
        if not isinstance(workspace_settings, dict):
            print(
                "error: workspace settings are unreadable; refusing to upload to the "
                "shared-account relay (the folder could be marked personal)",
                file=sys.stderr,
            )
            return 2
        visibility = workspace_settings.get("visibility")
        if visibility == "personal":
            print(
                "error: personal workspaces are device-local and cannot be uploaded "
                "to the shared-account relay",
                file=sys.stderr,
            )
            return 2
        if visibility not in (None, "shared"):
            print(
                "error: workspace visibility is invalid; refusing to upload to the "
                "shared-account relay",
                file=sys.stderr,
            )
            return 2
        relay_url = args.relay or settings.relay_url
        if not relay_url:
            print("error: --relay needs a URL — pass --relay <url> or set ENGRAPHIS_RELAY_URL",
                  file=sys.stderr)
            return 2
        target_origin = _relay_origin(relay_url)
        canonical_origin = _relay_origin(DEFAULT_RELAY_URL)
        env_token = os.environ.get("ENGRAPHIS_SYNC_TOKEN")
        if env_token:
            configured_origin = _relay_origin(
                os.environ.get("ENGRAPHIS_SYNC_TOKEN_ORIGIN")
            )
            if not configured_origin or configured_origin != target_origin:
                print(
                    "error: configured relay credential is not bound to this relay origin",
                    file=sys.stderr,
                )
                return 2
            relay_token = env_token
        if not relay_token and not has_sync_token():
            if not target_origin or target_origin != canonical_origin:
                print(
                    "error: custom relay needs ENGRAPHIS_SYNC_TOKEN and "
                    "ENGRAPHIS_SYNC_TOKEN_ORIGIN",
                    file=sys.stderr,
                )
                return 2
            from engraphis.cloud_session import CloudSessionError, access_for_workspace
            try:
                relay_token, _, _ = access_for_workspace(
                    args.workspace, require_compute=False)
            except CloudSessionError as exc:
                print(f"error: cloud sync is not connected. {exc}", file=sys.stderr)
                return 2
        # Namespace the relay by workspace NAME (not the per-device local id) so every
        # device on the account lands in one bucket; account isolation is enforced
        # server-side by the scoped token owner through the hosted relay protocol.
        try:
            transport = get_transport(
                "relay",
                base_url=relay_url,
                workspace_id=args.workspace,
                access_token=relay_token,
                e2ee_key=os.environ.get("ENGRAPHIS_SYNC_E2EE_KEY"),
            )
        except (RelayError, ValueError) as exc:
            # A custom URL may contain credentials or signed query parameters. The
            # validator's fixed reason is actionable without reflecting the endpoint.
            print(f"error: could not open relay: {exc}", file=sys.stderr)
            return 2
    else:
        try:
            # A dry run must not create an absent shared folder merely by opening its
            # transport.  FolderTransport treats a missing non-creating root as empty.
            transport = get_transport("folder", root=args.remote, create=not args.dry_run)
        except (ValueError, OSError) as exc:
            print(f"error: could not open sync folder '{args.remote}': {exc}", file=sys.stderr)
            return 2

    sync_device_id = None
    if args.dry_run:
        # SyncEngine normally mints and persists the database's stable device id at
        # construction. A preview must not perform even that local metadata write.
        from engraphis.core import ids
        sync_device_id = engine.store.get_sync_state("device_id") or ids.new_id("device")
    engine_sync = SyncEngine(engine.store, embedder=engine.embedder,
                             vector_index=engine.index, device_id=sync_device_id)
    # Honor the same durable, fail-closed device policy as dashboard auto-sync. This
    # matters for member/admin tokens too: a device explicitly configured download-only
    # must not silently regain upload authority merely because this CLI runs after a
    # process restart.
    read_only = bool(args.read_only or (use_relay and sync_read_only()))
    try:
        report = engine_sync.sync(
            transport,
            wid_row["id"],
            repo_id=rid,
            dry_run=args.dry_run,
            push=not read_only,
        )
    except (RelayError, SyncError, ValueError) as exc:
        print(f"error: relay sync failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))

    t = report["totals"]
    complete = report.get("complete") is not False
    if complete:
        verb = "would sync" if args.dry_run else "synced"
    else:
        verb = "would be incomplete" if args.dry_run else "incomplete"
    print(
        f"{verb}: {'read-only · ' if report.get('read_only') else ''}"
        f"exported {report['exported_memories']} memories · "
        f"pulled {report['peers_applied']} peer(s) · "
        f"+{t['added']} new, {t['updated']} updated, {t['unchanged']} unchanged, "
        f"+{t['links_added']} links"
        + (
            f" · {t['conflicts_preserved']} conflicts preserved"
            if t.get("conflicts_preserved") else ""
        )
        + (f" · {t['rejected']} rejected" if t.get("rejected") else ""),
        file=sys.stderr,
    )
    return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
