# Agent Connect

The public Engraphis dashboard is a single-user local application. It does not mount Team
accounts, invitations, roles, seats, organization audit, or per-member token administration.
Those capabilities live in **Engraphis Team Cloud**.

## Local agents remain free

For one person on one machine, run the local MCP server. No hosted account is required:

```bash
pip install "engraphis[all]"
engraphis-init
claude mcp add engraphis -- engraphis-mcp
```

The local server exposes the same memory semantics while keeping the database on your machine.
It is Smart MCP by default: agents use the nine compact routine tools and discover/execute advanced
capabilities automatically when needed. There is no profile choice or manual escalation. If a
legacy client pins direct tool names, configure `engraphis-mcp-classic` instead.
Use `ENGRAPHIS_API_TOKEN` only when protecting a local HTTP surface; it is not a Team identity or
seat credential.

The dashboard opens automatically for any browser that can reach it. Its browser session is
established by a same-origin request; nobody signs in and nobody types the deployment token. The
deployment's network reachability is therefore the dashboard's boundary. Remote API and MCP
clients still supply their bearer credential. For a dashboard exposed to a network you do not
trust, set `ENGRAPHIS_BROWSER_AUTO_SESSION=0` and hand out one-time sign-in links instead: run
`engraphis-dashboard --link` on the server (single use, 15 minutes) and open the printed link;
it exchanges itself for a 12-hour browser session. Pro and Team account connection is a
separate, optional hosted-service flow.

## Local MCP over HTTP

For a local MCP client that requires HTTP rather than stdio, install the same `mcp` extra and run
the packaged loopback server:

```bash
pip install "engraphis[all]"
engraphis-mcp-http                 # Smart MCP at http://127.0.0.1:8711/mcp
# equivalent: engraphis mcp-http
```

`--transport sse` selects the legacy SSE transport. `--host` deliberately accepts loopback
addresses only: the standalone FastMCP transport does not carry the dashboard's authentication
middleware. Do not expose it through a LAN address or proxy. For a remote deployment, install
`engraphis[all]`, set a strong `ENGRAPHIS_API_TOKEN`, terminate TLS, and use the dashboard's
authenticated `/mcp` endpoint instead.

Use `engraphis-mcp-http --classic` only for an existing integration that requires the 36 direct
tool names. New integrations should keep the nine-tool Smart default.

When several desktop apps use the same local installation, they can share that running HTTP
service instead of loading a separate embedding model per app:

```bash
engraphis-mcp --connect http://127.0.0.1:8711/mcp
```

Configure each stdio client with command `engraphis-mcp` and arguments
`["--connect", "http://127.0.0.1:8711/mcp"]`. Start `engraphis-mcp-http` first and pin its
`ENGRAPHIS_DB_PATH` to the same database as the dashboard. The bridge accepts numeric loopback
HTTP URLs only, disables proxies and redirects, and forwards MCP session and protocol headers.
It requires the shared service to remain running. This avoids desktop initialization timeouts
and repeated model loads without changing the stored memories or embedding model.

A successful `engraphis_remember` returns a memory ID and resolved workspace/repo. Check
`prompt_eligible` and `review_state`: `stored: true` alone does not mean externally sourced
content is approved for prompt recall. Verify storage with `engraphis_get_memory`, and use the
same workspace/repo or returned `session_id` for subsequent recall. Memory saves require an
actual Engraphis tool call; connecting an app does not copy its entire chat history.

Engraphis documents and tests generic MCP transports; it does not claim client-specific support
unless that client has a maintained setup guide and integration test.

## Passive capture hooks: `engraphis hooks`

Optional lifecycle hooks give a coding agent memory without an explicit tool call:

- **Session briefing** (`SessionStart`): a bounded (1,200 characters by default) summary of
  approved, prompt-eligible memories for the current workspace and repository, injected into the
  first turn. Pending or quarantined memories are never included.
- **Passive capture** (`Stop`, or Cursor's `afterAgentResponse`): deterministic, offline
  extraction of durable statements (decisions, invariants, root causes, conventions) from the
  agent's last reply. Candidates carrying credentials are dropped (`--secret-mode redact` redacts
  them instead), exact repeats of anything already stored in the same scope, including retired
  memories, are skipped, and new candidates are staged as `source="passive-hook"` with
  `review_state="pending"`. They stay out of prompts until you approve them in the dashboard's
  write review.

Install, preview, or remove the hooks per client:

```bash
engraphis hooks install --client claude                # or: cursor, commandcode
engraphis hooks install --client claude --dry-run      # show the change, write nothing
engraphis hooks install --client claude --no-stop      # briefing only; removes the capture hook
engraphis hooks install --client claude --uninstall    # remove only the Engraphis entries
```

Run `--uninstall` for each client **before** `pip uninstall engraphis`: the installed hooks name
this installation's interpreter, and nothing removes them once the package is gone. A hook whose
interpreter has disappeared fails on every session until its entry is deleted.

| Client | File written | Events | Command form |
|---|---|---|---|
| Claude Code | `~/.claude/settings.json` (`$CLAUDE_CONFIG_DIR/settings.json` when set) | `SessionStart`, `Stop` | exec form (`command` + `args`, no shell); the `Stop` capture runs with `"async": true` |
| Cursor | `~/.cursor/hooks.json`; `./.cursor/hooks.json` with `--project` | `sessionStart`, `afterAgentResponse` | PowerShell `&` call operator on Windows, POSIX quoting elsewhere; `timeout` 10 s |
| Command Code | `~/.commandcode/settings.json` (`COMMANDCODE_SETTINGS_PATH` when set) | `SessionStart`, `Stop` | an unquoted command that runs unchanged in cmd.exe, PowerShell, Git Bash and sh |

`--settings PATH` targets any other file. Command Code's `SessionStart` briefing is skipped when
the MCP-backed hook from `scripts/install_cc_hook.py` is already present, so a session is never
briefed twice. Because Command Code's shell is not documented, its command must need no quoting at
all: on Windows an interpreter path containing spaces is rewritten to its 8.3 short name, and the
installer refuses the path when the volume has none.

The installer reads the existing file, changes only Engraphis entries (identified by their command
signature, never by an extra key that a strict settings schema would reject), and leaves every
other hook as it was. Before each change it copies the previous file to
`<file>.bak-engraphis-<UTC timestamp>`; a reinstall that changes nothing writes nothing. Settings
files reached through a symlink or an NTFS junction are refused. The installer also refuses to pin
hooks to an interpreter inside a uv/uvx cache, which uv may delete at any time; install Engraphis
into a persistent environment (for example `uv tool install "engraphis[all]"`) or pass `--force`.

The hooks open the same database as the MCP server: `ENGRAPHIS_DB_PATH` from the host process
environment or from the owner-private `~/.engraphis/config.env` (or the file named by
`ENGRAPHIS_ENV_FILE`); Engraphis never searches the working directory for a `.env` file. A
variable exported only in an interactive shell may not reach a desktop agent, so set it in
`config.env`. `install` prints the database path it resolved and warns when that file does not
exist yet; until it does, the hooks stay silent and never create it.

Installed hooks run with `--hook-mode`, which fails open: every outcome exits 0 (a Claude Code
`Stop` hook that exited 2 would keep the agent from stopping), unknown or stale arguments are
ignored, and an error prints only its exception type to stderr. Hook mode never downloads a model
(`HF_HUB_OFFLINE=1`), waits at most 500 ms for a database lock, settles repeated facts on a plain
SQLite read before loading any embedding model, and ends itself after 8 seconds
(`ENGRAPHIS_HOOK_DEADLINE_SECONDS` overrides this, up to 60), below the 10-second timeout written
into each entry.

## Advisory decisions (Jev)

Engraphis exposes its advisory decision engine as a discovered capability rather than a direct
Smart tool. Call `engraphis_discover_actions(task="advisory decision")`, confirm the returned
canonical action is `decide`, then run it through `engraphis_execute_action` with its
`schema_digest`; local heuristics answer by default. Connected Pro and Team accounts (paid and
trial) automatically use included managed Jev (up to 250 calls per person per day) whenever
`ENGRAPHIS_DECISION_BACKEND` is unset, or you can set `ENGRAPHIS_DECISION_BACKEND=byok|managed`
explicitly (`none` or `local` opts out). Remote calls always require per-call opt-in
(`allow_remote=true` plus a `public` or `internal` classification). Decisions are advice: they
never authorize a command, change memory, or certify completion.

A standalone Jev surface is also available for harnesses that want it:
[jev-decision](https://github.com/Coding-Dev-Tools/jev-decision) provides `jev`/`jev-mcp` with
`jev_decide`, `jev_guard_command`, `jev_verify_completion`, `jev_read_evidence`,
`jev_prune_output`, and `jev_status`, a shared daily budget ledger, and an optional
escalate-only pre-tool shell guard. Its harness entries reference a credential environment
variable; never paste the key into a configuration file. Engraphis keeps its own provider key in
`~/.engraphis/config.env`.

## Host-owned conversation history

An SDK or HTTP host that already owns the conversation transcript can call
`POST /api/adaptive-context`. It accepts `query`, `history`, scope, and token-budget fields and
returns either a bounded history slice or grounded retrieved context. This is deliberately an
HTTP API, not an MCP tool: models should not receive or call it. Smart MCP does not require native
deferred `tool_search`; a client that explicitly supports that OpenAI feature may use it as an
additional optimization, never as a requirement.

## Connect through Team Cloud

Use the official hosted dashboard when several people or remote agents need one managed
organization:

1. The organization owner starts Team or purchases a subscription in Engraphis Cloud.
2. The owner invites named members and assigns roles in the hosted dashboard.
3. An organization owner or admin generates a one-time **connect token** (`engr_ct_…`) for
   their own connected machine. The account portal shows the exact command to run.
4. That owner or admin runs the command on the machine being connected (see below).
5. The hosted service rechecks organization membership, role, scopes, entitlement version, and
   workspace binding on every request.

Members consume named seats; devices do not. Disabling a member or releasing their seat revokes
their hosted access without distributing an account-wide license key.

The hosted onboarding flow provides the exact endpoint and client snippet for the member's
organization. Do not substitute the URL of a public self-hosted image: that image intentionally
has no Team identity backend.

## Connect a machine: `engraphis connect`

Copy the command from your account portal and run it on the machine you are connecting:

```bash
engraphis connect --token engr_ct_...
```

Before redeeming a short-lived token, you can validate the configured control/compute endpoints
and the private session-file path without reading, sending, or storing any credential:

```bash
engraphis connect --preflight --control-url https://api.engraphis.com
```

This local preflight validates endpoint safety and DNS resolution plus session-file storage. It
does not make an authenticated request and cannot verify private-service membership, billing,
token validity, seats, roles, or workspace access; redeeming the portal-issued token remains the
real integration step.

That redeems the token against `POST /v1/devices/connect` on the control plane and writes the
owner-only session file `~/.engraphis/cloud_session.json` (mode `0600`). The dashboard, the MCP
server, and Cloud Sync all read that file, so no environment secret is needed afterwards. The
saved control and compute URLs are bound to that rotating credential family: later environment
changes cannot redirect its bearer credentials. Reconnect with a fresh portal token to change
either endpoint. Rerun `engraphis connect` on every machine you want connected.

Useful options:

| Option | Effect |
| --- | --- |
| `--token -` | Read the token from stdin, so it never enters shell history. |
| `--preflight` | Validate endpoints and session storage without a token or control-plane HTTP request. |
| `--workspace WS_ID` | Bind this device to a single workspace. |
| `--label TEXT` | Name this installation in your account portal. |
| `--device-name TEXT` | Override the device name (defaults to the hostname). |
| `--control-url URL` | Select the control plane for a new connection/preflight; reconnect to change a saved credential family's endpoint. |
| `--compute-url URL` | Select managed compute for a new connection (also `ENGRAPHIS_CLOUD_COMPUTE_URL`); reconnect to change it later. |
| `--enable-managed-jev` | Explicitly write `ENGRAPHIS_DECISION_BACKEND=managed` into `~/.engraphis/config.env` after connecting (Pro/Team paid and trial sessions auto-activate when unset). |
| `--enable-managed-llm` | Explicitly write `ENGRAPHIS_LLM_PROVIDER=managed`, `ENGRAPHIS_EXTRACTOR=llm_structured`, and `ENGRAPHIS_LLM_AUTO_EXTRACT=1` into `~/.engraphis/config.env` after connecting (Pro/Team paid and trial sessions auto-activate when unset). |
| `--verify` | Verify the connected Cloud session and query managed Jev (250/day) and included AI LLM (100/day) allowances after connecting. |
| `--verify-only` | Verify an already-connected Cloud session and read managed Jev and included AI LLM allowances without redeeming a new token. |
| `--json` | Print a redacted, machine-readable summary. |

The summary accepts only bounded, printable metadata from the documented response shape.
Credentials, malformed nested values, and terminal-control text are never echoed to terminal or
JSON output.

The same command is installed as `engraphis-connect`, matching the other `engraphis-*` scripts.

Connect tokens are **single-use and short-lived**. The service answers every refusal, whether expired,
already redeemed, or never valid, with the same `401`, so the client reports all three
possibilities and the fix is always the same: generate a new token in the account portal. A `402`
means the subscription itself has lapsed; fix billing rather than the token.

Because the token is single-use, the client checks that it can actually write the session file
*before* redeeming it. If the state directory is not writable, or `cloud_session.json` has been
replaced by a symlink, a hard link, or a directory, the command fails immediately, names the path
to fix, and sends nothing. Your token is untouched, so you can correct the path and rerun the
same command rather than issuing a new token.

The token is a credential. It is sent in the request body and nowhere else; it is never
printed, never logged, and never written to disk. What *is* written is the rotating refresh
credential the service returns, which is why the session file is owner-only.

The command also mints a stable per-installation identity at `~/.engraphis/client_identity.json`
(random ULIDs, not a hardware fingerprint) so reconnecting the same machine updates the existing
installation instead of registering a new device every time. Both files honour
`ENGRAPHIS_STATE_DIR`; a distinct state directory is a distinct installation.

## Credential lifecycle

Hosted access uses short-lived access tokens plus rotating refresh credentials. A refresh family
has an absolute lifetime and rotation never extends it. Only credential hashes are stored by the
service; the raw replacement is returned once and must be kept in an owner-only local state file
or secrets manager.

Customer-side environment variables are documented in [`.env.example`](../.env.example). Values
come from the process environment or the owner-private `~/.engraphis/config.env`; an explicit
`ENGRAPHIS_ENV_FILE` must be an absolute owner-private regular file. Engraphis never searches the
working directory for `.env`. Prefer the `~/.engraphis/cloud_session.json` that
`engraphis connect --token` writes over long-lived environment secrets: it holds a rotating
credential, is owner-only, and keeps its bound endpoints and replacement credential up to date.
Environment secrets are for non-interactive deployments that cannot run the connect command.

## Trial and grace

The no-card trial starts after email confirmation and lasts **7 active days for Pro or 14 active days for Team**.
`workspace_write_grace` is a private-control-plane account-continuity state capped at **24
hours**. It never extends the trial, hosted agent access, Team membership, seats, Cloud Sync, or
managed compute, and it does not restrict the free local MCP server.

## Security notes

- Use only the HTTPS endpoint shown by the official hosted dashboard.
- Never put refresh credentials, access tokens, or account keys in a repository or support log.
- Bind every hosted credential to the intended organization and workspace.
- Give automation the minimum scopes it needs and revoke unused devices.
- Keep local and hosted responsibilities clear: the public client transports authorized
  requests; the private control plane owns identity, seats, policy, and revocation.

See [Licensing](LICENSING.md) for the source/service boundary and [Cloud Sync](SYNC.md) for the
relay client contract.
