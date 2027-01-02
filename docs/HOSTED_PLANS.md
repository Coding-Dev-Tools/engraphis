# Local and hosted plans

## Local, free software

The local memory engine, dashboard, MCP server, and manual consolidation are Apache-2.0 and free.
They run on your machine and do not require a cloud account.

## Hosted services

Pro and Team offer Engraphis hosted services under the approved plan terms. The private control plane
contains the sync, analytics, automation, billing, account management, and Team identity
implementations; those server implementations are not part of this repository. The table below
describes included plan capabilities, not verified current deployment or customer entitlement.
Actual hosted activation and use require the appropriate account entitlement and deployed service
and provider configuration. The free local core is independent of hosted availability.

| | Free | Pro: $10/month or $100/year | Team: $20/seat/month or $200/seat/year |
|---|---|---|---|
| Local dashboard, memory engine, and MCP tools | Yes | Yes | Yes |
| Local version history, graph, and manual consolidation | Yes | Yes | Yes |
| Local workspace export | Yes | Yes | Yes |
| Included Managed AI LLM | Optional BYOK | Included managed AI LLM: up to 100 calls per eligible person per day (active paid and trial), subject to service activation | Included managed AI LLM: up to 100 calls per eligible named seat per day (active paid and trial); no shared pool |
| Advisory Jev decisions | Local heuristics; optional BYOK | Included managed Jev: up to 250 calls per eligible person per day (active paid and trial), subject to service activation | Included managed Jev: up to 250 calls per eligible named seat per day (active paid and trial); no shared pool |
| Hosted Cloud Sync, Analytics, and managed automation | | Included, subject to activation | Included, subject to activation |
| Private account and billing support | | Account help route | Account help route |
| Team account roster, roles, named seats, invitations, and activity | | | Included, subject to activation |
| Per-user agent and sync tokens | | | Included, subject to activation |

The Team activity capability covers selected account events for current owners and admins when enabled.
Shared hosted Team memory and hosted MCP are currently `not_yet_available`.

Review Pro trial or manage an account in the [Engraphis account portal](https://api.engraphis.com/account?plan=pro&interval=monthly&utm_source=engraphis&utm_medium=docs&utm_campaign=pro_conversion&utm_content=hosted_plans_pricing#billing).

For a shared Team workflow, [request written Founding Team Pilot scope](https://engraphis.com/team).
The separate proposed five-seat, $1,000/year pilot requires accepted written scope and verified runtime
before invoicing. Do not subscribe for shared recall before that confirmation. For account or billing
help, use [private account support](https://api.engraphis.com/support); a support request receipt is not
confirmation of delivery or operator response.

When enabled, Managed Automation is designed to schedule consolidation and dreaming proposals. Results require
review and never automatically rewrite the local database; local governance tools
apply the changes you choose.

## Included Managed AI LLM (100 calls/day)

The approved terms for every legitimate Pro user and each eligible Team named seat (including paid viewers) with an active paid or trial entitlement include up to **100 AI LLM calls per person per day** via Engraphis Cloud's managed AI LLM. Use requires the deployed managed service and its provider configuration. No personal API key is needed for the included route, and no overage is charged under these terms. The allowance does not establish live hosted meter behavior.

Connect your client with `engraphis connect --token <CONNECT_TOKEN>`, or paste the token into **Connect with token** under Manage > Plans & billing in the dashboard. When both hosted services are enabled and the account has the applicable entitlements, client settings can select the 100/day managed AI LLM and 250/day managed Jev decision allowances. These capabilities are designed to support the following workflows:

- **Capture distillation and knowledge-graph relations:** Ingested session notes and documents are distilled into clean atomic facts, entities, keywords, and knowledge-graph relations (`llm_structured`) so later recalls are sharper without manual tagging.
- **Cited proactive briefings and grounded Q&A:** `engraphis_proactive_context(synthesize=True)` and `engraphis_grounded_recall(synthesize=True)` can produce concise, cited summaries drawn from your local memories when synthesis is enabled.
- **Contradiction and retention intelligence:** Paired with 250 managed Jev calls per person per day, your agent can screen risky commands, classify contradictory facts, verify evidence support, and prioritize what should stay durable.
- **Smart sleep-time consolidation and thoughts:** `engraphis_consolidate(structured=True)` and thought synthesis merge overlapping episodic notes into higher-signal semantic digests ready for review.
- **Local processing and daily cap:** The local core remains usable offline; deterministic local processing is available independently of hosted service status. You can explicitly configure `ENGRAPHIS_EXTRACTOR=none` or choose BYOK. The approved included managed allowance pauses at the daily cap without overage charges; separate BYOK provider costs may apply. This is not a guarantee of lossless recovery or verified live fallback behavior.

## Included System 1 Decision Engine (Jev)

The approved terms include managed Jev at no additional customer charge and without a personal
provider key for every legitimate Pro user and each eligible Team named seat, including paid viewers,
with an active paid, trial, or test entitlement, when the deployed control service and its provider
key are configured.

The approved individual allowance is up to **250 Jev calls per person per day**. Usage is per person, not pooled across a Team and not monthly. Each evaluated call counts once, including a batched request; the terms pause calls at the daily maximum. Admitted attempts that fail or are interrupted remain counted, and no overage is charged. The account portal is intended to show that member's remaining calls for the current day; actual live meter behavior requires deployed-service verification.

The approved offer declares that managed Jev is available for paid plans; actual use requires the
deployed hosted control service and its provider key. Direct BYOK is separate and may incur provider
charges. Offer terms, configuration or a successful health check do not establish live runtime
acceptance, latency, accuracy, or cost savings.

The managed transport and MCP decision route require client **1.7.9 or newer**.
The published 1.7.8 client has an experimental adapter but does not provide this route.
Version 1.7.9 was published on October 1, 2026. Upgrade the Python environment that launches your MCP host
and restart that host. See the [1.7.9 upgrade and release checklist](RELEASE_1_7_9.md).
Installing a new client does not enable a deployment whose managed service is disabled; the hosted control service enables it with its provider key.

Once you connect a paid or trial Pro/Team account with `engraphis connect` or the dashboard's
**Connect with token** button, both managed Jev (up
to 250 calls per person per day) and included managed AI LLM (up to 100 calls per person per
day) are intended to be selected when `ENGRAPHIS_DECISION_BACKEND` and `ENGRAPHIS_EXTRACTOR` are unset
and the deployed services and entitlements permit use. To pin managed routing explicitly in
`~/.engraphis/config.env` and check the reported allowances in one non-interactive command:

```bash
engraphis connect --token <CONNECT_TOKEN> --enable-managed-jev --enable-managed-llm --verify
```

The dashboard connect accepts a token only when you type or paste it into that dialog; it never
redeems a token carried in a link and clears one from the address bar. On a connected installation
whose hosted access is not live, returning to the dashboard tab asks Engraphis Cloud for the current plan
(`POST /api/license/refresh`, at most once per 30 seconds per process), to refresh the reported
entitlement after a trial or subscription change. This does not guarantee activation or runtime
availability.

The client refreshes its saved session and sends only to that session's
bound control origin. `auto` chooses this managed route when configured; it never silently
switches to a personal TypeSafe key. Direct `byok` is an explicit alternative and may incur
charges from TypeSafe. Legacy `typesafe`, `jev`, and `system1` selectors mean BYOK.

The default `none` and `local` selectors keep decisions local. Every remote MCP call also
requires `allow_remote=true` and `data_classification="public"` or `"internal"`; secret
content is rejected. This is permission for the supplied text only, not a standing permission
to upload memory. `offline_mode=true` always prevents remote requests. Known secret patterns
are filtered before credential refresh; this does not guarantee arbitrary prose is secret-free.

The model is pinned to `jev-1.13.0`. Choice/score confidence is provider-supplied; Noul
confidence is explicitly labelled derived decisiveness, not measured calibration. Uncertain,
malformed, unavailable and fallback results remain distinguishable. Local heuristic confidence
is unmeasured. All decisions are advisory: deterministic authorization, memory governance,
executable checks and the user's approval remain authoritative.
Managed Jev accepts only the fixed command-review, completion-review, evidence-support,
and contradiction-check operations. It does not perform recall-route selection. The separate
experimental BYOK planner can reorder bounded deterministic query routes before retrieval, but
it cannot write memories or bypass grounded support and abstention checks; current synthetic
fixtures show no retrieval-quality improvement. Local command heuristics never recommend
automatic execution.

The approved email-confirmed, no-card trial terms are seven active days for Pro and fourteen active
days for Team with five trial seats. Trial terms do not turn on the shared hosted runtime. If hosted entitlement expires,
`workspace_write_grace` can retain only approved hosted-account continuity operations for up to
24 hours. It does not extend a trial or subscription, grant cloud access, or affect the free
local tools. `recovery_read_only` supports hosted account recovery and export after grace.

See [Licensing and commercial service boundary](LICENSING.md) for the full source and service
boundary, and [Cloud Sync](SYNC.md) for the sync security model.
