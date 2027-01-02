# Engraphis

[![PyPI version](https://img.shields.io/pypi/v/engraphis.svg)](https://pypi.org/project/engraphis/)
[![PyPI downloads](https://img.shields.io/pypi/dm/engraphis.svg)](https://pypi.org/project/engraphis/)
[![Coding-Dev-Tools/engraphis MCP server](https://glama.ai/mcp/servers/Coding-Dev-Tools/engraphis/badges/score.svg)](https://glama.ai/mcp/servers/Coding-Dev-Tools/engraphis)
[![GitHub stars](https://img.shields.io/github/stars/Coding-Dev-Tools/engraphis.svg?style=social)](https://github.com/Coding-Dev-Tools/engraphis/stargazers)
[![License](https://img.shields.io/badge/license-Apache--2.0-green.svg)](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/LICENSE)

**Your coding agent can explain the code. Can it prove why?**

Open a fresh coding-agent session in a repo you know and ask why one architectural decision was made. If it answers confidently with no citation, the answer is not yet supported by a memory you can inspect. Engraphis stores scoped project knowledge in local SQLite, keeps bi-temporal history instead of silently overwriting it, and returns bounded context with provenance. It aims to abstain when evidence is weak; inspect the returned support rather than assuming every match is relevant. The Apache-2.0 local core works offline after installation and any required dependency or model downloads, without a cloud account or default telemetry.

[Run the 10-Minute Agent Memory Test](https://engraphis.com/10-minute-test?utm_source=github&utm_medium=referral&utm_campaign=ten_minute_test) · [Watch the demo](https://www.youtube.com/watch?v=qw-rTnAA_Z4) · [Open the interactive demo](https://engraphis.com/demo) · [See how it compares](https://engraphis.com/product#comparison)

[Star the repo](https://github.com/Coding-Dev-Tools/engraphis/stargazers) so other coding-agent users can find it.

<p align="center">
  <img src="https://raw.githubusercontent.com/Coding-Dev-Tools/engraphis/c935c95a7c6ac4e0080c56d2a71ccf4a87a35bd4/docs/images/dashboard-overview.png" alt="Engraphis dashboard Graph and Relations view at 127.0.0.1:8700" width="100%">
  <br>
  <sup>The Graph &amp; Relations view at 127.0.0.1:8700. The full local dashboard is in the details below.</sup>
</p>

## Install and connect an agent in four commands

The MCP server and `[all]` extras need Python 3.10 or newer. The NumPy-only core and `engraphis-audit` still support Python 3.9+.

```bash
python -m pip install "engraphis[mcp]"
engraphis-init
engraphis-init --prefetch
claude mcp add engraphis -- engraphis-mcp
```

Want a quick zero-config proof first? Run the offline audit in an isolated in-memory SQLite database (after `uvx` fetches the package, the audit itself makes zero network calls):

```bash
uvx --from engraphis engraphis-audit --repo .
```

Or install persistently with `uv tool install "engraphis[mcp]"` or `pipx install "engraphis[mcp]"`.

`engraphis-init` writes a local config, generates an API token, and prints ready-to-paste setup for Claude Code, Codex, Cursor, Cline, Zed, and Windsurf. Run `engraphis-init --prefetch` once afterwards to pre-cache the local embedding model so MCP clients never time out on first boot. Use the exact command printed by `engraphis-init` for your machine, including the database path.

Optional passive memory: `engraphis hooks install --client claude` (or `cursor`, `commandcode`) adds a session-start briefing of approved memories and a stop hook that stages durable decisions for review. The installer backs up the settings file before each change and leaves other hooks untouched. Run `engraphis hooks install --client claude --uninstall` before `pip uninstall engraphis`. The agent setup guide (`docs/AGENT_CONNECT.md`) lists the files each client uses and the hooks' fail-open behavior.

<details>
<summary>Copy-paste MCP recipes for Claude Code, Codex, Cursor, Cline, Zed, and Windsurf</summary>

- [Claude Code recipe](https://github.com/Coding-Dev-Tools/engraphis/blob/main/docs/recipes/claude-code.md)
- [Codex recipe](https://github.com/Coding-Dev-Tools/engraphis/blob/main/docs/recipes/codex.md)
- [Cursor recipe](https://github.com/Coding-Dev-Tools/engraphis/blob/main/docs/recipes/cursor.md)
- [Cline recipe](https://github.com/Coding-Dev-Tools/engraphis/blob/main/docs/recipes/cline.md)
- [Zed recipe](https://github.com/Coding-Dev-Tools/engraphis/blob/main/docs/recipes/zed.md)
- [Windsurf recipe](https://github.com/Coding-Dev-Tools/engraphis/blob/main/docs/recipes/windsurf.md)

Read the [agent setup guide](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/docs/AGENT_CONNECT.md) for shared loopback HTTP bridging (`engraphis-mcp-http`) and full setup.

</details>

<details>
<summary>Prefer the full local dashboard or the graph view?</summary>

```bash
python -m pip install "engraphis[all]"
engraphis-dashboard
```

The dashboard opens at [http://127.0.0.1:8700](http://127.0.0.1:8700). The `[all]` extra adds the embedding model, document import, and transcription dependencies. Most coding-agent users only need `[mcp]`. Local use needs no cloud account or API key.

<p align="center">
  <img src="https://raw.githubusercontent.com/Coding-Dev-Tools/engraphis/522def372c45a26d46bc7a05829964ae0240f3a9/docs/images/knowledge-graph.png" alt="Engraphis local knowledge graph showing relationships between remembered entities" width="100%">
  <br>
  <sup>Explore memories and their relationships in the local dashboard.</sup>
</p>

</details>

**Try the free local core first.** [Run the 10-Minute Agent Memory Test](https://engraphis.com/10-minute-test?utm_source=github&utm_medium=referral&utm_campaign=ten_minute_test) with one real repository and one known decision; check the returned scope and provenance.

**Want help getting connected? [Agent & MCP Rapid Setup ($150)](https://engraphis.com/contact#agent-mcp-setup)** is an optional, one-time, text-only service, not required to use the free local core. Agreed scope can include Claude Code, Cursor, or Codex, up to three MCP connections, a one-page runbook, and seven days of asynchronous text-only follow-up. You keep and enter your own secrets. Scope, availability, timing, and payment are confirmed before work begins.

## Use the Python service directly

```python
from engraphis.service import MemoryService

memory = MemoryService.create("engraphis.db")
memory.remember("Auth migrated from JWT to PASETO.", workspace="acme", repo="api")
hit = memory.recall("Why did we change auth?", workspace="acme", repo="api")
print(hit["context"])
```

## What it provides

- **Continuity:** Organize memories by workspace, repository, and session, with a last-session handoff.
- **Useful recall:** Combine vector, lexical, graph, and code-aware retrieval, then pack results to a hard context budget.
- **Grounded answers:** Preserve provenance and temporal history. Engraphis is designed to cite support or abstain when it is insufficient; use citations and abstention controls to judge whether the evidence supports an answer.
- **Temporal history:** Timeline can select known versions whose validity has ended before result limits. The dashboard uses `closed_only=true` on `GET /api/timeline` for “Only superseded versions.” Closed history prioritizes lexical matches (the literal query and up to 32 expanded terms, using the final ranker's Unicode lowercasing) before scoring at most 500 eligible candidates; semantic-only matches outside that window can be omitted. SQLite may scan and sort more rows than this candidate cap.
- **Spec Studio:** Inspect prompt specifications and scoped memory clusters with deterministic coverage, ambiguity, and conflict checks; review suggestions before changing memory.
- **Operator control:** Keep the core local and offline-capable, with explicit controls for hosted services and external LLM providers.
- **Included AI LLM & Jev plan allowances:** The approved Pro and Team terms include up to 100 managed AI LLM calls and 250 managed Jev decision calls per eligible person per day, without a personal provider key. Actual activation and use depend on the account entitlement, deployed control service, and provider configuration; the local core does not establish live hosted availability.

## Why upgrade to Pro or Team

The local core stays free and offline-capable. Pro and Team offer optional AI enhancements and hosted workflows under the published plan terms. Hosted features require the appropriate entitlement and deployed service configuration; the following describes the intended capabilities, not a verification of their current live availability:

- **Managed AI memory intelligence (approved plan allowances: up to 100 AI LLM + 250 Jev calls/person/day):** Eligible paid and trial accounts can use included managed AI LLM and Jev decisions without personal provider keys when the relevant managed services are enabled. These are designed to support four workflows:
  1. **Capture distillation & knowledge graph relations:** Unstructured session notes and documents are distilled on ingest into clean atomic facts, typed entities, keywords, and knowledge-graph relations without manual tagging.
  2. **Cited proactive briefings & grounded Q&A:** Session handoffs, proactive context briefings, and grounded answers gain concise, citation-backed synthesis drawn strictly from your local memories.
  3. **Contradiction & retention intelligence:** Managed Jev runs fast typed checks to flag contradictory memories, verify evidence support, screen risky commands, and check completion claims while keeping local governance in charge.
  4. **Smart sleep-time consolidation:** Overlapping episodic notes are distilled into sharper, high-signal semantic digests and thoughts ready for your review.
  The local core remains usable offline. The service terms pause included managed calls at the daily cap without overage charges; this is not a guarantee of lossless recovery or verified hosted runtime behavior.
- **See memory health:** The plan describes Analytics for reviewing growth, retention, and decay forecasts.
- **Keep memory maintained:** The plan describes Auto Consolidation and Auto Dreaming, which are intended to produce proposals for review under local governance.
- **Sync across machines:** The plan describes opt-in encrypted Cloud Sync for eligible workspaces with a key you hold. Sync and readable managed processing are separate choices.
- **Give a team an operating picture:** The Team terms describe named seats, admin/member/viewer roles, scoped credentials, and a 30-day account activity log visible to owners and admins. Shared hosted Team memory and hosted Team MCP are not yet available.
- **Add judgment with Jev (up to 250 calls/person/day in approved terms):** Eligible Pro users and Team seats can use managed Jev when the deployed control service and provider key are configured. It provides advisory checks for risky commands, contradictory memories, evidence support, and completion claims; permissions and tests stay in charge. The included allowance does not require a personal TypeSafe key and has no overage charge.

Pro is $10/month or $100/year for one owner. Team is $20/seat/month or $200/seat/year. The approved trial terms are email-confirmed and no-card: 7 active days for Pro and 14 active days for Team with 5 trial seats. Actual hosted service activation and availability require the account entitlement and deployed configuration; these terms do not establish live runtime acceptance. After copying a device connect token from your account portal, connect and check the reported allowances in one command: `engraphis connect --token <CONNECT_TOKEN> --verify`. Or paste the token into **Connect with token** in the dashboard (Manage → Plans & billing); the dashboard redeems only a token you type, never one carried in a link. [Compare plans](https://github.com/Coding-Dev-Tools/engraphis/blob/main/docs/HOSTED_PLANS.md) &middot; [Start a Pro trial](https://api.engraphis.com/account?plan=pro&interval=monthly&utm_source=engraphis&utm_medium=readme&utm_campaign=pro_conversion&utm_content=readme_upgrade#billing) &middot; [Request written Founding Team Pilot scope](https://engraphis.com/team). The Founding Team Pilot is a separate engagement: the proposed five-seat, $1,000/year bundle requires accepted written scope and verified runtime before invoicing. Do not subscribe for shared recall before that confirmation.

## Benchmarks

The current registered artifact contains three deterministic offline fixture runs. It separates context size, retrieval quality, and grounded decision checks; these small fixtures do not establish general task performance. In a separate local v1.8.0 semantic-recall check with two fictional scoped memories, two relevant paraphrases returned the expected records, but one unrelated query returned a record with zero absolute support. Treat recall results as evidence to inspect, not a guarantee of relevance or an exhaustive search.

<p align="center">
  <img src="https://raw.githubusercontent.com/Coding-Dev-Tools/engraphis/1e1ebca24ef25a67cb3b4a1128723a8a53ddf439/docs/images/context-efficiency.svg" alt="Three registered offline fixtures: structure-aware chunking reduced mean retrieved context from 740.3 to 214.3 tokens per question (71.1%, 18 questions); the serialized JSON-shape proxy fell from 24,590 to 11,138 tokens across 26 payload samples and 260 recalls. Candidate and packed retrieval quality (Recall@5, Hit@5, and answer-token recall) are shown separately (each 1.000). Grounded checks show 5/5 answerable queries grounded and 6/6 abstention queries rejected, including a 1/1 quarantined-evidence probe; 11/11 decisions were correct. MCP transport and provider billing were not measured. Artifact SHA-256 prefix bdb20d211d0d; see the benchmark guide for the full checksum." width="100%">
  <br>
  <sup>Three offline fixtures separate context reduction, candidate and packed retrieval quality, and grounded behavior. The chart shows the artifact checksum prefix; see the benchmark guide for the full checksum and reproduction steps.</sup>
</p>

| Fixture | Result | Quality check |
|---|---|---|
| Structure-aware chunking | Mean retrieved top-5 context: 740.3 → 214.3 tokens per question (71.1% lower, 18 questions) | Recall@5 = 1.000 in both modes |
| Recall payload proxy | JSON-shape proxy: 24,590 → 11,138 tokens (54.71% lower, 26 samples; 260 timed recalls) | Candidate and packed Recall@5, Hit@5, and answer-token recall are each 1.000 |
| Grounded decisions | 5/5 answerable queries grounded; 6/6 abstention queries rejected, including 1/1 quarantined-evidence check | 11/11 decisions correct |

The payload figure is a serialized JSON-shape estimate, not an MCP transport measurement or provider billing total. See the [Benchmark methodology](https://github.com/Coding-Dev-Tools/engraphis/blob/1e1ebca24ef25a67cb3b4a1128723a8a53ddf439/BENCHMARKS.md) for artifact identity, counting methods, reproduction commands, external-evaluation boundaries, and limitations.

## Optional Jev assistance

**Jev is included in the approved Pro and Team terms.** Eligible Pro users and Team named seats, including paid viewers with an active paid, trial, or test entitlement, receive the included managed Jev allowance without additional customer charge or a personal provider key when the deployed control service and its provider key are configured. Local advisory decisions stay free for everyone; BYOK, a personal TypeSafe key, is optional for non-paid or direct use and its provider charges may apply. These terms are not a live runtime acceptance result.

The approved plan allowances are up to **250 Jev calls per person per day** plus up to **100 AI LLM calls per person per day** for eligible paid and trial account holders. Usage is per person, not pooled across a Team and not monthly. Each evaluated call counts once, including a batched request; admitted attempts that fail or are interrupted remain counted. The terms pause calls at the cap; no overage is charged. The account portal and local dashboard are intended to report the member's remaining calls; actual live availability and meter behavior require deployed-service verification.

Use **Review with Jev** in the local dashboard for evidence-support and contradiction checks; the MCP decision tool covers command and completion reviews. Remote calls need per-call consent plus a `public` or `internal` classification, and Jev cannot write memories, change grounded-recall requirements, authorize commands, or certify completion.

Recall route selection is experimental and BYOK-only: `engraphis_recall_context` with `allow_remote=true`, or classic MCP with `planning="auto"` and `jev_assisted=true`. On 40 public synthetic tasks it changed no retrieval quality, so no retrieval-quality improvement is claimed.

See the [current hosted plans and Jev details](https://github.com/Coding-Dev-Tools/engraphis/blob/main/docs/HOSTED_PLANS.md#included-system-1-decision-engine-jev). The pinned [hosted plans and Jev details](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/docs/HOSTED_PLANS.md#included-system-1-decision-engine-jev) are a historical snapshot, not current entitlements or allowances.

## Guides

- [Configuration reference](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/docs/CONFIGURATION.md)
- [MCP tool reference](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/docs/MCP_TOOLS.md)
- [Agent and LLM provider setup](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/docs/LLM_PROVIDERS.md)
- [Architecture and query planning](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/docs/ARCHITECTURE_V3.md#query-planning)
- [Docker deployment](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/docs/DOCKER.md)
- [Document import](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/docs/DOCUMENT_IMPORT.md)
- [Cloud Sync](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/docs/SYNC.md)
- [Pi extension](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/integrations/pi/README.md)
- [Spec Crawl and Spec Studio](https://github.com/Coding-Dev-Tools/engraphis/blob/99af3855bd6b685cbac4a4489b44b3c374129053/docs/SPEC_CRAWL.md)
- [Memory write review](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/docs/WRITE_REVIEW.md)
- [Coding-agent file protection](https://github.com/Coding-Dev-Tools/engraphis/blob/99af3855bd6b685cbac4a4489b44b3c374129053/docs/FILE_PROTECTION.md)
- [Security policy](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/SECURITY.md)
- [Current hosted plans and licensing](https://github.com/Coding-Dev-Tools/engraphis/blob/main/docs/HOSTED_PLANS.md) ([Hosted plans and licensing](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/docs/HOSTED_PLANS.md) is a historical snapshot, not current plan terms)

## License

Engraphis is licensed under Apache-2.0. The license does not grant trademark rights. See [LICENSE](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/LICENSE), [NOTICE](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/NOTICE), and the [licensing guide](https://github.com/Coding-Dev-Tools/engraphis/blob/522def372c45a26d46bc7a05829964ae0240f3a9/docs/LICENSING.md). The hosted control plane and managed services are private services.

<!-- mcp-name: io.github.Coding-Dev-Tools/engraphis -->
