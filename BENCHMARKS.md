# Benchmarks

This guide explains what Engraphis measures, how to reproduce each evaluation, and the limits of
those results. When this document and the code disagree, the code is the source of truth.

The current expansion has a separate [results and workload report](docs/BENCHMARK_EXPANSION_RESULTS.md),
[execution runbook](docs/BENCHMARK_EXPANSION_RUNBOOK.md), and
[proposed stage budgets](docs/BENCHMARK_STAGE_BUDGETS.md). Completed external retrieval diagnostics
are review artifacts with explicit denominators and uncertainty. The coding pilot uses Codex
OAuth only and retains fixture exclusions and interrupted calls. Official QA, competitor
scores and capacity qualification remain separate experiments.

For the locked operator sequence for a public canonical run, see
[`docs/PUBLIC_BENCHMARK_RUNBOOK.md`](docs/PUBLIC_BENCHMARK_RUNBOOK.md).

The current measured improvement priorities and their evidence boundaries are in
[`docs/BENCHMARK_IMPROVEMENT_PRIORITIES.md`](docs/BENCHMARK_IMPROVEMENT_PRIORITIES.md).
The implementation exposes three opt-in comparison controls: `packing_mode="coverage"`
for complete evidence units across sources, source-bound `exact_value` fields on the
Smart/Classic/service write paths, and `retrieval_recipe="conversation"` or `"long_session"`
for the measured depth/budget starting points. `"legacy"` packing and `"default"`
retrieval remain the defaults until development, validation and untouched-holdout gates
show a workload-specific benefit.

`python -m eval.evidence_contracts` checks exact-action validation and compares
legacy and coverage packing on small deterministic development fixtures. It runs
in the full offline CI matrix and the NumPy-only Python 3.9 job. These fixtures
test boundary correctness; they do not estimate external QA or model task success. The
[current diagnostic](docs/benchmark-evidence/evidence-contracts-20260921-v11.json)
withholds the unchanged oversized, unpunctuated fixture at its 24-token budget:
no fitting sentence boundary proves that the remaining condition text can be dropped.
The prior literal-preservation result remains in the historical artifact. Tight budgets
can therefore return fewer exact values under the complete-group contract.
Action contracts also require the host to supply the actual source text when creating
and validating a contract. The source revision digest and literal offsets must match;
four additional diagnostic cases reject forged or stale bindings. Authorization
remains the responsibility of the trusted host.
Eight fixed query-window cases also check that unrelated bound values cannot displace the
requested evidence. Their original retention expectations remain unchanged: 4/8 passed on
`0244c45f`, 8/8 on `c3a86295`, and 5/8 under the current complete-source rule. Three tight
bound-value cases now withhold their binding. A separate source-completeness gate checks
the same eight inputs, improving from 5/8 to 8/8, including roomy binding controls.
These development fixtures and their source hashes remain separate from external quality
measurements.

Five safe-withholding cases improve from 0/5 against `65f4becd` to 5/5. A separate
five-case retention population exposes a tradeoff: the earlier v8 implementation
retained the expected literals in 5/5 cases, while the complete-unit rule retains
0/5 at those unchanged tight budgets. These unpunctuated records do not fit as
complete units. Their original inputs, expected literals and outcomes remain in
the diagnostic; safe omission is not counted as successful literal retention.

Eight distant-restriction cases improve from 5/8 on `98e8f5c2` to 8/8, including
roomy retention controls. Exact binding now requires the complete meaningful source,
regardless of language or recognized qualifier words. Boundary whitespace may be trimmed
only outside the literal. Coverage withholds the bound occurrence when that source cannot
fit, while it may still select other unbound evidence. This also prevents
`Only use ALPHA in production` from becoming `Only use ALPHA`. Complete-unit safety
remains 16/16 against 8/16 on `98e8f5c2` in its separate diagnostic and CI gate.
Headers, titles and source attribution remain inside the budget; expansion cannot restore
an incomplete binding. This conservative rule retains source text without inferring its
meaning or authorizing a downstream action.

The default legacy packer also withholds exact binding metadata when its selected
excerpt omits part of the complete source. Eight fixed cases improve
from 4/8 on `833e3e92` to 8/8: four incomplete bindings are suppressed and four
complete bindings remain. All eight retain identical context text and token
accounting. The literal can still appear as ordinary text; this diagnostic measures
binding safety, not a retrieval or answer-quality gain.

Twelve additional French, Chinese and English-synonym cases exercise both modes at fixed
budgets. Against `c3a86295`, the complete binding contract improves from 10/12 to 12/12
for legacy and from 5/12 to 12/12 for coverage. Unsafe bindings fall from two to zero
and seven to zero, respectively. Coverage literal leaks fall from seven to zero; all five
roomy controls retain their exact bindings in both modes. Independent token accounting
matches the rendered context and all budgets are honored. The gate separately rejects
omitted roomy bindings, incorrect spans and token-accounting errors. This is a fixed
development population, not a claim of general multilingual understanding.

Corpus replay rejects non-boolean trust and answerability labels before execution.
Direct campaign records also require boolean trust labels and reject contradictory
nested trust metadata. Peer evidence IDs must name a recorded source; returned
backend IDs must agree with that source or resolve through recorded episode lineage.
Frozen campaign scope and trust take precedence over peer labels, and unrecognized labels
remain unknown. Core/service recall results report the recipe's effective output
limit as `effective_k`; recall receipts preserve it as `metadata.k` together with
`retrieval_recipe` and normalized `packing_mode`, independently of the number of
results actually returned. Historical receipts without a mode remain valid and
do not acquire an inferred value.
Campaign adapters report the frozen manifest's evaluated revision; direct adapters
retain `unknown` provenance unless explicitly bound. These checks protect result
interpretation and do not count as additional benchmark-quality gains.

### Public numeric evidence registry

Every exact public aggregate retained below comes from the checked-in, public-safe
[`offline-fixtures-windows-coarse-clock-supersession-20261202.json`](docs/benchmark-evidence/offline-fixtures-windows-coarse-clock-supersession-20261202.json) artifact. Its
SHA-256 is
`4d8bc87407d95ae112828368bd893a2c645b95196cfbf141c8e058fa62dcc588`, also recorded in the
adjacent `.sha256` file. The artifact contains no raw questions, answers, prompts, customer data,
or per-record content fingerprints.

The fixture-suite digest is
`5335c82b137d122d73e07627cc0a4cd23f532a5e4c4e6f07915fedc91324180c`. The artifact defines
the digest algorithm and records the SHA-256 of every suite and dataset file. Each evidence ID
also binds its exact command through `sha256(UTF-8 exact command)`:

| Evidence ID | Exact command | Config digest |
|---|---|---|
| `offline-chunking` | `python -m eval.chunking_eval --dataset eval/datasets/longdoc.jsonl --k 5` | `c1c8196aa7e1568ef3844a9fb2d76b87f342c39108e32d6ad144b885a76143b8` |
| `offline-performance` | `python -m eval.performance --dataset eval/datasets/codemem.jsonl --k 5 --iterations 10 --json` | `bbe4aca81e58d4830e50a8fc7729a1d15b71d97a6299bccd79432b7f119677d7` |
| `offline-grounded` | `python -m eval.grounded` | `590442e51e3642c10489165759919dc86ffac62c182937330c153e7f8d5fc26f` |

The source manifest covers every Python file under `engraphis/` and `eval/`, the two
fixture datasets, and the official exporter. Each rerun must use a new artifact basename.
The canonical chart aliases are regenerated from that new artifact and carry its checksum;
historical per-run artifacts and their preserved chart bytes remain unchanged. The current
PNG views were freshly rendered from the registered artifact SVG via Google Chrome for Testing 156.0.8078.4
headless shell on Windows at each SVG canvas size, with embedded artifact and SVG checksums.
The fresh evaluator run on 2026-11-20 UTC used Windows CPython 3.11.17 and NumPy 2.4.6. Its 591-file manifest
binds the producer after unifying Pro/Team commercial contract metadata, hardening sync-key UX, and adding the trigger-invalidated vector visibility revision, bounded NumPy matrix cache, and `remember_many` embedding deduplication atop `engraphis/device_connect.py` and the 1.7.10+ fixes: Command Code file-guard tool
ids, fail-closed hook errors, symlink-then-parent and Windows alias targets, the linear
Spec Studio heading pattern, closure-limit and browse-version handling, the equal-start
supersede guard, bounded history candidate windows for `why` and `timeline`, raw-path UNC/device
rejection across import, vault, code-index and source-id surfaces, automatic browser sessions with
single-use link fallback, a
partitioned sync closure budget, Windows source-read timestamp revalidation, non-blocking
engine write guards and atomic receipt transactions, worker-isolated MCP tool
execution, loopback stdio-to-HTTP MCP bridging, exact-identifier recall priority, and
`prompt_eligible`/`review_state` remember reporting. Dashboard assets, tests, documentation, and generated images
are outside this producer manifest. The three measured fixture results are unchanged;
this rerun establishes current source and render provenance without claiming a
retrieval-quality improvement. It does not qualify browser behavior, hosted services,
external models, or provider billing. The registered artifact was produced with:

```bash
python -m scripts.export_offline_evidence --output docs/benchmark-evidence/offline-fixtures-windows-coarse-clock-supersession-20261202.json
```

The earlier release-review predecessors,
[`offline-fixtures-connect-verify-20261117.json`](docs/benchmark-evidence/offline-fixtures-connect-verify-20261117.json)
(SHA-256 `28f0fb97bb043446418c838b7db10a6a794b6e99ab5d621c1e6db04215df1737`),
[`offline-fixtures-paid-plans-20261109.json`](docs/benchmark-evidence/offline-fixtures-paid-plans-20261109.json)
(SHA-256 `d787cc2a6af8de86442b56833b0fdd5654b548779403b5a03c48bc9e7ef4f760`),
[`offline-fixtures-automatic-browser-access-20261031.json`](docs/benchmark-evidence/offline-fixtures-automatic-browser-access-20261031.json)
(SHA-256 `99b615d8ce7712b5efbfa7c11db810de695cb0e5a3e44293532a5505133e03b0`),
[`offline-fixtures-release-review-20261026-1.7.11.json`](docs/benchmark-evidence/offline-fixtures-release-review-20261026-1.7.11.json)
(SHA-256 `befc75b82980205a4fbe9074509d82ab5b84b1bcc4fade7c4dc1195dc9bc00c2`),
[`offline-fixtures-release-review-20261022-v4.json`](docs/benchmark-evidence/offline-fixtures-release-review-20261022-v4.json)
(SHA-256 `38582da42a04bd1c637724d6351fa516ab867a263a6848d502b2fa37934a3edf`),
[`offline-fixtures-release-review-20261022-v3.json`](docs/benchmark-evidence/offline-fixtures-release-review-20261022-v3.json)
(SHA-256 `aac955672785c01ab9ec60e841d6f566469ce126d3f95c2927aa8b8616a99fb0`),
[`offline-fixtures-release-review-20261022-v2.json`](docs/benchmark-evidence/offline-fixtures-release-review-20261022-v2.json)
(SHA-256 `4a7f9117f3126edaa765f08f4ab9a4e65788041931a4209e50d8ca70197a8a93`) and
[`offline-fixtures-release-review-20261022.json`](docs/benchmark-evidence/offline-fixtures-release-review-20261022.json)
(SHA-256 `bbdbf607143e776d599a013cca6ca0ab8326398e0ffadd4bb65ba2948fa3920e`),
remain bound to their original digests. They are superseded
by this artifact; their recorded results are identical.

The earlier [guard-installer snapshot artifact](docs/benchmark-evidence/offline-fixtures-pr270-guard-installer-20261020.json)
remains bound to SHA-256 `047cbdfee604c54c2fe211f7cac54a532563ceecadc310f368dec331bf443ce3` and its original
CPython 3.12.14 / NumPy 2.4.6 execution and CairoSVG 2.9.1 / Cairo 1.18.4 rendering.
It predates the release-review fixes and remains historical and unchanged;
its results and rendered bytes are not relabeled as this fresh run.

The earlier [browser-session snapshot artifact](docs/benchmark-evidence/offline-fixtures-reconciled-browser-session-20261019.json)
remains bound to SHA-256 `b3a65eea3559a1b994e6e4b81ade81db914ce1ae94b947ed7454e5cf8550998f` and its original
CPython 3.11.17 / NumPy 2.4.6 execution and Playwright Chromium 156.0.8078.4 rendering.
It predates the policy-parent canonicalization fix and remains historical and unchanged;
its results and rendered bytes are not relabeled as this fresh run.

The earlier [Automation snapshot artifact](docs/benchmark-evidence/offline-fixtures-reconciled-automation-20261019.json)
remains bound to SHA-256 `694765e499a089bdcc00ed0b2b6f763bd3f5606f0f4cb6aa3061338d2cb012a1`. It predates the browser-session
cookie-response correction and remains unchanged.

The earlier [protected-path snapshot artifact](docs/benchmark-evidence/offline-fixtures-reconciled-path-guard-20261019.json)
remains bound to SHA-256 `10d5c8111647190479aa7dd16831e5e741873d43fc9385190e1f195937a4084d`. It predates the Automation
policy and dashboard recovery corrections and remains unchanged.

The earlier [canonical LF snapshot artifact](docs/benchmark-evidence/offline-fixtures-reconciled-canonical-lf-20261019.json)
remains bound to SHA-256 `26d75c8a38127edbc51e6c51792cd85f04bf707c32bb1ff8d7c33ae95fb4c34d`. It predates the Windows protected-path
case-matching correction and remains unchanged.

The earlier [reconciled snapshot artifact](docs/benchmark-evidence/offline-fixtures-reconciled-release-20261019.json)
remains bound to SHA-256 `4de6ca8011e45146d98d855cedca6f7e3f84d8c7e75852405f36ac0f74e96f6d`.
It predates canonical LF normalization of the two Python producer files and remains unchanged.

The historical [governed-history artifact](docs/benchmark-evidence/offline-fixtures-governed-history-20261018.json)
remains bound to SHA-256 `23203af13a30a78df9f2bf849f2cefdad1c426a9f494ebb0128abd5fa6e19ce9`.
The separate [main-branch runtime artifact](docs/benchmark-evidence/offline-fixtures-pr260-nested-uri-redaction-runtime-20261018-e2ebfb06550f.json)
remains bound to SHA-256 `434ec054dff38104a553ddb88b38a983c97227491e92ba482a7f3cd4ff5b560b`
and its original runtime revision `e2ebfb06550fdcda0eb03590aecd9cf5e27a6dbc`.
Neither historical run is relabeled as evidence for this reconciliation.

External, model-dependent, latency, consolidation, and productivity numbers are not included in
this offline registry unless a redacted immutable artifact with the same three bindings exists. Use
the [public benchmark runbook](docs/PUBLIC_BENCHMARK_RUNBOOK.md) to produce registry evidence.
Completed retrieval-only diagnostics are documented separately in the
[benchmark expansion results](docs/BENCHMARK_EXPANSION_RESULTS.md); absence from this registry
means no number is claimed in this offline registry.

The context-efficiency chart is generated from the registry values and the selected report schema.
Historical LoCoMo, graph, handoff, consolidation, and security figures remain preserved in their
source artifacts but are omitted from the current chart until each has a matching immutable,
public-safe artifact. The chart reports context size, candidate and packed retrieval quality, and
grounded checks in separate panels; provider billing and MCP transport are not measured. Regenerate
the SVG and matching PNG with:

```bash
python scripts/render_benchmark_report.py --report docs/benchmark-evidence/offline-fixtures-windows-coarse-clock-supersession-20261202.json --output docs/images/context-efficiency.svg --png-output docs/images/context-efficiency.png
```

The companion examples are also generated from that artifact with:

```bash
python -m scripts.render_benchmark_examples --report docs/benchmark-evidence/offline-fixtures-windows-coarse-clock-supersession-20261202.json --output docs/images/evidence-backed-agent-examples.svg --png-output docs/images/evidence-backed-agent-examples.png
```
The historical-to-executable mapping is in
[`docs/BENCHMARK_CHANGE_COVERAGE.md`](docs/BENCHMARK_CHANGE_COVERAGE.md).

Fresh diagnostics retain explicit source-case identities so confidence intervals
cluster whole conversations even when question IDs do not encode their case.
Metrics with no eligible questions remain `null` (unscored), including fresh and
resumed runs. Artifact parsing, checksum validation, and queue receipts bind the
same byte snapshot. Comparisons require consistent dataset and repair bindings
while allowing the producer implementation to change between versions.

## What we measure today (all offline, no API key)

Most Engraphis evals score **retrieval**, not end-to-end QA. The separate productivity benchmark
runs a complete offline agent attempt and correction loop, but it is not an official
frontier-model QA score.

- **Correctness gate**: `eval/harness.py` over `eval/datasets/sample.jsonl` and
  `codemem.jsonl` (conflict resolution) and `graph_multihop.jsonl` (multi-hop graph recall).
  Runs on the deterministic embedder, so it is a plumbing/regression floor, not a public
  performance claim. This is the gate CI enforces.
- **Ablation**: `eval/ablation.py`: vector-only vs. 1-hop graph vs. Personalized-PageRank arm,
  to show the graph arm actually earns its place.
- **External benchmarks**: `eval/external.py` loads **LoCoMo** and **LongMemEval** and pushes
  them through the *real* `MemoryEngine` write path (conflict resolution + evolution) and hybrid
  recall with a real sentence-transformers embedder. It reports `recall_at_k` / `hit_at_k` /
  `answer_token_recall`: i.e. *did the evidence come back*, not *did an LLM answer correctly*.
  It retains source categories and abstention/no-evidence questions as explicit exclusions from
  retrieval-only aggregates rather than silently dropping them. `eval.longmemeval_v2` is a local,
  text-only adapter for the official LongMemEval-V2 `insert(trajectory)` / `query(query,
  query_image=None)` memory interface; it does not download data or call a model.
- **Grounded**: `eval/grounded.py`: answerable → cite, off-topic → abstain. Exact fixture
  outcomes are evidence ID `offline-grounded` in the registry above.
- **Direct vector search (`eval/vector_scale.py`, non-registered machine timing, `warmups=1`)**:
  Windows CPython 3.11.17 / NumPy 2.4.6 (`--backend numpy --sizes 1000,10000 --dim 256 --queries 20 --iterations 3`),
  `ENGRAPHIS_VECTOR_CACHE_BYTES=0` vs 64 MiB cache (`setup_included_in_latency: false`):
  p50 `16.234 ms -> 0.194 ms` (`p95 21.306 ms -> 0.303 ms`) at 1,000 vectors, `80.929 ms -> 2.448 ms`
  (`p95 96.132 ms -> 3.008 ms`) at 10,000 vectors (`result_ids_sha256` `e1b11010...`, `4676dc67...`).
- **Chunking (quality per token)**: `eval/chunking_eval.py` over `eval/datasets/longdoc.jsonl`
  ingests a multi-topic corpus twice: once as one memory per document (`whole`) and once with
  sub-file `ChunkingExtractor` (`chunked`), then queries both through the real recall pipeline.
  The checked-in corpus is explicitly marked trusted eval data so the measurement isolates
  chunking from the production trust gate, which excludes arbitrary raw imports from normal
  agent context. On the deterministic embedder, **recall@5 is 1.000 for both modes; mean
  retrieved top-5 content falls from 740.3 to 214.3 tokens (526.0 fewer, 71.1% lower, about
  3.5× smaller), while the smallest returned evidence-holding memory falls from 162.2 to 42.4
  tokens (119.8 fewer, 73.9% lower, about 3.8× smaller).** These aggregates are evidence ID
  `offline-chunking` in the registry above. Pass `--embed-model
  sentence-transformers/all-MiniLM-L6-v2` to run a model-dependent experiment; do not publish
  that result without a new immutable artifact and pinned model revision.
- **Full-pipeline latency + quality**: `eval/performance.py` times the shipped semantic +
  lexical + graph + fusion + scoring + rerank + packing path after warmup, with reinforcement
  disabled so repeated measurements do not mutate their corpus. It reports p50/p95/p99 latency,
  retrieval quality, packed context tokens, and full/compact JSON-shape payload proxies in one
  JSON-safe schema. Its legacy `quality` fields score all candidate chunks returned before
  context packing; additive `packed_quality` fields score only chunks admitted to reader context.
  Payload proxies are sampled once per question, independently of the number of timed iterations;
  they are not serialized MCP envelopes or transport responses. In the
  registered CodeMem run, 26 payload samples total **24,590** full-proxy
  `engraphis.regex.v1` tokens versus **11,138** compact-proxy tokens, avoiding **13,452** proxy
  tokens (**54.71% lower**), while 260 recalls are timed. Packed context across the same 26
  samples averages **85.38** tokens and reaches **108** under a 1,500-token cap; Recall@5,
  hit@5, and answer-token recall remain 1.000 for the legacy candidate-page view. The registered
  v9 artifact predates `packed_quality` and retains no inferred packed-quality result.
  The new artifact reports candidate and packed Recall@5, Hit@5, and answer-token recall
  separately; all six aggregates are 1.000 on these 26 questions.
  These aggregates are evidence ID
  `offline-performance` in the registry above. `--filler-memories`, `--candidate-k`, and
  `--retrieval-profile` make scaling and routing experiments executable, but their results need
  separate evidence before publication.
- **Exact vector scale envelope**: `eval/vector_scale.py` measures the production
  `NumpyVectorIndex` directly at requested corpus sizes with deterministic normalized vectors and
  queries. It records a corpus fingerprint, result hashes, environment, and observed
  p50/p95/p99 search envelopes. It intentionally has no pass/fail latency threshold: the output
  describes the measured machine and workload, not a universal capacity cutoff. Pair it with
  `eval/performance.py` before making a deployment decision because direct vector search excludes
  the rest of the recall pipeline. Its `engraphis-vector-scale/v1` JSON is a local diagnostic, not
  an `engraphis-benchmark/v2` public evidence artifact.
- **Proactive ranking calibration**: `eval/proactive_ranking.py` compares the previous and current
  importance-retention floors on a small deterministic queryless-ranking fixture. It reports
  top-1 accuracy and minimum expected margins for that fixture only. It is a scoring regression,
  not evidence of general recall quality or user-task performance.
- **Workload context economy**: `eval/context_economy.py` compares three executable strategies
  across every question in a workload: uncapped full-history replay, a contiguous recency window
  at the same hard budget, and shipped Engraphis hybrid recall + packing. It reports evidence and
  answer-token quality, cumulative reader-context tokens, a conservative total that charges one
  complete source-token pass to indexing, and the query-count break-even point. The default is
  deterministic/offline; `--embed-model` enables a real retrieval model, while
  `--format locomo|longmemeval` reuses the established external loaders.
- **Agent productivity**: `eval/productivity.py` compares a capped full-history baseline,
  always-on retrieval, and
  adaptive context through a complete answer-and-correction loop. It reports completed tasks,
  first-attempt errors, abstentions, corrections, agent turns, memory calls, wall-clock latency,
  and all question/context/output tokens. The bundled agent is deterministic, receives no gold
  answer, and is identified in every report; inject a real agent callable for model-specific
  results. Optional provider telemetry is reported separately from the deterministic token
  counter and is not a provider billing estimate.
- **Dashboard graph layout settle**: `eval/graph_every_bench.py` drives the Every-node
  dashboard engine's real worker (`engraphis-graph-every-worker.js`) through a
  `prepare → settled` round-trip over synthetic node/link loads and reports wall-clock settle
  time plus the scaling ratio across sizes. It measures initial layout cost only: camera pans
  and zooms never touch the worker (they are GPU-uniform updates), so no per-frame number can
  come out of this harness and none should be quoted. Results are host- and Node-version
  dependent local diagnostics, not registered public evidence; run the harness on the target
  class of machine before quoting a figure.

The context-economy and productivity tools intentionally report when a small workload does not
benefit from memory, and the external loaders expose retrieval-quality tradeoffs rather than
hiding them. Their prior local results are not retained as public numbers because no matching
redacted immutable artifact is checked in. Run the registered protocol and publish the resulting
artifact before making a quantitative claim.

### Reproduce

```bash
# Correctness gate (deterministic, no download)
python -m pytest tests/ -q
python -m eval.harness --dataset eval/datasets/sample.jsonl --k 5
python -m eval.harness --dataset eval/datasets/codemem.jsonl --k 5
python -m eval.harness --dataset eval/datasets/graph_multihop.jsonl --k 5
python -m eval.ablation
python -m eval.performance --dataset eval/datasets/codemem.jsonl --k 5 --iterations 10
python -m eval.performance --dataset eval/datasets/codemem.jsonl --k 5 \
  --candidate-k 25 --candidate-depth adaptive --retrieval-profile auto --iterations 10
python -m eval.context_economy --dataset eval/datasets/codemem.jsonl \
  --token-budget 512 --k 5
python -m eval.productivity --dataset eval/datasets/codemem.jsonl \
  --max-context-tokens 512 --retrieval-token-budget 256
python -m eval.performance --dataset eval/datasets/codemem.jsonl --k 5 \
  --iterations 5 --filler-memories 1000
# Direct NumPy search envelope at representative corpus sizes; timings are machine-specific.
python -m eval.vector_scale --sizes 1000,10000,100000 --queries 20 --iterations 3 --json
# Deterministic queryless-ranking calibration fixture.
python -m eval.proactive_ranking
# Canonical latency/resource protocol: requires >=1,000 queries and five processes.
python -m eval.performance --dataset fixed-1000-plus.jsonl --acceptance-matrix --processes 5

# External retrieval diagnostics (downloads all-MiniLM-L6-v2; not QA/leaderboard results)
python -m eval.external --dataset longmemeval_s.json --format longmemeval --k 10
python -m eval.external --dataset locomo10.json      --format locomo      --k 10
# Complete external-dataset coverage with an immutable embedding revision. These runs are
# retrieval-only diagnostics, not official benchmark-harness or leaderboard results. Completed
# public-safe artifacts and measured results are listed in the benchmark expansion report.
python -m eval.external --dataset longmemeval_s.json --format longmemeval --canonical \
  --embed-revision <40-character-model-commit> --json external-longmemeval.json
python -m eval.external --dataset locomo10.json --format locomo --canonical --no-resolve \
  --embed-revision <40-character-model-commit> \
  --locomo-repair-manifest eval/datasets/locomo10_repair_manifest.json \
  --json external-locomo.json
python -m eval.context_economy --dataset locomo10.json --format locomo \
  --embed-model sentence-transformers/all-MiniLM-L6-v2 --token-budget 512 --k 10 --no-resolve
```

Canonical external mode requires an exact lowercase 40-character embedding commit and a semantic
embedder; dependency or model-load failure is fatal instead of silently falling back to hashing.
Every report records `embedding`, `dataset_sha256`, `source_cases`, `normalized_cases`, and
`configuration` provenance so a result can be attributed to the actual data and retrieval setup.

The official ten-conversation LoCoMo JSON contains delimiter-packed IDs, two mechanical ID
typos, and three references that cannot be normalized syntactically. The adapter normalizes only
the unambiguous forms. The checked-in repair manifest is bound to the official source SHA-256,
names every remaining replacement/removal, must be fully consumed, and is recorded in the JSON
report with its own hash. Any source update, unused repair, or unresolved ID fails the run. This
repairs retrieval references only; it does not claim to correct LoCoMo's semantic answer labels.

The earlier private pinned retrieval diagnostic was the pre-publication state. Current complete
LoCoMo and LongMemEval retrieval diagnostics are retained as separate public-safe artifacts in the
[benchmark expansion report](docs/BENCHMARK_EXPANSION_RESULTS.md), with source, model, configuration
and checksum boundaries. Those values remain evidence-retrieval metrics, not end-to-end QA accuracy
or an official LoCoMo leaderboard score.

## Jev-assisted route-selection probe (provider-backed, exploratory)

On 2026-10-03, the configured BYOK client ran `eval/jev_recall_quality.py` against 40 generated
public synthetic tasks (10 each for lexical identifiers, graph relationships, temporal changes,
and procedural context). Each call sent only the task query and at most two locally generated
routes; no recalled memory bodies or stored user data were sent. Jev selected a route on all 40
calls, but the baseline and Jev-assisted means were identical: nDCG@5 **0.740773**, Recall@5
**0.75**, and answer-token coverage **0.75**. Every paired 95% interval was zero, so the
improvement/non-inferiority gate did not pass. This synthetic probe does not establish a benefit
on held-out user workloads, and no retrieval-quality improvement is claimed.

The harness caps a run at 40 provider requests, makes at most one request per task, and requires
explicit `--allow-remote` consent. Repeating it can consume BYOK provider usage:

```bash
python -m eval.jev_recall_quality --allow-remote --max-requests 40 --timeout 8
```

This exploratory provider run is separate from the registered offline artifact and the benchmark
graphic below; it is not a general benchmark or customer-workload evaluation.

## What we do NOT yet claim

- **No official end-to-end LLM QA accuracy.** The deterministic productivity agent measures the
  complete local control loop, not a frontier answering model. Official LoCoMo / LongMemEval QA
  still requires a pinned answering model and evaluator.
- **No hosted-service latency comparison.** The in-repo p50/p95/p99 benchmark covers the local
  reference pipeline and records its environment; unlike environments are not compared.
- **No neutral third-party ranking.** We have not run an external eval platform.
- **No provider bill estimate.** Context-economy counts reader evidence under its named counter.
  It excludes system/tool prompts, questions, completions, prompt caching, provider pricing,
  compute, and storage. Its indexing-inclusive total is a conservative text-volume proxy.

Every publishable run should emit the `engraphis-benchmark/v2` envelope: dataset/config hashes,
per-question records, explicit exclusions, fixed-budget context curves, and deterministic
stratified or paired bootstrap confidence intervals. Every run names its token counter.
Noncanonical offline fixtures may identify a deterministic estimate; canonical public evidence
requires the exact pinned reader tokenizer and immutable model revision. The lightweight CI
fixtures validate that machinery; they are not a claim about external benchmark performance.

Public journey and external retrieval exports identify producer code by unique
repository-relative source names. Private dataset, conversation, repair, and
LongMemEval-V2 inputs use stable role names such as `inputs/dataset` or
`inputs/haystack`; their directories are never published.
Each name remains bound to its SHA-256 and byte count. The shared envelope keeps
basename-only defaults for other callers and historical artifacts; exporters opt in
with explicit `source_names` and verify the completed envelope against evaluated bytes.

The benchmark context metric reads strict recall usage fields rather than inferring prompt size:
`budget_tokens`, `context_tokens`, `source_tokens`, `saved_tokens`, `savings_ratio`,
`packed_count`, `omitted_count`, and `token_counter`. Use `engraphis_recall_context` for a
hard-budget prompt packet; legacy `engraphis_recall` remains available in full or compact response
mode for compatibility.

### Canonical public artifacts

Use `python -m eval.benchmark --input report.json --output artifacts/run.json` to validate a
report and write sorted, immutable JSON plus `run.json.sha256`. The command permits an identical
retry but refuses to replace a different artifact at the same path. For an official
LongMemEval-V2 run, add `--canonical`: this requires a profile with an exact benchmark repository
revision, dataset revision, reader model revision, and embedding model revision. The checked-in
profile pins immutable upstream commits; replacing any revision with a mutable tag fails
validation. Canonical profiles label the baseline (`no_retrieval`, `lexical_only`, `dense_only`,
`dense_lexical_rrf`, `full_hybrid`, `full_history`, `no_graph`, `no_reranker`,
`no_temporal_resolution`, or `whole_document`) and declare the required fixed context-budget
matrix: 256, 512, 1024, 2048, and 4096 tokens. Canonical in-repo reports rerun every question at
all five budgets and validate each aggregate against its per-question evidence. The checked-in
LongMemEval-V2 memory-module configuration sets the official adapter's operating point to 1,024
tokens; that single official point must not be presented as a five-point curve.

`eval.external --canonical` refuses `--limit` and rejects a normalized output that omitted source
cases. Retrieval-only abstention/no-evidence records remain visible in the artifact's
`exclusions`; they are not counted as evidence-retrieval scores.

Official LongMemEval-V2 output can be converted into a public-safe QA artifact with
`python -m eval.longmemeval_v2_evidence`. The exporter requires the completion manifest written by
the pinned runner after a successful, complete official run. It binds the exact per-question
output, questions, haystack, trajectories, memory configuration, matrix manifest, seed, clean
official checkout, and recorded environment. The public artifact keeps the official QA score,
fixed-reader context token count, aggregate source-file digests, repository state, and artifact
checksum. It removes raw questions, answers, prompts, reader output, and retrieved context, and
does not publish per-record content fingerprints. See the
[`public benchmark runbook`](docs/PUBLIC_BENCHMARK_RUNBOOK.md) for the end-to-end operator sequence.

### LongMemEval-V2 memory-module adapter

`eval.longmemeval_v2.EngraphisLongMemEvalV2Memory` follows the official
`memory_modules.memory.Memory` interface at LongMemEval-V2 commit
`6f020ac2fc3275e46c706d3406e02c3ed79b7be2`. When imported in that environment, its
`@register_memory` decorator registers `memory_type="engraphis"`; use the checked-in
[`eval/configs/longmemeval_v2_engraphis.json`](eval/configs/longmemeval_v2_engraphis.json)
with the official harness. The config pins `Qwen/Qwen3-Embedding-8B` to revision
`1d8ad4ca9b3dd8059ad90a75d4983776a23d44af`; mutable embedding revisions are rejected, and a
canonical adapter run fails instead of relabeling the deterministic offline fallback as Qwen.
First materialize the six declared variants at all five token budgets:

```bash
python -m eval.longmemeval_v2_matrix \
  --output "$ENGRAPHIS_EVIDENCE_RUN_DIR/configs"
```

This writes a 30-run manifest: balanced, planner, episodic-cap, planner-plus-episodic-cap, and
matched `context_k=2` comparators for both capped variants, each at 256, 512, 1,024, 2,048, and
4,096 evidence tokens. Run each manifest cell through `python -m eval.run_longmemeval_v2` with all
eight `--engraphis-*` completion-receipt arguments. The wrapper imports the adapter before the
official registry builds the memory module, forces the pinned reader processor revision, and
delegates the remaining official harness arguments unchanged. Only after a successful return does
it verify that the output question IDs exactly cover the source question IDs and write the
immutable execution manifest.

The checked-in configuration is canonical only when the adapter resolves the pinned Qwen reader
processor at `c202236235762e1c871ad0ccb60c8ee5ba337b9a`. The wrapper refuses a dirty or non-pinned
official checkout and refuses to start if the optional processor dependency or immutable revision
is unavailable; the local regex counter is never silently relabeled as a reader budget. The
recorded budget counts each returned context item's content with that reader tokenizer (without
prompt framing or inter-item separators), so it is a hard **evidence-item content** budget, not a
claim about total chat-prompt tokens. Packed sources are returned as separate context items,
preserving the largest fitting evidence prefix instead of dropping one oversized monolithic item.
Every official per-question row reports inserted and retrieved counts by memory type. A
memory-type-cap claim additionally requires at least two populated inserted types, so a nominal cap
over a single-type workload cannot qualify as evidence. The adapter does not download benchmark
data or call the reader/evaluator; the official harness owns those steps.

## External evidence status and remaining executions

1. **Run the official LongMemEval-V2 reader and evaluator.** The adapter, pinned runner, and
   redacted evidence exporter are implemented. The exact upstream commit boots in an isolated
   Python 3.11 environment and the wrapper reaches the official harness CLI. The dataset, pinned
   Qwen reader, and embedding assets require substantial storage and compute; no canonical QA
   score is claimed until that run completes.
2. **Publish production-backend latency.** Run `eval/performance.py` with the real embedder and
   sqlite-vec/backend configuration on a fixed machine class and corpus scale.
3. **Run the fixed-budget curve on the complete official datasets.** The v2 harness now measures
   every question at 256, 512, 1,024, 2,048, and 4,096 evidence tokens and validates the
   per-question records, aggregates, and pinned reader-tokenizer identity. Publish the curve only
   after complete official runs produce immutable artifacts for every point.
4. **Run an external evaluation platform** once (1)–(3) exist.

Do not make all evidence lanes variants of explicit factual recall. Executable offline adapters
now cover:

- [MemoryAgentBench](https://github.com/HUST-AI-HYZ/MemoryAgentBench): incremental multi-turn
  learning, long-range understanding, and conflict/consolidation inputs.
- [LoCoMo-Plus](https://github.com/xjtuleeyf/Locomo-Plus): an old implicit constraint must affect
  a later response even when the later cue does not restate the remembered fact.
- [Mem2ActBench](https://github.com/Cantaloupe-M/Mem2ActBench): memory must select a tool and
  ground its arguments, not merely return a passage. The current adapter measures retrieval and
  expected tool-argument context coverage, not generated tool-call success.

```bash
python -m eval.agent_benchmarks --dataset memoryagentbench.json \
  --format memoryagentbench
python -m eval.agent_benchmarks --dataset locomo_plus.json \
  --format locomo_plus
python -m eval.agent_benchmarks --dataset qa_dataset.jsonl \
  --conversations toolmem_conversation.jsonl --format mem2actbench \
  --artifact artifacts/mem2actbench.json
```

Use `--artifact` on any of these commands to write a redacted, immutable evidence envelope plus
an adjacent SHA256 file. The ordinary console/`--json` report is private run material and may
contain source questions for debugging.

### Upstream-data diagnostics and publication scope

The LoCoMo-Plus and MemoryAgentBench adapters have been exercised against upstream data and remain
queued for their own public-safe retrieval artifacts. Rerun each pending adapter with `--artifact`,
publish the redacted immutable envelope and checksum, and add its suite/config binding before
quoting a number. Mem2ActBench's declared small retrieval diagnostic is complete and has a checked-in
artifact; its exclusion and memory-cardinality figures are source-preparation metadata in the
public source lock, not product or action-success metrics. None of these lanes is an official
leaderboard, answer-quality, or marketing result.

The MemoryAgentBench loader accepts both its aligned public JSON export and the Hugging Face
dataset-server `rows[].row` envelope. Rows without gold evidence remain useful for answer-token
coverage, but are excluded from retrieval aggregates and counted separately as
`retrieval_scored_questions`.

For paired code-agent runs, execute the same tasks with the same model, tools, machine, and
deterministic success oracle under `full_history` and `engraphis`. Then analyze the content-free
run records with:

```bash
python -m eval.code_agent_ab --full-history full-history.jsonl \
  --engraphis engraphis.jsonl --output paired-report.json
```

The analyzer rejects unmatched task IDs and different success oracles, then reports paired
bootstrap intervals for task success, input/output/tool tokens, retries, latency, and optional
cost. Its aggregate output does not echo task IDs or oracle commands. It does not launch an agent
or invent a task-success oracle.

## Optimization experiments to run before changing defaults

1. **Budget-aware packing**: compare full source, safe summary, sentence-aligned safe summary
   excerpt, and raw-source excerpt at fixed budgets. Gate on support/answer retention and
   qualifier preservation, not token count alone.
2. **Adaptive retrieval work**: `--candidate-depth adaptive` is an opt-in performance experiment.
   It keeps wider graph/code pools and reduces routine lexical/balanced pools while reporting the
   requested and actual depth. A local experiment motivated this option, but no public number is
   retained because its machine-specific artifact is not in the evidence registry. Keep the
   default fixed until complete external categories meet predeclared quality margins.
3. **Packing-pressure consolidation**: prioritize memory families that are frequently recalled,
   repeatedly omitted, or costly per useful token. Count write/index/storage cost as well as later
   reader-context savings.
4. **Tokenizer-aware ingestion**: implemented behind the chunk extractor. The dependency-free
   default remains `engraphis.chars4.v1`; an explicitly configured Hugging Face reader tokenizer
   enforces prose chunk and overlap budgets and records its identity in chunk metadata. Continue
   measuring tokens-to-evidence, recall, and storage/index growth together before recommending a
   model-specific default.
5. **Bulk ingestion**: add batch embedding plus a transaction-aware vector upsert path, then rerun
   the complete MemoryAgentBench Test-Time Learning input. Gate this on identical stored-memory,
   provenance, graph-link, and temporal-resolution outcomes, not throughput alone.
6. **Scoped caches**: benchmark query embeddings and repeat-recall results keyed by workspace,
   repo, time anchors, profile, and corpus version. Test invalidation correctness before claiming
   latency gains.
7. **Privacy-safe real usage**: use `engraphis_context_savings` to let each workspace inspect
   aggregate source/context/saved tokens already present in content-free receipts. Keep unlike
   token counters separate and require a valid receipt chain before treating totals as auditable.

## Evaluation question

The predeclared question is whether the full vector + lexical/BM25 + sparse PPR graph + calibrated
rerank pipeline, bi-temporal resolution, and grounded abstention produce higher evidence recall
per injected token than the registered baselines. The answer must come from a complete,
machine-readable artifact with paired confidence intervals; otherwise the release reports
“no demonstrated improvement.”
