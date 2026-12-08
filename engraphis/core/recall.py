"""Hybrid recall engine.

Pipeline: scope/time filter → hybrid candidate generation (semantic vector + lexical + graph)
→ RRF fusion → retention-aware weighted scoring → rerank → context packing → reinforce.

The arms are pluggable:
* vector  — declared semantic embedders through any ``VectorIndex`` (NumPy reference now;
            sqlite-vec/Qdrant later); disabled for feature hashing and undeclared adapters
* lexical — ``Store.fts_search`` (FTS5/BM25, with fallback)
* graph   — Personalized PageRank over the entity/link graph (``core.graphrank``),
            seeded at the query's entities; ``graph_mode="1hop"`` keeps the older
            1-hop entity expansion for comparison/ablation
"""
from __future__ import annotations

import functools
import hashlib
import inspect
import json
import logging
import math
import os
import queue
import re
import threading
import time
from dataclasses import dataclass, field, replace
from itertools import islice
from typing import Any, Callable, Optional, SupportsFloat, SupportsIndex, cast

import numpy as np

from engraphis.core import scoring
from engraphis.core.context import DeterministicContextPacker
from engraphis.core.evidence import exact_value_binding
from engraphis.core.graph_policy import UniformGraphTraversalPolicy
from engraphis.core.graphrank import personalized_pagerank
from engraphis.core.interfaces import (
    AdvisoryQueryPlanner,
    Candidate,
    ContextPacker,
    ContextUsage,
    GraphLayer,
    GraphTraversalPlan,
    GraphTraversalPolicy,
    CandidateDepthPolicy,
    MemoryType,
    embedder_capabilities,
    MemoryRecord,
    PackedChunk,
    PlannedQuery,
    QueryPlanner,
    Reranker,
    RetrievalPlan,
    RetrievalPolicy,
    SearchFilter,
    embed_texts,
    embedding_source_requires_locality,
    embedding_space_fingerprint,
    is_secret_memory,
)
from engraphis.core.retrieval_policy import (
    CANDIDATE_DEPTH_MODES,
    DeterministicRetrievalPolicy,
    ProfileConfig,
    RETRIEVAL_PROFILES,
    apply_retrieval_recipe,
    profile_config,
)
from engraphis.core.query_planner import (
    DeterministicQueryPlanner,
    MAX_PLANNED_PRIORITY,
    MAX_PLANNED_QUERIES,
    PLANNING_MODES,
)
from engraphis.core.poisoning import (
    edge_provenance_prompt_eligible,
    inspection_eligible,
    prompt_eligible,
    remote_processing_allowed,
)
from engraphis.core.store import (
    IN_CLAUSE_CHUNK,
    Store,
    _is_memory_database_path,
    memory_matches_filter,
    now_ts,
)
from engraphis.core.textutil import jaccard, tokenize
from engraphis.core.vector_repair import canonical_search_required, index_repair_identity
from engraphis.core.vector_search import canonical_vector_search


logger = logging.getLogger("engraphis.core.recall")


def _exact_identifier_pattern(query: str) -> Optional[re.Pattern[str]]:
    """Recognize a literal lookup without changing natural-language ranking."""
    identifier = query.strip().casefold()
    if not re.fullmatch(r"[a-z0-9]+(?:[-_/.][a-z0-9]+)+", identifier):
        return None
    return re.compile(r"(?<!\w)(?<!\w[./-])" + re.escape(identifier) + r"(?!\w|[./-]\w)")


# Prompt-safe recall may search farther than ordinary recall because backends cannot
# filter provenance. Keep the second page bounded so a mostly untrusted import never
# turns one prompt build into a full-scope scan.
PROMPT_ONLY_MIN_CANDIDATES = 256
PROMPT_ONLY_MAX_CANDIDATES = 1024

# Provenance sources that mark a memory as the durable *product* of consolidation
# (sleep-time distill digests, schema-distilled facts, and entity profiles — see
# core/consolidate.py).  Recall gives these consolidated summaries a small,
# deterministic additive bonus after normalization so a digest retrieved alongside
# its raw source episodes is preferred, while an ordinary memory is never penalized.
CONSOLIDATION_SOURCES = frozenset({
    "consolidation",
    "structured_consolidation",
    "profile_consolidation",
})
# Additive bonus applied to the fused score of consolidated digests/profiles once
# every arm contribution has been min-max normalized.  Deliberately small: it is a
# preference signal, not a relevance substitute — a raw episode that actually matches
# the query keeps outranking a digest the query merely grazes.
CONSOLIDATION_BONUS = 0.05
# Default per-arm candidate depth when the operator sets neither
# ``arm_candidate_k_cap=`` nor ``ENGRAPHIS_RECALL_ARM_CANDIDATE_K``. The selected
# retrieval profile carries the same value as ``arm_candidate_k_default`` and wins
# over this module default; an explicit operator cap wins over both. The caller's
# requested candidate_k always stays a floor, never a victim of the cap.
ARM_CANDIDATE_K_DEFAULT = 200
# Floor for the raw-cosine confidence multiplier (see ``_fuse_query_runs``). A
# singleton vector result min-max normalizes to 1.0 even when its raw cosine is
# near zero; calibration multiplies rank evidence by the clamped cosine so the
# singleton keeps its measured support instead of a false 1.0.
SEMANTIC_CONFIDENCE_FLOOR = 0.0


@dataclass
class RecallResult:
    chunks: list[dict] = field(default_factory=list)
    context: str = ""
    count: int = 0
    packed_chunks: list[PackedChunk] = field(default_factory=list)
    usage: Optional[ContextUsage] = None
    valid_at: Optional[float] = None
    known_at: Optional[float] = None
    historical: bool = False
    retrieval_profile: str = "balanced"
    candidate_depth_mode: str = "fixed"
    candidate_k_requested: int = 50
    candidate_k_used: int = 50
    candidate_depth_reason: str = "fixed requested depth"
    adaptive_stop_reason: str = ""
    # This is a diagnostic ratio over the selected packing input, not a gold-evidence
    # score.  It makes the budget/depth tradeoff visible without claiming answer
    # correctness from a reader-independent recall call.
    packed_candidate_coverage: Optional[float] = None
    packing_mode: str = "legacy"
    retrieval_recipe: str = "default"
    retrieval_trace: Optional[list[dict[str, Any]]] = None
    context_revision: str = ""
    planning_mode: str = "off"
    planning_details: Optional[dict[str, Any]] = None
    graph_traversal_details: Optional[list[dict[str, Any]]] = None
    token_counter: Optional[Callable[[str], int]] = field(default=None, repr=False)
    # Safety metadata is kept off the public chunk projection.  Consumers which make
    # a trust-sensitive decision (grounded recall) can still honour a record's
    # quarantine state without exposing arbitrary user metadata through recall().
    source_metadata: dict[str, dict] = field(default_factory=dict, repr=False)
    # Capabilities are public response metadata, not a score.  In particular, the
    # deterministic feature-hashing fallback must never be mistaken for semantic recall.
    degraded_mode: bool = False
    semantic_support: bool = True
    embedding_mode: str = "semantic"
    degraded_reason: str = ""
    vector_search_ready: bool = True
    vector_index_repairs_pending: Optional[int] = None
    vector_search_source: str = "configured"
    diagnostics_v1: Optional[dict] = None
    # Effective output limit after applying retrieval_recipe. Appended for
    # compatibility with callers that construct RecallResult positionally.
    effective_k: int = 8
    # Advisory metadata is appended so existing positional callers keep their
    # graph, safety, and capability fields in the same positions.
    planning_advisory: Optional[dict[str, Any]] = None


class RecallEngine:
    def __init__(self, store: Store, embedder, vector_index, reranker: Optional[Reranker] = None,
                 *, weights: Optional[dict] = None, recency_tau_days: float = 30.0,
                 token_budget: int = 1500, graph_mode: str = "ppr",
                 context_packer: Optional[ContextPacker] = None,
                 retrieval_policy: Optional[RetrievalPolicy] = None,
                 candidate_depth_policy: Optional[CandidateDepthPolicy] = None,
                 graph_traversal_policy: Optional[GraphTraversalPolicy] = None,
                 query_planner: Optional[QueryPlanner] = None,
                 llm_query_planner: Optional[QueryPlanner] = None,
                 allowance_check: Optional[Callable[[str], bool]] = None,
                 planner_timeout_s: float = 2.0,
                 arm_candidate_k_cap: Optional[int] = None) -> None:
        self.store = store
        self.embedder = embedder
        self.index = vector_index
        self.reranker = reranker
        self.weights = weights or scoring.DEFAULT_WEIGHTS
        self.recency_tau_days = recency_tau_days
        self.token_budget = token_budget
        self.context_packer = context_packer or DeterministicContextPacker()
        self.retrieval_policy = retrieval_policy or DeterministicRetrievalPolicy()
        self.candidate_depth_policy = candidate_depth_policy or DeterministicRetrievalPolicy()
        self.graph_traversal_policy = graph_traversal_policy or UniformGraphTraversalPolicy()
        self.query_planner = query_planner or DeterministicQueryPlanner()
        self.llm_query_planner = llm_query_planner
        self._allowance_check = allowance_check
        self.planner_timeout_s = max(0.0, float(planner_timeout_s))
        # Latency knob: PR #171 widened the prompt-only first arm to
        # ``candidate_k + min(250, candidate_k*3)`` so a 49-fact corpus pays
        # ~5x more matrix-vector cost on the new k=50 default. The selected
        # profile's ``arm_candidate_k_default`` (200) bounds that widening and
        # the escalation ceiling by default; operators can still cap
        # first-page widening via constructor arg or the
        # ``ENGRAPHIS_RECALL_ARM_CANDIDATE_K`` env var (stored here as the
        # explicit override — ``None`` means "follow the profile default").
        # The escalation loop still widens to the effective ceiling if the
        # narrower first page did not collect enough prompt-eligible evidence,
        # so trusted-source recall on the larger k=50 callsite is preserved.
        env_cap_raw = os.environ.get("ENGRAPHIS_RECALL_ARM_CANDIDATE_K", "").strip()
        try:
            env_cap = int(env_cap_raw) if env_cap_raw else None
        except ValueError:
            env_cap = None
        resolved_cap = arm_candidate_k_cap if arm_candidate_k_cap is not None else env_cap
        self._arm_candidate_k_cap = (
            max(1, int(resolved_cap)) if resolved_cap is not None else None
        )
        self._planner_slot = threading.BoundedSemaphore(1)
        self._advisory_planner_slot = threading.BoundedSemaphore(1)
        # Latency knob: an operator may opt in to a narrower prompt-only first
        # arm for small-k callers (k <= 20) where the B2 P2 latency tier
        # widened the search by candidate_k + min(250, candidate_k*3).  Setting
        # ``ENGRAPHIS_RECALL_NARROW_ARM`` to any non-empty, non-zero value
        # switches the formula to ``min(50, candidate_k * 2)`` which is ~2x
        # less work at k=8 (16 vs 32).  This is a recall-quality trade-off:
        # the default wider arm remains untouched unless the operator opts in.
        # The narrow arm is gated on k <= 20 because the regression that
        # motivated the wider arm only showed up on small-k callers, and the
        # larger-k callers need the full widening to find approved evidence.
        narrow_raw = os.environ.get("ENGRAPHIS_RECALL_NARROW_ARM", "").strip()
        self._narrow_arm_opt_in = bool(narrow_raw) and narrow_raw not in ("0", "false", "no")
        # "ppr" (default) = Personalized PageRank over entities+links (multi-hop);
        # "1hop" = the Phase-1 entity expansion, kept for fallback and ablation.
        self.graph_mode = graph_mode

    def recall(self, query: str, flt: Optional[SearchFilter] = None, *, k: Optional[int] = None,
               candidate_k: int = 50, reinforce: bool = False,
               token_budget: Optional[int] = None,
               retrieval_profile: str = "balanced",
               candidate_depth: str = "fixed",
               packing_mode: str = "legacy",
               retrieval_recipe: str = "default",
               diagnostics: bool = False,
               include_untrusted: bool = False,
               prompt_only: bool = False,
               planning: str = "off",
               mtype_limits: Optional[dict] = None,
               arm_config: Optional[ProfileConfig] = None,
               k_supplied: Optional[bool] = None,
               token_budget_supplied: Optional[bool] = None,
               default_token_budget: Optional[int] = None,
               jev_assisted: bool = False, allow_remote: bool = False,
               data_classification: Optional[str] = None) -> RecallResult:
        started = time.perf_counter()
        phase_started = started
        phase_ms: dict[str, float] = {}

        def mark_phase(name: str) -> None:
            # Opt-in observations use disjoint wall-clock intervals. Repeated
            # query arms/pages accumulate; no query or memory content is retained.
            nonlocal phase_started
            if diagnostics:
                ended = time.perf_counter()
                phase_ms[name] = phase_ms.get(name, 0.0) + (ended - phase_started) * 1000
                phase_started = ended

        def finish(result: RecallResult) -> RecallResult:
            if diagnostics:
                from engraphis.core.diagnostics import recall_diagnostics
                mark_phase("response_metadata")
                result.diagnostics_v1 = recall_diagnostics(
                    result, elapsed_ms=(time.perf_counter() - started) * 1000,
                    phase_ms=phase_ms)
            return result

        flt = flt or SearchFilter()
        requested_historical = flt.historical
        snapshot = now_ts()
        effective_valid_at = (
            flt.valid_at if flt.valid_at is not None else snapshot
        )
        effective_known_at = (
            flt.known_at if flt.known_at is not None else snapshot
        )
        flt = replace(
            flt,
            as_of=effective_valid_at,
            valid_at=effective_valid_at,
            known_at=effective_known_at,
        )
        now = effective_valid_at
        supplied_token_budget = (
            token_budget is not None
            if token_budget_supplied is None
            else bool(token_budget_supplied)
        )
        if token_budget is None:
            base_budget = self.token_budget if default_token_budget is None else default_token_budget
        else:
            base_budget = token_budget
        budget = max(0, int(base_budget))
        supplied_k = k is not None if k_supplied is None else bool(k_supplied)
        requested_k, budget, selected_recipe = apply_retrieval_recipe(
            retrieval_recipe,
            k=max(1, int(8 if k is None else k)),
            token_budget=budget,
            k_supplied=supplied_k,
            token_budget_supplied=supplied_token_budget,
        )
        k = requested_k
        requested_packing_mode = str(packing_mode or "legacy").strip().casefold()
        if requested_packing_mode not in {"legacy", "coverage"}:
            raise ValueError("packing_mode must be one of: legacy, coverage")
        requested_profile = str(retrieval_profile or "balanced").strip().casefold()
        if requested_profile not in RETRIEVAL_PROFILES:
            choices = ", ".join(sorted(RETRIEVAL_PROFILES))
            raise ValueError(f"retrieval_profile must be one of: {choices}")
        selected_profile = (
            self.retrieval_policy.profile(query)
            if requested_profile == "auto"
            else requested_profile
        )
        requested_depth_mode = str(candidate_depth or "fixed").strip().casefold()
        if requested_depth_mode not in CANDIDATE_DEPTH_MODES:
            choices = ", ".join(sorted(CANDIDATE_DEPTH_MODES))
            raise ValueError(f"candidate_depth must be one of: {choices}")
        requested_candidate_k = max(1, int(candidate_k))
        candidate_k, candidate_depth_reason = self.candidate_depth_policy.candidate_depth(
            query,
            k=max(1, int(k)),
            ceiling=requested_candidate_k,
            profile=selected_profile,
            mode=requested_depth_mode,
        )
        candidate_k = max(1, min(requested_candidate_k, int(candidate_k)))
        # ``arm_config`` is a composition-time override for controlled offline
        # ablations. Normal callers still use only named RetrievalPolicy profiles,
        # so benchmark labels do not expand the public routing contract.
        config = arm_config or profile_config(selected_profile)
        capabilities = embedder_capabilities(self.embedder)
        vector_search_ready = bool(capabilities["semantic_support"])
        persistent_store = not _is_memory_database_path(self.store.path)
        if vector_search_ready and persistent_store:
            fingerprint = embedding_space_fingerprint(self.embedder)
            vector_search_ready = bool(
                fingerprint and self.store.embedding_space_ready(fingerprint)
            )
            if not vector_search_ready:
                health = self.store.embedding_space_health(fingerprint)
                capabilities["degraded_mode"] = True
                capabilities["semantic_support"] = False
                capabilities["degraded_reason"] = (
                    "semantic vector retrieval is disabled until the configured "
                    "embedding rebuild completes"
                    if health["rebuilding"] else
                    "semantic vector retrieval is disabled because stored vectors "
                    "do not match the configured embedding space"
                )
        capabilities["vector_search_ready"] = vector_search_ready
        # A vector is not automatically semantic evidence. Feature hashing and any
        # unclassified third-party adapter fail closed: keep lexical/graph/code recall,
        # but never query the vector arm or add its cosine to a recall score.
        if not vector_search_ready:
            config = replace(config, vector=False, semantic_scale=0.0)
        planning_mode = str(planning or "off").strip().casefold()
        if planning_mode not in PLANNING_MODES:
            choices = ", ".join(sorted(PLANNING_MODES))
            raise ValueError(f"planning must be one of: {choices}")
        if type(jev_assisted) is not bool or type(allow_remote) is not bool:
            raise ValueError("Jev planning controls must be booleans")
        if allow_remote and data_classification not in {"public", "internal"}:
            raise ValueError("remote Jev planning requires public or internal classification")
        caller_limits = _normalize_mtype_limits(mtype_limits)
        mark_phase("preparation")
        plan, planner_fallback = self._plan_queries(
            query,
            flt,
            selected_profile=selected_profile,
            planning_mode=planning_mode,
            jev_assisted=jev_assisted,
            allow_remote=allow_remote,
            data_classification=data_classification,
        )
        planning_advisory = _planning_advisory(
            plan, planner_fallback, jev_assisted=jev_assisted,
        )
        mark_phase("planning")
        effective_limits = dict(plan.mtype_limits)
        effective_limits.update(caller_limits)
        planned_queries = list(plan.queries)

        # ── arms ─────────────────────────────────────────────────────────────
        # Prompt-facing consumers filter untrusted records after retrieval because
        # vector indexes do not carry provenance. A bounded second page gives trusted
        # evidence a fair chance to survive without turning one prompt-safe recall
        # into repeated full-scope scans when a large import is untrusted.
        prompt_only = bool(prompt_only or not include_untrusted)
        prompt_target = max(1, int(k))
        # Effective per-arm cap: an explicit operator override (``arm_candidate_k_cap=``
        # or ``ENGRAPHIS_RECALL_ARM_CANDIDATE_K``) wins; otherwise the selected
        # profile's ``arm_candidate_k_default`` keeps prompt-only escalation bounded.
        # The caller's requested candidate_k always stays a floor.
        _profile_default = getattr(config, "arm_candidate_k_default", None)
        if _profile_default is None:
            _profile_default = ARM_CANDIDATE_K_DEFAULT
        arm_cap = (
            self._arm_candidate_k_cap
            if self._arm_candidate_k_cap is not None
            else max(1, int(_profile_default))
        )
        candidate_ceiling = candidate_k
        arm_candidate_k = candidate_k
        if prompt_only:
            narrow_arm_active = bool(
                self._narrow_arm_opt_in and max(1, int(k)) <= 20
            )
            if narrow_arm_active:
                arm_candidate_k = max(max(1, int(k)), min(50, candidate_k * 2))
                ceiling_bound = min(
                    PROMPT_ONLY_MAX_CANDIDATES, candidate_k * 4
                )
            else:
                arm_candidate_k = candidate_k + min(250, candidate_k * 3)
                ceiling_bound = min(
                    PROMPT_ONLY_MAX_CANDIDATES,
                    max(PROMPT_ONLY_MIN_CANDIDATES, candidate_k * 16),
                )
            arm_candidate_k = max(
                candidate_k, min(arm_cap, arm_candidate_k)
            )
            if self._arm_candidate_k_cap is not None:
                ceiling_bound = min(ceiling_bound, self._arm_candidate_k_cap)
            candidate_ceiling = max(arm_candidate_k, ceiling_bound)
        adaptive_stop_reason = ""
        run_configs = [
            config if index == 0 and arm_config is not None else profile_config(item.profile)
            for index, item in enumerate(planned_queries)
        ]
        if not vector_search_ready:
            # Planned subqueries can select their own retrieval profile. Apply the
            # degraded-mode clamp after that expansion so planning cannot re-enable
            # feature-hashing vectors for any arm.
            run_configs = [
                replace(run_config, vector=False, semantic_scale=0.0)
                for run_config in run_configs
            ]
        embedded_texts = [
            item.text for item, run_config in zip(planned_queries, run_configs)
            if run_config.vector
        ]
        query_vectors: list[Optional[np.ndarray]]
        mark_phase("preparation")
        if embedded_texts:
            try:
                embedded = embed_texts(self.embedder, embedded_texts, input_type="query")
                if len(embedded) != len(embedded_texts):
                    raise ValueError("semantic embedder returned an unexpected vector count")
                embedded_iter = iter(embedded)
                query_vectors = [
                    next(embedded_iter) if run_config.vector else None
                    for run_config in run_configs
                ]
            except Exception as exc:  # optional backend; preserve non-vector arms
                vector_search_ready = False
                capabilities.update({
                    "degraded_mode": True,
                    "semantic_support": False,
                    "vector_search_ready": False,
                    "degraded_reason": (
                        "semantic query embedding failed; lexical, graph, and "
                        "code retrieval remain available"
                    ),
                })
                run_configs = [
                    replace(run_config, vector=False, semantic_scale=0.0)
                    for run_config in run_configs
                ]
                query_vectors = [None for _ in run_configs]
                logger.warning(
                    "semantic query embedding failed (%s); using non-vector arms",
                    type(exc).__name__,
                )
        else:
            query_vectors = [None for _ in run_configs]
        mark_phase("embedding")

        vector_runtime_failed = False
        while True:
            query_runs = []
            for item, run_config, qvec in zip(
                planned_queries, run_configs, query_vectors
            ):
                query_filter = _planned_filter(flt, item.mtypes)
                if query_filter is None:
                    query_runs.append({
                        "query": item,
                        "config": run_config,
                        "vector": {},
                        "lexical": {},
                        "graph": {},
                        "code": {},
                    })
                    continue
                vec = {}
                mark_phase("candidate_filtering")
                if qvec is not None and not vector_runtime_failed:
                    try:
                        if canonical_search_required(
                            self.index, self.store, unregistered_is_uncertain=False,
                        ):
                            target = index_repair_identity(self.index, self.store)
                            capabilities.update({
                                "degraded_mode": True,
                                "degraded_reason": (
                                    "external vector index completeness is uncertain; "
                                    "canonical exact search is active"
                                ),
                                "vector_index_repairs_pending": (
                                    self.store.vector_index_pending(target) if target else None
                                ),
                                "vector_search_source": "canonical",
                            })
                            vec = dict(canonical_vector_search(
                                self.store, qvec, arm_candidate_k, filter=query_filter,
                            ))
                        else:
                            vec = dict(self.index.search(
                                qvec, arm_candidate_k, filter=query_filter,
                            ))
                    except Exception as exc:  # optional backend; preserve other arms
                        vector_runtime_failed = True
                        capabilities.update({
                            "degraded_mode": True,
                            "vector_search_ready": False,
                            "degraded_reason": (
                                "semantic vector retrieval failed; lexical, graph, and "
                                "code retrieval remain available"
                            ),
                        })
                        logger.warning(
                            "semantic vector retrieval failed (%s); using non-vector arms",
                            type(exc).__name__,
                        )
                mark_phase("vector_search")
                lex = (
                    dict(self.store.fts_search(
                        item.text, arm_candidate_k, filter=query_filter
                    ))
                    if run_config.lexical else {}
                )
                mark_phase("lexical_search")
                graph_plan, graph_policy_fallback = (
                    self._plan_graph_traversal(item.text, query_filter)
                    if run_config.graph else (None, "")
                )
                graph = (
                    self._graph_arm(
                        item.text,
                        query_filter,
                        now,
                        candidate_k=arm_candidate_k,
                        traversal_plan=graph_plan,
                        prompt_only=prompt_only,
                        seed_fallback=run_config.graph_seed_fallback,
                    )
                    if run_config.graph else {}
                )
                mark_phase("graph_search")
                code = (
                    self._code_arm(
                        item.text,
                        query_filter,
                        arm_candidate_k,
                        historical=requested_historical,
                    )
                    if run_config.code else {}
                )
                mark_phase("code_search")
                query_runs.append({
                    "query": item,
                    "config": run_config,
                    "vector": vec,
                    "lexical": lex,
                    "graph": graph,
                    "code": code,
                    "graph_traversal_plan": graph_plan,
                    "graph_traversal_policy": getattr(
                        self.graph_traversal_policy,
                        "identity",
                        type(self.graph_traversal_policy).__name__,
                    ),
                    "graph_traversal_fallback": graph_policy_fallback,
                })

            # Sorted, not raw set order: a set of ids iterates in hash order, which varies
            # with PYTHONHASHSEED, so equal-scored results used to come back in a different
            # order in every process. One batched lookup replaces per-id lookups.
            candidate_ids = sorted({
                memory_id
                for run in query_runs
                for arm in ("vector", "lexical", "graph", "code")
                for memory_id, _score in _finite_arm_items(run.get(arm))
                if isinstance(memory_id, str) and memory_id
            })
            fetched = self.store.get_memories(candidate_ids)
            recs: dict[str, MemoryRecord] = {}
            for mid in candidate_ids:
                rec = fetched.get(mid)
                if (
                    rec
                    and memory_matches_filter(rec, flt, at=now)
                    and (
                        prompt_eligible(rec.provenance, rec.metadata)
                        if prompt_only
                        else inspection_eligible(rec.provenance, rec.metadata)
                    )
                ):
                    recs[mid] = rec

            can_expand = any(
                len(_finite_arm_items(run.get(arm))) >= arm_candidate_k
                for run in query_runs
                for arm, enabled in (
                    ("vector", run["config"].vector),
                    ("lexical", run["config"].lexical),
                    ("graph", run["config"].graph),
                    ("code", run["config"].code),
                )
                if enabled
            )
            enough_records = (
                len(recs) >= prompt_target
                and _mtype_limits_can_fill(recs, effective_limits, prompt_target)
            )
            budget_exhausted = requested_depth_mode == "adaptive" and budget <= 0
            if not prompt_only or enough_records or budget_exhausted or arm_candidate_k >= candidate_ceiling or not can_expand:
                if requested_depth_mode == "adaptive":
                    if budget_exhausted:
                        adaptive_stop_reason = "context_budget_exhausted"
                    elif enough_records:
                        adaptive_stop_reason = "sufficient_records_and_type_limits"
                    elif arm_candidate_k >= candidate_ceiling:
                        adaptive_stop_reason = "candidate_ceiling"
                    elif not can_expand:
                        adaptive_stop_reason = "retrieval_exhausted"
                    else:
                        adaptive_stop_reason = "fixed_scope"
                break
            arm_candidate_k = candidate_ceiling
        mark_phase("candidate_filtering")
        if planning_mode == "auto" and self.llm_query_planner is not None:
            top_vec = max(
                (v for run in query_runs for mid in recs if mid in run["vector"]
                 and isinstance((v := _finite_arm_value(run["vector"][mid])), float)),
                default=0.0,
            ) if vector_search_ready else 0.0
            if top_vec < 0.35:
                query_tokens = tokenize(query)
                top_lex = max(
                    (jaccard(query_tokens, tokenize(f"{rec.title} {rec.content}")) for rec in recs.values()),
                    default=0.0,
                ) if (recs and query_tokens) else 0.0
            else:
                top_lex = 0.0
            allowance_ok = bool(self._allowance_check("interactive")) if self._allowance_check is not None else True
            if (len(recs) == 0 or max(top_vec, top_lex) < 0.35) and allowance_ok:
                extra_runs = self._expand_low_recall_with_llm(
                    query=query, flt=flt, now=now, selected_profile=selected_profile,
                    existing_queries=planned_queries, arm_candidate_k=arm_candidate_k,
                    vector_search_ready=vector_search_ready and not vector_runtime_failed,
                    prompt_only=prompt_only, requested_historical=requested_historical,
                    allow_remote=allow_remote,
                )
                if extra_runs:
                    query_runs.extend(extra_runs)
                    extra_ids = sorted({
                        mid for run in extra_runs for arm in ("vector", "lexical", "graph", "code")
                        for mid, _s in _finite_arm_items(run.get(arm))
                        if isinstance(mid, str) and mid and mid not in recs
                    })
                    if extra_ids:
                        for mid, rec in self.store.get_memories(extra_ids).items():
                            if (rec and memory_matches_filter(rec, flt, at=now)
                                    and (prompt_eligible(rec.provenance, rec.metadata) if prompt_only
                                         else inspection_eligible(rec.provenance, rec.metadata))):
                                recs[mid] = rec
                    plan = RetrievalPlan(
                        queries=plan.queries, mtype_limits=dict(plan.mtype_limits),
                        reason_codes=(*plan.reason_codes[:7], "llm_low_recall_expansion"),
                    )
        if not recs:
            # Telemetry is logged regardless of ``diagnostics`` so operators can
            # see page depth and drop counts without paying for full traces.
            logger.info(
                "recall candidate_k_used=%d rerank_changed=%s type_limit_drops=%d",
                arm_candidate_k, False, 0,
            )
            mark_phase("response_metadata")
            context, packed, usage = _pack_context(
                self.context_packer, query, [], budget, requested_packing_mode,
            )
            mark_phase("packing")
            return finish(RecallResult(
                context=context,
                packed_chunks=packed,
                usage=usage,
                valid_at=flt.valid_at,
                known_at=flt.known_at,
                historical=requested_historical,
                retrieval_profile=selected_profile,
                candidate_depth_mode=requested_depth_mode,
                candidate_k_requested=requested_candidate_k,
                # This is the page depth actually used by the retrieval arms.  A
                # prompt-only recall may have widened it to find approved evidence.
                candidate_k_used=arm_candidate_k,
                candidate_depth_reason=candidate_depth_reason,
                adaptive_stop_reason=adaptive_stop_reason,
                packed_candidate_coverage=(
                    len(packed) / max(len(recs), 1) if requested_depth_mode == "adaptive" else None
                ),
                packing_mode=requested_packing_mode,
                retrieval_recipe=selected_recipe,
                effective_k=requested_k,
                retrieval_trace=[] if diagnostics else None,
                context_revision=_context_revision(usage, packed, context),
                planning_mode=planning_mode,
                planning_advisory=planning_advisory,
                planning_details=(
                    _planning_details(
                        plan,
                        query_runs,
                        recs,
                        effective_limits,
                        [],
                        planner_fallback,
                        _planner_diagnostic_identity(
                            self.query_planner, jev_assisted=jev_assisted,
                        ),
                        rerank_pool_size=0,
                        available_candidates=0,
                        candidate_k_used=arm_candidate_k,
                        arm_counts=_arm_counts(query_runs),
                        rerank_changed=False,
                        scoring=_scoring_summary(config),
                    ) if diagnostics else None
                ),
                graph_traversal_details=(
                    _graph_traversal_details(query_runs) if diagnostics else None
                ),
                token_counter=getattr(self.context_packer, "count_tokens", None),
                **capabilities,
            ))

        arm_state, rrf = _fuse_query_runs(query_runs, recs)
        primary_vec = query_runs[0]["vector"]

        # ── weighted score (+ small RRF nudge for cross-arm agreement) ─────────
        scored: list[Candidate] = []
        score_details: dict[str, dict[str, Any]] = {}
        consolidated_ids: set[str] = set()
        consolidation_evidence_cache: dict[str, tuple[str, ...]] = {}
        _CACHE_MAX = 1000
        # Profile-driven scoring knobs. The selected retrieval profile owns the
        # rerank blend and the consolidation preference; the module constants
        # remain validated fallbacks for foreign configs that lack the fields.
        consolidation_bonus = getattr(config, "consolidation_bonus", CONSOLIDATION_BONUS)
        try:
            consolidation_bonus = float(consolidation_bonus)
        except (TypeError, ValueError, OverflowError):
            consolidation_bonus = CONSOLIDATION_BONUS
        if not math.isfinite(consolidation_bonus) or consolidation_bonus < 0.0:
            consolidation_bonus = CONSOLIDATION_BONUS
        rerank_blend = getattr(config, "rerank_blend", (0.7, 0.3))
        try:
            fusion_weight, rerank_weight = float(rerank_blend[0]), float(rerank_blend[1])
        except (TypeError, ValueError, IndexError, OverflowError):
            fusion_weight, rerank_weight = 0.7, 0.3
        if not math.isfinite(fusion_weight) or not math.isfinite(rerank_weight):
            fusion_weight, rerank_weight = 0.7, 0.3

        def consolidation_evidence_for(record: MemoryRecord) -> tuple[str, ...]:
            cached = consolidation_evidence_cache.get(record.id)
            if cached is not None:
                return cached
            evidence = (
                tuple(_consolidation_evidence(record, store=self.store, flt=flt))
                if _consolidated_source(record) else ()
            )
            if len(consolidation_evidence_cache) >= _CACHE_MAX:
                consolidation_evidence_cache.clear()
            consolidation_evidence_cache[record.id] = evidence
            return evidence
        for mid, rec in recs.items():
            w = self.weights.get(rec.mtype, scoring.Weights())
            adjusted_semantic = arm_state["adjusted"]["semantic"].get(mid, 0.0)
            adjusted_lexical = arm_state["adjusted"]["lexical"].get(mid, 0.0)
            adjusted_graph = arm_state["adjusted"]["graph"].get(mid, 0.0)
            adjusted_code = arm_state["adjusted"]["code"].get(mid, 0.0)
            semantic_score = max(adjusted_semantic, adjusted_code)
            base = scoring.score_memory(
                rec, now=now, weights=w,
                known_at=effective_known_at,
                semantic=semantic_score, lexical=adjusted_lexical,
                graph=adjusted_graph, recency_tau_days=self.recency_tau_days,
            )
            arms = [
                name for name in ("semantic", "lexical", "graph", "code")
                if mid in arm_state["raw"][name]
            ]
            fusion_score = base + 0.5 * rrf.get(mid, 0.0)
            is_consolidated = _consolidated_source(rec)
            if is_consolidated:
                consolidated_ids.add(mid)
                # Small deterministic preference for consolidated digests/profiles
                # (post-normalization profile value; see ``consolidation_bonus``).
                # Kept out of the base score so raw evidence comparisons stay
                # untouched.
                fusion_score += consolidation_bonus
            evidence = (
                list(consolidation_evidence_for(rec))
                if diagnostics and is_consolidated else []
            )
            arm = (
                "code" if "code" in arms
                else (arms[0] if len(arms) == 1 else ("hybrid" if arms else "fused"))
            )
            scored.append(Candidate(
                id=mid, score=fusion_score, arm=arm, record=rec
            ))
            score_details[mid] = {
                "raw": {
                    "semantic": arm_state["raw"]["semantic"].get(mid),
                    "lexical": arm_state["raw"]["lexical"].get(mid),
                    "graph": arm_state["raw"]["graph"].get(mid),
                    "code": arm_state["raw"]["code"].get(mid),
                },
                "normalized": {
                    "semantic": arm_state["normalized"]["semantic"].get(mid, 0.0),
                    "lexical": arm_state["normalized"]["lexical"].get(mid, 0.0),
                    "graph": arm_state["normalized"]["graph"].get(mid, 0.0),
                    "code": arm_state["normalized"]["code"].get(mid, 0.0),
                },
                "profile_adjusted": {
                    "semantic": adjusted_semantic,
                    "lexical": adjusted_lexical,
                    "graph": adjusted_graph,
                    "code": adjusted_code,
                },
                "ranking_score": base,
                "rrf_score": rrf.get(mid, 0.0),
                "fusion_score": fusion_score,
                "rerank_score": None,
                "calibrated_score": fusion_score,
                "arm_agreement": len(arms),
                "arms": arms,
                "consolidation_bonus": (
                    consolidation_bonus if is_consolidated else 0.0
                ),
                "consolidation_source_ids": evidence,
            }
        # A literal identifier lookup must not lose its exact content match to
        # unrelated memories' type/retention priors. Only prioritize candidates
        # that have already passed the normal scope, time and provenance gates.
        identifier_pattern = _exact_identifier_pattern(query)
        exact_identifier_ids = {
            mid for mid, record in recs.items()
            if identifier_pattern is not None
            and identifier_pattern.search(record.content.casefold())
        }

        def ranking_key(candidate: Candidate) -> tuple[bool, float, str]:
            return candidate.id not in exact_identifier_ids, -candidate.score, candidate.id

        # Tie-break on id so equal scores get a stable, process-independent order.
        scored.sort(key=ranking_key)
        for mid in exact_identifier_ids:
            score_details[mid]["exact_identifier_match"] = True

        # ── rerank top-N, keep k ─────────────────────────────────────────────
        # Type limits need candidates beyond the ordinary top-4k window, but sending
        # the complete multi-query union to a cross-encoder creates an avoidable
        # latency/cost hazard. Add the best pre-rerank candidates required to fill k
        # from every eligible memory type; with four types this remains <= 8k.
        pool = _type_aware_rerank_pool(scored, effective_limits, k=max(0, int(k)))
        rerank_k = len(pool) if effective_limits or exact_identifier_ids else k
        mark_phase("fusion_scoring")
        rerank_changed = False
        if self.reranker:
            fused_before = {candidate.id: candidate.score for candidate in pool}
            # Rerankers are injected provider boundaries. Give them Candidate copies so
            # a mutate-then-raise implementation cannot corrupt the fused fallback.
            rerank_input = [replace(candidate) for candidate in pool]
            rerank_failed = False
            try:
                raw_reranked = self.reranker.rerank(query, rerank_input, rerank_k)
            except Exception as exc:
                rerank_failed = True
                logger.warning(
                    "reranker failed (%s); using fused ranking",
                    type(exc).__name__,
                )
                raw_reranked = []
            pool_by_id = {candidate.id: candidate for candidate in pool}
            reranked: list[Candidate] = []
            seen_reranked: set[str] = set()
            for candidate in raw_reranked if isinstance(raw_reranked, list) else []:
                if not isinstance(candidate, Candidate) or candidate.id in seen_reranked:
                    continue
                canonical = pool_by_id.get(candidate.id)
                if canonical is None:
                    continue
                try:
                    rerank_score = float(candidate.score)
                except (TypeError, ValueError, OverflowError):
                    continue
                if not math.isfinite(rerank_score):
                    continue
                canonical.score = rerank_score
                reranked.append(canonical)
                seen_reranked.add(candidate.id)
            if reranked:
                rerank_raw = {
                    candidate.id: float(candidate.score) for candidate in reranked
                }
                changed = any(
                    abs(
                        rerank_raw[candidate.id]
                        - fused_before.get(candidate.id, 0.0)
                    ) > 1e-12
                    for candidate in reranked
                )
            else:
                if pool and rerank_k > 0 and not rerank_failed:
                    logger.warning(
                        "reranker returned no valid candidates; using fused ranking"
                    )
                reranked = pool[:rerank_k]
                rerank_raw = {}
                changed = False
            if changed:
                fusion_norm = scoring.normalize({
                    candidate.id: fused_before.get(candidate.id, 0.0)
                    for candidate in reranked
                })
                rerank_norm = scoring.normalize(rerank_raw)
                for candidate in reranked:
                    candidate.score = (
                        fusion_weight * fusion_norm.get(candidate.id, 0.0)
                        + rerank_weight * rerank_norm.get(candidate.id, 0.0)
                    )
                reranked.sort(key=lambda candidate: (-candidate.score, candidate.id))
            ranked_final = reranked
            rerank_changed = changed
            for candidate in ranked_final:
                detail = score_details[candidate.id]
                detail["rerank_score"] = rerank_raw.get(candidate.id)
                detail["calibrated_score"] = candidate.score
        else:
            ranked_final = pool
        if exact_identifier_ids:
            # Some providers return fewer candidates than requested. Preserve
            # eligible exact matches from the bounded pool in that case too.
            returned_ids = {candidate.id for candidate in ranked_final}
            ranked_final.extend(
                candidate for candidate in pool
                if candidate.id in exact_identifier_ids and candidate.id not in returned_ids
            )
            ranked_final.sort(key=ranking_key)
            # Context packing uses scores as well as order. Keep the literal
            # priority through that boundary instead of allowing lifecycle
            # priors to push the exact match out of the emitted prompt again.
            matches = [c for c in ranked_final if c.id in exact_identifier_ids]
            others = [c.score for c in ranked_final if c.id not in exact_identifier_ids]
            if matches and others:
                lift = max(0.0, max(others) - min(c.score for c in matches) + 1.0)
                for candidate in matches:
                    candidate.score += lift
                    score_details[candidate.id]["exact_identifier_bonus"] = lift
                    score_details[candidate.id]["calibrated_score"] = candidate.score
        mark_phase("reranking")

        final, type_limit_drops = _apply_mtype_limits(
            ranked_final, effective_limits, k=max(0, int(k))
        )
        # Telemetry is logged regardless of ``diagnostics`` so operators can see
        # page depth, rerank movement, and drop counts without full traces.
        logger.info(
            "recall candidate_k_used=%d rerank_changed=%s type_limit_drops=%d",
            arm_candidate_k, rerank_changed, len(type_limit_drops),
        )
        # _apply_mtype_limits excludes candidates without a record. Keep that
        # invariant explicit at this interface boundary so injected rerankers
        # cannot make prompt construction dereference an absent record.
        final_records: list[tuple[Candidate, MemoryRecord]] = []
        for candidate in final:
            record = candidate.record
            if record is not None:
                final_records.append((candidate, record))
        final = [candidate for candidate, _ in final_records]
        final_consolidation_evidence = {
            candidate.id: (
                consolidation_evidence_for(record)
                if candidate.id in consolidated_ids else ()
            )
            for candidate, record in final_records
        }
        mark_phase("selection")

        if reinforce and not requested_historical and final:
            if hasattr(self.store, "write_transaction"):
                with self.store.write_transaction():
                    for c in final:
                        self.store.reinforce(c.id, boost=scoring.INTERACTION_BOOST["recall"])
            else:
                for c in final:
                    self.store.reinforce(c.id, boost=scoring.INTERACTION_BOOST["recall"])
        mark_phase("reinforcement")

        # ``Candidate.score`` is deliberately query-relative: its retrieval arms are
        # min-max normalised before fusion. Publish a separate absolute signal from the
        # raw cosine plus lexical Jaccard. A planner-only candidate may have fallen
        # outside the original vector arm's bounded result set, so recover its cosine
        # from the persisted vector rather than publishing a false zero support value.
        support_cosines = dict(primary_vec)
        original_query_vector = query_vectors[0]
        missing_support = [
            candidate.id for candidate in final
            if candidate.id not in support_cosines
        ]
        if original_query_vector is not None and missing_support:
            query_norm = float(np.linalg.norm(original_query_vector))
            if query_norm > 0:
                for memory_id, vector in self.store.get_vectors(missing_support).items():
                    vector_norm = float(np.linalg.norm(vector))
                    if vector_norm > 0 and vector.shape == original_query_vector.shape:
                        support_cosines[memory_id] = float(
                            np.dot(original_query_vector, vector) / (query_norm * vector_norm)
                        )
        support = {
            candidate.id: _absolute_retrieval_support(
                query, record.content, title=record.title,
                semantic_cosine=support_cosines.get(candidate.id, 0.0),
            )
            for candidate, record in final_records
        }
        chunks = [{
            "id": c.id, "title": record.title, "content": record.content,
            "scope": record.scope.value, "mtype": record.mtype.value,
            "repo_id": record.repo_id, "score": round(c.score, 4), "arm": c.arm,
            # ``score`` stays for compatibility.  ``relative_score`` names its actual
            # contract: compare it only among candidates from this one response.
            "relative_score": round(c.score, 4),
            "absolute_support": round(support[c.id], 4),
            "subject_key": record.subject_key,
            "claim_kind": record.claim_kind,
            "exact_value": exact_value_binding(record.metadata, content=record.content),
            "retention": round(scoring.retention(record.stability, record.last_access, now), 4),
            "provenance": record.provenance,
            # Consolidated digests/profiles expose the ids of the source memories
            # they summarize as citable evidence (never their bodies — see
            # ``_consolidation_evidence``).  Ordinary memories carry no such field.
            "consolidation_source_ids": list(final_consolidation_evidence[c.id]),
        } for c, record in final_records]
        mark_phase("support_and_provenance")
        context, packed_chunks, usage = _pack_context(
            self.context_packer, query, final, budget, requested_packing_mode,
        )
        mark_phase("packing")
        trace = None
        if diagnostics:
            trace = [
                {"id": candidate.id, **score_details[candidate.id]}
                for candidate in final
            ]
        return finish(RecallResult(
            chunks=chunks,
            context=context,
            count=len(final),
            packed_chunks=packed_chunks,
            usage=usage,
            valid_at=flt.valid_at,
            known_at=flt.known_at,
            historical=requested_historical,
            retrieval_profile=selected_profile,
            candidate_depth_mode=requested_depth_mode,
            candidate_k_requested=requested_candidate_k,
            # Report the final, post-widening arm depth rather than the policy's
            # initial candidate depth.  This is diagnostic telemetry, not a limit.
            candidate_k_used=arm_candidate_k,
            candidate_depth_reason=candidate_depth_reason,
            adaptive_stop_reason=adaptive_stop_reason,
            packed_candidate_coverage=(
                len(packed_chunks) / max(len(final), 1) if requested_depth_mode == "adaptive" else None
            ),
            packing_mode=requested_packing_mode,
            retrieval_recipe=selected_recipe,
            effective_k=requested_k,
            retrieval_trace=trace,
            context_revision=_context_revision(usage, packed_chunks, context),
            planning_mode=planning_mode,
            planning_advisory=planning_advisory,
            planning_details=(
                _planning_details(
                    plan,
                    query_runs,
                    recs,
                    effective_limits,
                    type_limit_drops,
                    planner_fallback,
                    _planner_diagnostic_identity(
                        self.query_planner, jev_assisted=jev_assisted,
                    ),
                    rerank_pool_size=len(pool),
                    available_candidates=len(scored),
                    candidate_k_used=arm_candidate_k,
                    arm_counts=_arm_counts(query_runs),
                    rerank_changed=rerank_changed,
                    scoring={
                        "rerank_blend": [fusion_weight, rerank_weight],
                        "consolidation_bonus": consolidation_bonus,
                    },
                ) if diagnostics else None
            ),
            graph_traversal_details=(
                _graph_traversal_details(query_runs) if diagnostics else None
            ),
            token_counter=getattr(self.context_packer, "count_tokens", None),
            source_metadata={
                candidate.id: {
                    **_source_safety_metadata(record),
                    **(
                        {"consolidation_source_ids": list(
                            final_consolidation_evidence[candidate.id]
                        )}
                        if candidate.id in consolidated_ids else {}
                    ),
                }
                for candidate, record in final_records
            },
            **capabilities,
        ))

    def _plan_queries(
        self,
        query: str,
        flt: SearchFilter,
        *,
        selected_profile: str,
        planning_mode: str,
        jev_assisted: bool = False,
        allow_remote: bool = False,
        data_classification: Optional[str] = None,
    ) -> tuple[RetrievalPlan, str]:
        identity = RetrievalPlan((PlannedQuery(query, 1, selected_profile),))
        if planning_mode == "off":
            return identity, "jev_planning_disabled" if jev_assisted else ""

        def planner_filter() -> SearchFilter:
            # Query planning is not a policy boundary. SearchFilter is mutable for
            # legacy compatibility, so never expose the live retrieval filter to an
            # injected planner. Clone its collection fields as well to prevent an
            # in-place list mutation from widening the real query.
            return replace(
                flt,
                scopes=list(flt.scopes) if flt.scopes is not None else None,
                mtypes=list(flt.mtypes) if flt.mtypes is not None else None,
                graph_layers=(
                    list(flt.graph_layers) if flt.graph_layers is not None else None
                ),
            )

        fallback_plan = identity
        advisory_available = isinstance(self.query_planner, AdvisoryQueryPlanner)
        deadline = time.monotonic() + self.planner_timeout_s
        try:
            if jev_assisted and advisory_available and allow_remote:
                # Save local routes before remote work so even an uncooperative
                # advisory cannot discard them. Both phases share one deadline,
                # and each receives a fresh clone of the real search boundary.
                fallback_plan = _sanitize_plan(self._run_planner(
                    query, planner_filter(), timeout_s=max(0.0, deadline - time.monotonic()),
                ), query, selected_profile)
            proposed = self._run_planner(
                query, planner_filter(),
                jev_assisted=jev_assisted and advisory_available,
                allow_remote=allow_remote, data_classification=data_classification,
                timeout_s=max(0.0, deadline - time.monotonic()),
            )
            plan = _sanitize_plan(proposed, query, selected_profile)
            if jev_assisted and not advisory_available:
                return plan, "jev_advisory_unavailable"
            return plan, ""
        except Exception as exc:
            return fallback_plan, _planner_fallback_reason(exc)

    def _run_planner(
        self, query: str, planner_filter: SearchFilter, *, jev_assisted: bool = False,
        allow_remote: bool = False, data_classification: Optional[str] = None,
        timeout_s: Optional[float] = None,
    ) -> RetrievalPlan:
        """Enforce the planner deadline even for a non-cooperative injected backend.

        Python cannot safely kill an arbitrary running function. A single daemon
        worker owns each local/advisory slot; further calls in the same mode fail
        open until a timed-out worker exits. An optional remote request cannot
        occupy the local planner's slot. This bounds both modes independently.
        """
        planner_slot = (
            self._advisory_planner_slot if jev_assisted and allow_remote else self._planner_slot
        )
        timeout = self.planner_timeout_s if timeout_s is None else min(
            self.planner_timeout_s, max(0.0, timeout_s),
        )
        if timeout <= 0 or not planner_slot.acquire(blocking=False):
            raise TimeoutError("planner deadline unavailable")
        deadline = time.monotonic() + timeout
        if jev_assisted:
            if not isinstance(self.query_planner, AdvisoryQueryPlanner):
                planner_slot.release()
                raise RuntimeError("advisory planner is unavailable")
            planner_method = self.query_planner.plan_with_advisory
        else:
            planner_method = self.query_planner.plan
        outcome: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

        def invoke() -> None:
            try:
                remaining = max(0.0, deadline - time.monotonic())
                options = {"filter": planner_filter, "timeout_s": remaining}
                if jev_assisted:
                    if remaining <= 0:
                        raise TimeoutError("planner deadline exhausted")
                    options.update({
                        "allow_remote": allow_remote,
                        "data_classification": data_classification or "internal",
                    })
                outcome.put((True, planner_method(query, **options)))
            except Exception as exc:
                outcome.put((False, exc))
            finally:
                planner_slot.release()

        worker = threading.Thread(
            target=invoke,
            name="engraphis-query-planner",
            daemon=True,
        )
        worker.start()
        worker.join(max(0.0, deadline - time.monotonic()))
        if worker.is_alive():
            raise TimeoutError("planner deadline exceeded")
        try:
            succeeded, value = outcome.get_nowait()
        except queue.Empty as exc:
            raise RuntimeError("planner terminated without a result") from exc
        if succeeded:
            return value
        raise value

    def _run_expansion_planner(
        self, planner: Any, query: str, planner_filter: SearchFilter, *,
        timeout_s: Optional[float] = None,
    ) -> RetrievalPlan:
        """Run the opt-in LLM expansion planner under the shared deadline budget.

        ``llm_query_planner`` is a separate collaborator from ``query_planner``, so it
        cannot go through ``_run_planner``. It still must not run unbounded on the
        caller's thread, so it uses the same slot + daemon-worker + join deadline.
        """
        timeout = self.planner_timeout_s if timeout_s is None else min(
            self.planner_timeout_s, max(0.0, timeout_s),
        )
        if timeout <= 0 or not self._planner_slot.acquire(blocking=False):
            raise TimeoutError("planner deadline unavailable")
        deadline = time.monotonic() + timeout
        outcome: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

        def invoke() -> None:
            try:
                remaining = max(0.0, deadline - time.monotonic())
                outcome.put((True, planner.plan(
                    query, filter=planner_filter, timeout_s=remaining,
                )))
            except Exception as exc:
                outcome.put((False, exc))
            finally:
                self._planner_slot.release()

        worker = threading.Thread(
            target=invoke, name="engraphis-llm-expansion-planner", daemon=True,
        )
        try:
            worker.start()
        except Exception:
            self._planner_slot.release()
            raise
        worker.join(max(0.0, deadline - time.monotonic()))
        if worker.is_alive():
            raise TimeoutError("planner deadline exceeded")
        try:
            succeeded, value = outcome.get_nowait()
        except queue.Empty as exc:
            raise RuntimeError("planner terminated without a result") from exc
        if succeeded:
            return value
        raise value

    def _expand_low_recall_with_llm(
        self, *, query: str, flt: SearchFilter, now: float, selected_profile: str,
        existing_queries: list[PlannedQuery], arm_candidate_k: int,
        vector_search_ready: bool, prompt_only: bool, requested_historical: bool,
        allow_remote: bool = False,
    ) -> list[dict[str, Any]]:
        """Run one bounded LLM query-expansion call when deterministic recall is weak.

        The expansion sends the caller's raw query to the planner, which may be a
        remote backend. It therefore requires explicit ``allow_remote`` consent, is
        screened for credential-like content first, and is dispatched through
        ``_run_planner`` so the bounded deadline applies instead of running unbounded
        on the caller's thread.
        """
        planner = self.llm_query_planner
        if planner is None or not allow_remote:
            return []
        if _looks_sensitive_for_remote(query):
            return []
        cloned_flt = replace(
            flt,
            scopes=list(flt.scopes) if flt.scopes is not None else None,
            mtypes=list(flt.mtypes) if flt.mtypes is not None else None,
            graph_layers=list(flt.graph_layers) if flt.graph_layers is not None else None,
        )
        try:
            sanitized = _sanitize_plan(
                self._run_expansion_planner(
                    planner, query, cloned_flt,
                    timeout_s=min(self.planner_timeout_s, 2.5),
                ),
                query, selected_profile,
            )
        except Exception:
            return []
        seen = {" ".join(item.text.split()).casefold() for item in existing_queries}
        # Never exceed the planned-query ceiling: the expansion appends to queries that
        # are already planned, so cap by the remaining headroom rather than assuming an
        # empty plan.
        headroom = max(0, MAX_PLANNED_QUERIES - len(existing_queries))
        new_items = [
            it for it in sanitized.queries[1:]
            if " ".join(it.text.split()).casefold() not in seen
        ][:headroom]
        if not new_items:
            return []
        run_configs = [
            profile_config(it.profile) if vector_search_ready
            else replace(profile_config(it.profile), vector=False, semantic_scale=0.0)
            for it in new_items
        ]
        embedded_texts = [it.text for it, rc in zip(new_items, run_configs) if rc.vector]
        qvecs: list[Optional[np.ndarray]] = [None] * len(new_items)
        if embedded_texts:
            try:
                embedded = self.embedder.embed(embedded_texts)
                if len(embedded) == len(embedded_texts):
                    it_emb = iter(embedded)
                    qvecs = [next(it_emb) if rc.vector else None for rc in run_configs]
            except Exception:
                pass
        extra_runs: list[dict[str, Any]] = []
        policy_id = getattr(self.graph_traversal_policy, "identity", type(self.graph_traversal_policy).__name__)
        for item, rc, qvec in zip(new_items, run_configs, qvecs):
            qf = _planned_filter(flt, item.mtypes)
            if qf is None:
                continue
            vec: dict[str, float] = {}
            if qvec is not None:
                try:
                    vec = dict(
                        canonical_vector_search(self.store, qvec, arm_candidate_k, filter=qf)
                        if canonical_search_required(self.index, self.store, unregistered_is_uncertain=False)
                        else self.index.search(qvec, arm_candidate_k, filter=qf)
                    )
                except Exception:
                    vec = {}
            lex = dict(self.store.fts_search(item.text, arm_candidate_k, filter=qf)) if rc.lexical else {}
            gp, gfb = self._plan_graph_traversal(item.text, qf) if rc.graph else (None, "")
            graph = (self._graph_arm(item.text, qf, now, candidate_k=arm_candidate_k, traversal_plan=gp,
                                     prompt_only=prompt_only, seed_fallback=rc.graph_seed_fallback)
                     if rc.graph else {})
            code = self._code_arm(item.text, qf, arm_candidate_k, historical=requested_historical) if rc.code else {}
            extra_runs.append({
                "query": item, "config": rc, "vector": vec, "lexical": lex, "graph": graph, "code": code,
                "graph_traversal_plan": gp, "graph_traversal_policy": policy_id, "graph_traversal_fallback": gfb,
            })
        return extra_runs

    def _plan_graph_traversal(
        self,
        query: str,
        flt: SearchFilter,
    ) -> tuple[GraphTraversalPlan, str]:
        """Return an injected policy plan or fail closed to uniform traversal.

        Traversal policy is a soft ranking enhancement, never an availability or
        authorization boundary.  A broken optional policy therefore must not make
        local recall unavailable or change the established uniform PPR fallback.
        """
        try:
            # Policies may receive filter context to explain a plan, but they are
            # not an authority boundary. SearchFilter remains mutable for legacy
            # compatibility, so never expose the live retrieval filter to an
            # injected policy: a buggy/malicious implementation must not widen
            # scope, erase temporal anchors, or loosen graph-layer constraints.
            policy_filter = replace(
                flt,
                scopes=list(flt.scopes) if flt.scopes is not None else None,
                mtypes=list(flt.mtypes) if flt.mtypes is not None else None,
                graph_layers=(
                    list(flt.graph_layers) if flt.graph_layers is not None else None
                ),
            )
            proposed = self.graph_traversal_policy.plan(query, filter=policy_filter)
        except Exception:
            return GraphTraversalPlan(reason_codes=("policy_unavailable",)), "policy_unavailable"
        if not isinstance(proposed, GraphTraversalPlan):
            return GraphTraversalPlan(reason_codes=("invalid_policy_output",)), "invalid_policy_output"
        try:
            # Rebuild a base plan rather than invoking a subclass's method in
            # the hot path. This validates finite, unique weights and prevents
            # an injected subclass from changing multiplier semantics.
            plan = GraphTraversalPlan(
                intent=proposed.intent,
                layer_weights=proposed.layer_weights,
                reason_codes=proposed.reason_codes,
            )
        except Exception:
            return GraphTraversalPlan(reason_codes=("invalid_policy_output",)), "invalid_policy_output"
        return plan, ""

    # ── arms / helpers ────────────────────────────────────────────────────────
    def _code_arm(
        self,
        query: str,
        flt: SearchFilter,
        candidate_k: int,
        *,
        historical: Optional[bool] = None,
    ) -> dict[str, float]:
        """Bridge code-symbol matches to scoped memories with bounded work.

        The symbol graph remains optional: an unindexed repo simply contributes
        no candidates.  Query fan-out, matched symbols, graph edges, and linked
        memories are all capped so code recall cannot degrade into a repository
        scan.
        """
        if not flt.repo_id:
            return {}
        identifiers = []
        seen_identifiers = set()
        stop = {
            "about", "called", "class", "code", "does", "file", "from",
            "function", "into", "module", "that", "this", "what", "where",
            "which", "with",
        }
        for value in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", query):
            folded = value.casefold()
            if folded in stop or folded in seen_identifiers:
                continue
            seen_identifiers.add(folded)
            identifiers.append(value)
            if len(identifiers) >= 8:
                break
        if not identifiers:
            return {}

        symbols: dict[str, dict] = {}
        symbol_strength: dict[str, float] = {}
        per_term = max(2, min(12, candidate_k // max(1, len(identifiers))))
        for identifier in identifiers:
            matches = _call_temporal_store(
                self.store.search_symbols,
                flt,
                flt.repo_id,
                identifier,
                limit=per_term,
                requested_historical=historical,
            )
            for rank, symbol in enumerate(matches):
                symbol_id = symbol.get("id")
                if not symbol_id:
                    continue
                exact = identifier.casefold() in {
                    str(symbol.get("name") or "").casefold(),
                    str(symbol.get("fqname") or "").casefold(),
                }
                strength = (1.0 if exact else 0.75) / (rank + 1)
                symbols[symbol_id] = symbol
                symbol_strength[symbol_id] = max(
                    symbol_strength.get(symbol_id, 0.0), strength
                )
        if not symbols:
            return {}

        aliases: dict[str, str] = {}
        for symbol_id, symbol in symbols.items():
            for key in ("id", "name", "fqname"):
                value = str(symbol.get(key) or "")
                if value:
                    aliases[value] = symbol_id
        # Expand one stored code edge to capture callers/callees, bounded by a
        # multiple of candidate_k. Query only edges incident to matched aliases
        # before applying that cap, so later files cannot be hidden by a global prefix.
        edge_kwargs = {
            "limit": max(100, min(2000, candidate_k * 20)),
            "layers": flt.graph_layers,
        }
        # ``endpoints`` is a v2 Store optimization. Preserve compatibility with
        # external code stores that have not added the optional filter yet.
        try:
            edge_parameters = inspect.signature(self.store.list_code_edges).parameters.values()
            supports_endpoints = any(
                parameter.name == "endpoints"
                or parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in edge_parameters
            )
        except (TypeError, ValueError):
            supports_endpoints = False
        if supports_endpoints:
            edge_kwargs["endpoints"] = list(aliases)
        code_edges = _call_temporal_store(
            self.store.list_code_edges,
            flt,
            flt.repo_id,
            requested_historical=historical,
            **edge_kwargs,
        )
        related_names: dict[str, float] = {}
        for edge in code_edges:
            src, dst = str(edge.get("src") or ""), str(edge.get("dst") or "")
            if src in aliases:
                related_names[dst] = max(
                    related_names.get(dst, 0.0),
                    symbol_strength[aliases[src]] * 0.55,
                )
            if dst in aliases:
                related_names[src] = max(
                    related_names.get(src, 0.0),
                    symbol_strength[aliases[dst]] * 0.55,
                )
        if related_names:
            symbol_kwargs: dict[str, object] = {
                "limit": max(100, min(2000, candidate_k * 20)),
            }
            # Like code edges, direct symbol resolution is an optional Store
            # optimization.  When it is available, apply it before the cap so
            # a caller/callee in a later file is still eligible for recall.
            try:
                symbol_parameters = inspect.signature(self.store.list_symbols).parameters.values()
                supports_identifiers = any(
                    parameter.name == "identifiers"
                    or parameter.kind == inspect.Parameter.VAR_KEYWORD
                    for parameter in symbol_parameters
                )
            except (TypeError, ValueError):
                supports_identifiers = False
            if supports_identifiers:
                symbol_kwargs["identifiers"] = list(related_names)
            else:
                # External legacy stores cannot filter this lookup. Keep the
                # fallback bounded rather than scanning an entire repository.
                symbol_kwargs["limit"] = max(100, min(2000, candidate_k * 20))
            all_symbols = _call_temporal_store(
                self.store.list_symbols,
                flt,
                flt.repo_id,
                requested_historical=historical,
                **symbol_kwargs,
            )
            for symbol in all_symbols:
                matched_strength = max(
                    (
                        related_names.get(str(symbol.get(key) or ""), 0.0)
                        for key in ("id", "name", "fqname")
                    ),
                    default=0.0,
                )
                symbol_id = symbol.get("id")
                if matched_strength > 0.0 and symbol_id:
                    symbols[symbol_id] = symbol
                    symbol_strength[symbol_id] = max(
                        symbol_strength.get(symbol_id, 0.0), matched_strength
                    )

        selected_symbol_ids = sorted(
            symbols,
            key=lambda value: (-symbol_strength.get(value, 0.0), value),
        )[:max(10, min(100, candidate_k * 2))]
        rows_by_symbol = _call_temporal_store(
            self.store.memories_for_symbols,
            flt,
            flt.repo_id,
            selected_symbol_ids,
            limit=max(2, min(10, candidate_k)),
            requested_historical=historical,
        )
        if not isinstance(rows_by_symbol, dict):
            return {}
        out: dict[str, float] = {}
        for symbol_id in selected_symbol_ids:
            rows = rows_by_symbol.get(symbol_id, [])
            if not isinstance(rows, list):
                continue
            for rank, row in enumerate(rows):
                if not isinstance(row, dict):
                    continue
                memory_id = row.get("id")
                if not isinstance(memory_id, str) or not memory_id:
                    continue
                # Store adapters are an input boundary: malformed confidence must
                # not abort recall (nor become NaN/Infinity in ranking).
                confidence = max(0.0, min(1.0, _finite_arm_score(row.get("confidence"))))
                score = symbol_strength[symbol_id] * confidence / (rank + 1)
                out[memory_id] = max(out.get(memory_id, 0.0), score)
        return dict(
            sorted(out.items(), key=lambda item: (-item[1], item[0]))[:candidate_k]
        )

    def _graph_arm(
        self,
        query: str,
        flt: SearchFilter,
        now: float,
        *,
        candidate_k: int = 50,
        traversal_plan: Optional[GraphTraversalPlan] = None,
        prompt_only: bool = False,
        seed_fallback: bool = False,
    ) -> dict[str, float]:
        if flt.graph_layers is not None and not flt.graph_layers:
            return {}
        if self.graph_mode == "1hop":
            return self._graph_arm_1hop(
                query, flt, now, candidate_k=candidate_k, prompt_only=prompt_only,
                seed_fallback=seed_fallback,
            )
        return self._graph_arm_ppr(
            query,
            flt,
            now,
            candidate_k=candidate_k,
            traversal_plan=traversal_plan,
            prompt_only=prompt_only,
            seed_fallback=seed_fallback,
        )

    def _prompt_eligible_memory_ids(
        self, memory_ids: set[str], flt: Optional[SearchFilter] = None,
    ) -> set[str]:
        """Return prompt-safe memory nodes visible to the active read filter.

        Edge provenance is untrusted input.  Its support ids must obey the same
        hierarchy and bi-temporal visibility rules as ordinary recall, otherwise a
        foreign or expired support can authorize an otherwise in-scope edge.
        """
        if not memory_ids:
            return set()
        records = self.store.get_memories(sorted(memory_ids))
        return {
            memory_id
            for memory_id, record in records.items()
            if (flt is None or memory_matches_filter(record, flt))
            and prompt_eligible(record.provenance, record.metadata)
        }

    @staticmethod
    def _edge_source_memory_ids(edge) -> set[str]:
        provenance = edge.provenance if isinstance(edge.provenance, dict) else {}
        values = [provenance.get("memory_id")]
        many = provenance.get("memory_ids")
        if isinstance(many, (list, tuple, set)):
            values.extend(many)
        return {str(value) for value in values if value}

    def _prompt_eligible_edges(
        self, edges: list, flt: Optional[SearchFilter] = None,
    ) -> list:
        """Keep trusted direct edges and memory-supported prompt-eligible edges."""
        source_ids = (
            set().union(*(self._edge_source_memory_ids(edge) for edge in edges))
            if edges else set()
        )
        eligible_ids = self._prompt_eligible_memory_ids(source_ids, flt)
        return [
            edge for edge in edges
            if edge_provenance_prompt_eligible(edge.provenance)
            and (
                not (sources := self._edge_source_memory_ids(edge))
                or sources <= eligible_ids
            )
        ]

    def _query_entity_seeds(self, query: str, flt: SearchFilter) -> list[str]:
        """Return scoped entity ids whose names occur in ``query``.

        Shared seeding step for both graph arms (PPR and 1-hop): the bounded
        scoped entity map from :meth:`_seed_entity_map`, filtered to the entities
        whose folded name is a substring of the folded query and whose word-boundary
        pattern matches the raw query.
        """
        entity_map = self._seed_entity_map(query, flt)
        patterns = {
            eid: (name.casefold(), _entity_pattern(name))
            for eid, name in entity_map.items()
            if name
        }
        query_folded = query.casefold()
        return [
            eid
            for eid, (needle, pattern) in patterns.items()
            if needle in query_folded and pattern.search(query)
        ]

    def _graph_seed_fallback(
        self, query: str, flt: SearchFilter, *, m: int = 8, prompt_only: bool = False,
    ) -> list[str]:
        """Lexical top-m entity projection for queries with no name seed.

        When :meth:`_query_entity_seeds` finds no entity name in ``query`` (a
        paraphrase, a description without proper nouns), the graph arms would
        otherwise return nothing. This fallback takes the top-m lexical hits
        for the query and projects them onto their linked entities, giving PPR
        and 1-hop a scoped, bounded seed set. Both the lexical lookup and the
        entity projection honor the caller's filter, so scoping is preserved.
        """
        try:
            hits = self.store.fts_search(query, max(1, int(m)), filter=flt)
        except Exception:
            return []
        memory_ids = sorted({
            str(mid) for mid, _score in hits
            if isinstance(mid, str) and mid
        })
        if not memory_ids:
            return []
        # The seeds must stay query-directed: an entity linked to a lexical hit
        # but whose name shares no significant token with the query describes a
        # *different* topic (whole-doc corpora share common words like
        # "service" or "deploy"), and seeding it would inject cross-topic graph
        # walks that displace on-topic ranks 2..k. Require the entity name to
        # overlap the query's significant tokens; aliases resolve through the
        # same canonical groups as direct seeding.
        entity_rows = self.store.list_entities(flt, limit=max(1, int(m) * 16))
        names = {node.id: node.name for node in entity_rows}
        # Mention gate: the entity's folded name must occur in the content of a
        # memory this query's own lexical arm retrieved. That memory is the
        # topical bridge; entities linked to other topics only through generic
        # words ("service", "deploy") never enter the seed set.
        hit_records = self.store.get_memories(memory_ids)
        mention_memory_ids: dict[str, int] = {}
        def _normalize(text: str) -> str:
            return re.sub(r"[\s_\-+/]+", " ", str(text or "").casefold()).strip()

        for entity_id, name in names.items():
            needle = _normalize(name)
            if len(needle) < 3:
                continue
            for memory_id in memory_ids:
                record = hit_records.get(memory_id)
                if record is None:
                    continue
                haystack = _normalize(
                    f"{record.title or ''}\n{record.content or ''}"
                )
                if needle in haystack:
                    mention_memory_ids[entity_id] = (
                        mention_memory_ids.get(entity_id, 0) + 1
                    )
                    break
        rows = self.store.list_memory_entities(
            flt, memory_ids=memory_ids,
            limit=max(1, len(memory_ids) * 4), prompt_only=prompt_only,
        )
        linked: dict[str, int] = {}
        for row in rows:
            if not isinstance(row, dict) or not row.get("entity_id"):
                continue
            entity_id = str(row["entity_id"])
            linked[entity_id] = linked.get(entity_id, 0) + 1
        # Seeds = mentioned by lexical evidence AND linked to it, ranked by
        # (mention support, link support, id) for determinism.
        seeds = [
            entity_id
            for entity_id in mention_memory_ids
            if entity_id in linked
        ]
        return sorted(
            seeds,
            key=lambda entity_id: (
                -mention_memory_ids[entity_id], -linked[entity_id], entity_id,
            ),
        )[:max(1, int(m))]

    def _graph_arm_ppr(
        self,
        query: str,
        flt: SearchFilter,
        now: float,
        *,
        candidate_k: int = 50,
        traversal_plan: Optional[GraphTraversalPlan] = None,
        prompt_only: bool = False,
        seed_fallback: bool = False,
    ) -> dict[str, float]:
        """Personalized PageRank arm: build the scoped
        entity/memory graph — entity↔entity edges (bi-temporal), memory↔entity
        mentions, memory↔memory links — seed at the query's entities, and rank
        memories by walk probability. Multi-hop associations surface without
        expanding an explicit hop count; entity nodes are prefixed so names can
        never collide with memory ids."""
        seeds = self._query_entity_seeds(query, flt)
        if not seeds and seed_fallback:
            seeds = self._graph_seed_fallback(query, flt, prompt_only=prompt_only)
        if not seeds:
            return {}

        if not isinstance(traversal_plan, GraphTraversalPlan):
            traversal_plan, _ = self._plan_graph_traversal(query, flt)
        ent = "ent::{}".format
        adj: dict[str, list[tuple[str, float]]] = {}

        def connect(a: str, b: str, w: object, layer: GraphLayer) -> None:
            weight = _positive_graph_weight(w)
            if weight is None:
                return
            weighted = _positive_graph_weight(
                weight * traversal_plan.multiplier(layer)
            )
            if weighted is None:
                return
            adj.setdefault(a, []).append((b, weighted))
            adj.setdefault(b, []).append((a, weighted))

        # Build a bounded edge set outward from the query entities.  A global
        # ULID-ordered cap would let old unrelated edges crowd out a new relation
        # required by this query before PPR sees it.
        edge_cap = 4000
        edges_by_id = {}
        frontier = set(seeds)
        expanded: set[str] = set()
        while frontier and len(edges_by_id) < edge_cap:
            batch = sorted(frontier - expanded)[:400]
            if not batch:
                break
            frontier.difference_update(batch)
            expanded.update(batch)
            next_frontier: set[str] = set()
            edges = self.store.neighbors(
                batch, at=now, layers=flt.graph_layers, flt=flt,
                limit=edge_cap - len(edges_by_id), prompt_only=prompt_only,
            )
            if prompt_only:
                edges = self._prompt_eligible_edges(edges, flt)
            for edge in edges:
                if _positive_graph_weight(edge.weight) is None:
                    continue
                if edge.id in edges_by_id:
                    continue
                edges_by_id[edge.id] = edge
                next_frontier.update((edge.src, edge.dst))
                if len(edges_by_id) >= edge_cap:
                    break
            frontier.update(next_frontier - expanded)
        for e in edges_by_id.values():
            connect(
                ent(e.src),
                ent(e.dst),
                e.weight,
                e.layer or GraphLayer.SEMANTIC,
            )

        # Query only the entity frontier before applying the incidence cap. A
        # global confidence/ID prefix can otherwise omit a memory attached to a
        # seeded or reached entity in a large scope.
        incidence_entity_ids = sorted({
            *seeds,
            *(endpoint for edge in edges_by_id.values() for endpoint in (edge.src, edge.dst)),
        })
        incidence = self.store.list_memory_entities(
            flt, entity_ids=incidence_entity_ids, limit=12_000, prompt_only=prompt_only,
        )
        incidence = [
            row for row in incidence
            if _positive_graph_weight(row.get("confidence")) is not None
        ]
        # Links are graph evidence in their own right. Restricting their endpoints
        # to incidence rows silently drops a linked memory which has no entity
        # mention, even when its peer is reachable from a seeded entity. Use the
        # same bounded, scoped, bi-temporally visible memory universe as the other
        # retrieval arms so PPR can traverse that edge without widening scope. Keep
        # the incidence frontier as well when independent caps choose a different
        # subset of the scoped memory universe.
        incidence_memory_ids = {
            str(row.get("memory_id") or "")
            for row in incidence if row.get("memory_id")
        }
        if not incidence_memory_ids:
            return {}
        frontier_links = self.store.links_touching(
            sorted(incidence_memory_ids),
            layers=flt.graph_layers,
            flt=flt,
            limit=20_000,
            prompt_only=prompt_only,
        )
        # Expand from the entity-incidence frontier before adding the bounded newest
        # memory window. An older unmentioned endpoint can then participate in PPR
        # through its visible link instead of being silently dropped by that window.
        memory_ids = incidence_memory_ids | {
            endpoint
            for link in frontier_links
            for endpoint in (link["a"], link["b"])
        } | set(self.store.list_memory_ids(
            # Retain the established window: the incidence frontier expands
            # only one memory-link hop, so a smaller window drops older
            # multi-hop evidence before PageRank can consider it.
            flt, limit=12_000, prompt_only=prompt_only,
        ))
        if prompt_only:
            memory_ids = self._prompt_eligible_memory_ids(memory_ids, flt)
            incidence = [
                row for row in incidence
                if str(row.get("memory_id") or "") in memory_ids
            ]
            frontier_links = [
                link for link in frontier_links
                if link["a"] in memory_ids and link["b"] in memory_ids
            ]
        memory_ids = sorted(memory_ids)
        incidence_strength: dict[tuple[str, str], float] = {}
        for row in incidence:
            memory_id = str(row.get("memory_id") or "")
            entity_id = str(row.get("entity_id") or "")
            confidence = _positive_graph_weight(row.get("confidence"))
            if memory_id and entity_id and confidence is not None:
                key = (memory_id, entity_id)
                incidence_strength[key] = max(
                    incidence_strength.get(key, 0.0),
                    confidence,
                )
        for (memory_id, entity_id), confidence in incidence_strength.items():
            # Incidence is a structural memory↔entity bridge, not an inferred
            # entity relation.  Preferencing a causal/temporal relation must not
            # downweight the only path that reaches its supporting memory.
            adj.setdefault(memory_id, []).append((ent(entity_id), confidence))
            adj.setdefault(ent(entity_id), []).append((memory_id, confidence))
        for link in self.store.links_among(
            memory_ids,
            layers=flt.graph_layers,
            flt=flt,
            limit=20_000,
        ):
            connect(
                link["a"],
                link["b"],
                1.0,
                GraphLayer(str(link.get("layer") or GraphLayer.SEMANTIC.value)),
            )

        ranked = personalized_pagerank(adj, [ent(eid) for eid in seeds])
        memory_scores = [
            (nid, score) for nid, score in ranked.items()
            if not nid.startswith("ent::") and score > 0.0
        ]
        memory_scores.sort(key=lambda item: (-item[1], item[0]))
        return dict(memory_scores[:max(0, int(candidate_k))])

    def _graph_arm_1hop(
        self,
        query: str,
        flt: SearchFilter,
        now: float,
        *,
        candidate_k: int = 50,
        prompt_only: bool = False,
        seed_fallback: bool = False,
    ) -> dict[str, float]:
        seed_ids = self._query_entity_seeds(query, flt)
        if not seed_ids and seed_fallback:
            seed_ids = self._graph_seed_fallback(query, flt, prompt_only=prompt_only)
        if not seed_ids:
            return {}
        related_ids = set(seed_ids)
        edges = self.store.neighbors(
            seed_ids, at=now, layers=flt.graph_layers, flt=flt, prompt_only=prompt_only,
        )
        if prompt_only:
            edges = self._prompt_eligible_edges(edges, flt)
        for edge in edges:
            if _positive_graph_weight(edge.weight) is not None:
                related_ids.add(edge.src)
                related_ids.add(edge.dst)
        rows = self.store.list_memory_entities(
            flt, entity_ids=sorted(related_ids), limit=12_000, prompt_only=prompt_only,
        )
        eligible_ids = (
            self._prompt_eligible_memory_ids({
                str(row.get("memory_id") or "")
                for row in rows if row.get("memory_id")
            }, flt)
            if prompt_only else None
        )
        out: dict[str, float] = {}
        if rows:
            for row in rows:
                memory_id = str(row.get("memory_id") or "")
                confidence = _positive_graph_weight(row.get("confidence"))
                if (
                    memory_id
                    and confidence is not None
                    and (eligible_ids is None or memory_id in eligible_ids)
                ):
                    out[memory_id] = out.get(memory_id, 0.0) + confidence
            return dict(sorted(
                out.items(), key=lambda item: (-item[1], item[0])
            )[:max(0, int(candidate_k))])

        return dict(sorted(
            out.items(), key=lambda item: (-item[1], item[0])
        )[:max(0, int(candidate_k))])

    def _seed_entity_map(
        self, query: str, flt: SearchFilter, *, limit: int = 2048,
    ) -> dict[str, str]:
        """Return a bounded, scoped set of entity names that may occur in ``query``.

        Direct name matches come first. When they are thin, a second pass resolves the
        query against canonical entity names so an alias member ("Open AI") seeds the
        whole canonical group whose representative ("OpenAI") appears in the query —
        the graph arm otherwise returns nothing on paraphrases.
        """
        query_folded = str(query or "").casefold()
        significant_terms = tokenize(query) - {
            "what", "which", "who", "where", "when", "why", "how",
        }
        raw_terms = {
            term.casefold() for term in re.findall(r"[\w@#.+-]+", query)
            if len(term) >= 2
        }
        terms = sorted(
            (
                term for term in raw_terms
                if term in significant_terms
                or any(not character.isalnum() for character in term)
            ),
            key=lambda term: (-len(term), term),
        )[:16]
        if not terms:
            return {}
        sql = "SELECT DISTINCT id, name FROM entities"
        clauses, params = [], []
        if flt.workspace_id:
            # Ancestor widening applies to workspace_id exactly as to repo_id below:
            # entities recorded without a workspace (user-scope/global) are visible to a
            # contextual read, matching SearchFilter.include_ancestors's contract.
            if flt.include_ancestors:
                clauses.append("(workspace_id=? OR workspace_id IS NULL)")
            else:
                clauses.append("workspace_id=?")
            params.append(flt.workspace_id)
        if flt.repo_id:
            if flt.include_ancestors:
                clauses.append("(repo_id=? OR repo_id IS NULL)")
            else:
                clauses.append("repo_id=?")
            params.append(flt.repo_id)
        clauses.append(
            "(" + " OR ".join("instr(lower(name), ?) > 0" for _ in terms) + ")"
        )
        params.extend(terms)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += (
            " ORDER BY CASE WHEN instr(?, lower(name)) > 0 THEN 0 ELSE 1 END, "
            "length(name) DESC, id LIMIT ?"
        )
        params.extend((query_folded, max(0, int(limit))))
        seeds = {}
        for row in self.store.conn.execute(sql, params).fetchall():
            name = str(row["name"] or "")
            if name and name.casefold() in query_folded and _entity_pattern(name).search(query):
                seeds[row["id"]] = name
        if seeds:
            # Expand to the full canonical group: when a query matches one member of a
            # canonical alias group, every member is a valid seed (the graph arm should
            # not depend on which spelling the query happened to use). The expansion
            # must stay inside the caller's scope — an unscoped JOIN here would let a
            # scoped recall pull another workspace's members of the same canonical
            # group into the seeds. Use the same include_ancestors semantics as the
            # initial seed query and the canonical fallback below.
            group_clauses = []
            if flt.workspace_id:
                if flt.include_ancestors:
                    group_clauses.append("(e.workspace_id=? OR e.workspace_id IS NULL)")
                else:
                    group_clauses.append("e.workspace_id=?")
                params_group = [flt.workspace_id]
            else:
                params_group = []
            if flt.repo_id:
                if flt.include_ancestors:
                    group_clauses.append("(e.repo_id=? OR e.repo_id IS NULL)")
                else:
                    group_clauses.append("e.repo_id=?")
                params_group.append(flt.repo_id)
            seed_ids = list(seeds)
            marks = ",".join("?" for _ in seed_ids)
            expanded = self.store.conn.execute(
                "SELECT e.id, e.name FROM entities e WHERE e.canonical_id IN ("
                "SELECT COALESCE(NULLIF(e2.canonical_id, ''), e2.id) FROM entities e2 "
                f"WHERE e2.id IN ({marks})"
                + ((" AND " + " AND ".join(group_clauses)) if group_clauses else "")
                + ") AND "
                + (" AND ".join(group_clauses) if group_clauses else "1=1")
                + f" ORDER BY CASE WHEN e.id IN ({marks}) THEN 0 ELSE 1 END, e.id "
                + "LIMIT ?",
                seed_ids + params_group + params_group + seed_ids
                + [max(0, int(limit))],
            ).fetchall()
            return {r["id"]: r["name"] for r in expanded} or seeds
        # Canonical fallback: an entity whose representative name appears in the query
        # (even when the stored member spelling differs) seeds the whole group. The
        # JOIN introduces a second `entities` alias, so every scope clause must be
        # qualified with `e.` to avoid an ambiguous-column error.
        canonical_clauses = []
        if flt.workspace_id:
            if flt.include_ancestors:
                canonical_clauses.append("(e.workspace_id=? OR e.workspace_id IS NULL)")
            else:
                canonical_clauses.append("e.workspace_id=?")
        if flt.repo_id:
            if flt.include_ancestors:
                canonical_clauses.append("(e.repo_id=? OR e.repo_id IS NULL)")
            else:
                canonical_clauses.append("e.repo_id=?")
        canonical_clauses.append(
            "(" + " OR ".join("instr(lower(c.name), ?) > 0" for _ in terms) + ")"
        )
        sql2 = (
            "SELECT DISTINCT e.id, e.name, c.name AS canonical_name FROM entities e "
            "JOIN entities c ON c.id = COALESCE(NULLIF(e.canonical_id, ''), e.id) "
            "WHERE " + " AND ".join(canonical_clauses)
            + " ORDER BY CASE WHEN instr(?, lower(e.name)) > 0 THEN 0 ELSE 1 END, "
            "length(e.name) DESC, e.id LIMIT ?"
        )
        # Scope params (workspace_id/repo_id) come first, then the name terms.
        scope_params = []
        if flt.workspace_id:
            scope_params.append(flt.workspace_id)
        if flt.repo_id:
            scope_params.append(flt.repo_id)
        canonical_params = (
            scope_params + terms + [query_folded, max(0, int(limit))]
        )
        canonical_rows = self.store.conn.execute(sql2, canonical_params).fetchall()
        return {
            row["id"]: row["name"]
            for row in canonical_rows
            if (
                str(row["canonical_name"] or "").casefold() in query_folded
                and _entity_pattern(str(row["canonical_name"] or "")).search(query)
            )
        }

    def _entity_map(self, flt: SearchFilter, *, limit: int = 2048) -> dict[str, str]:
        """Compatibility view of scoped entities without restoring unbounded recall scans.

        The retrieval pipeline uses :meth:`_seed_entity_map` so graph seeding remains
        query-directed. Older integrations and scope-invariant tests exercised this private
        helper directly, so retain its original semantics behind an explicit safety bound.
        """
        sql = "SELECT DISTINCT id, name FROM entities"
        clauses, params = [], []
        if flt.workspace_id:
            if flt.include_ancestors:
                clauses.append("(workspace_id=? OR workspace_id IS NULL)")
            else:
                clauses.append("workspace_id=?")
            params.append(flt.workspace_id)
        if flt.repo_id:
            if flt.include_ancestors:
                clauses.append("(repo_id=? OR repo_id IS NULL)")
            else:
                clauses.append("repo_id=?")
            params.append(flt.repo_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id LIMIT ?"
        params.append(max(0, int(limit)))
        return {
            row["id"]: row["name"]
            for row in self.store.conn.execute(sql, params).fetchall()
        }


def _sanitize_plan(
    proposed: RetrievalPlan,
    original_query: str,
    selected_profile: str,
) -> RetrievalPlan:
    """Validate one bounded planner prefix and restore the mandatory identity route."""
    if not isinstance(proposed, RetrievalPlan):
        raise ValueError("planner must return RetrievalPlan")
    # The mandatory route must be the caller's exact query, matching planning-off
    # behavior. Use a whitespace-normalized key only for duplicate detection.
    original = str(original_query or "")
    queries = [PlannedQuery(original, 1, selected_profile)]
    seen = {" ".join(original.split()).casefold()}
    candidates = []
    for position, item in enumerate(
        islice(proposed.queries, MAX_PLANNED_QUERIES)
    ):
        if not isinstance(item, PlannedQuery):
            raise ValueError("planner queries must be PlannedQuery values")
        if not isinstance(item.text, str) or len(item.text) > 2048:
            raise ValueError("planned query text must be a bounded string")
        text = " ".join(item.text.split())
        if not text or text.casefold() in seen:
            continue
        if (
            isinstance(item.priority, bool)
            or not isinstance(item.priority, int)
            or not 1 <= item.priority <= MAX_PLANNED_PRIORITY
        ):
            raise ValueError("planned query priority must be a bounded positive integer")
        priority = max(2, item.priority)
        profile = str(item.profile or "balanced").strip().casefold()
        if profile not in {"balanced", "fast", "lexical", "graph", "code"}:
            raise ValueError("planned query profile is invalid")
        selected_mtypes = {
            MemoryType(value)
            for value in islice(item.mtypes, len(MemoryType))
        }
        mtypes = tuple(value for value in MemoryType if value in selected_mtypes)
        candidates.append((priority, position, PlannedQuery(text, priority, profile, mtypes)))
        seen.add(text.casefold())
    candidates.sort(key=lambda value: (value[0], value[1], value[2].text.casefold()))
    for _, _, item in candidates[: MAX_PLANNED_QUERIES - 1]:
        queries.append(item)
    reasons = []
    if isinstance(proposed.reason_codes, (str, bytes)):
        raise ValueError("planner reason codes must be a bounded collection")
    for reason in islice(proposed.reason_codes, 8):
        if not isinstance(reason, str):
            raise ValueError("planner reason codes must be strings")
        normalized_reason = reason.strip()[:80]
        if normalized_reason:
            reasons.append(normalized_reason)
    return RetrievalPlan(
        tuple(queries),
        _normalize_mtype_limits(proposed.mtype_limits),
        tuple(reasons),
    )


def _planner_diagnostic_identity(
    planner: QueryPlanner, *, jev_assisted: bool,
) -> str:
    """Report the implementation that handled this mode of planning."""
    if isinstance(planner, AdvisoryQueryPlanner):
        identity = planner.advisory_identity if jev_assisted else planner.local_identity
    else:
        identity = getattr(planner, "identity", type(planner).__name__)
    return str(identity)


def _planner_fallback_reason(exc: Exception) -> str:
    """Map planner failures to stable diagnostics without reflecting provider data."""
    if isinstance(exc, TimeoutError):
        return "planner_timeout"
    if isinstance(exc, (TypeError, ValueError)):
        return "invalid_planner_output"
    return "planner_unavailable"


def _planning_advisory(
    plan: RetrievalPlan, fallback: str, *, jev_assisted: bool,
) -> Optional[dict[str, Any]]:
    """Expose only fixed Jev status labels, never provider text or query content."""
    if not jev_assisted:
        return None
    fixed_reasons = {
        "jev_planning_disabled": "planning_disabled",
        "jev_advisory_unavailable": "advisory_unavailable",
        "jev_no_alternatives": "no_alternate_routes",
        "jev_no_route_choice": "no_route_choice",
        "jev_remote_consent_required": "remote_consent_required",
        "jev_invalid_classification": "invalid_data_classification",
        "jev_invalid_input": "invalid_input",
        "jev_input_too_large": "input_too_large",
        "jev_deadline_exhausted": "deadline_exhausted",
        "jev_client_deadline_unsupported": "client_deadline_unsupported",
        "jev_sensitive_content": "sensitive_content",
        "jev_backend_unavailable": "backend_unavailable",
        "jev_client_contract_invalid": "client_contract_invalid",
        "jev_provider_fallback": "provider_fallback",
        "jev_remote_unavailable": "remote_unavailable",
        "jev_allowance_exhausted": "allowance_exhausted",
        "jev_provider_protection_limit": "provider_protection_limit",
        "jev_remote_timeout": "remote_timeout",
        "jev_session_changed": "session_changed",
        "jev_managed_operation_unsupported": "managed_operation_unsupported",
        "jev_malformed_response": "malformed_response",
        "jev_fallback": "unavailable_or_uncertain",
    }
    if fallback:
        return {"status": "fallback", "reason": fixed_reasons.get(fallback, fallback)}
    codes = set(plan.reason_codes)
    if "jev_route_selected" in codes:
        return {"status": "decision", "reason": "route_selected"}
    if "jev_uncertain" in codes:
        return {"status": "uncertain", "reason": "jev_uncertain"}
    for code in plan.reason_codes:
        if code in fixed_reasons:
            return {"status": "fallback", "reason": fixed_reasons[code]}
    return {"status": "fallback", "reason": "advisory_status_unavailable"}


def _normalize_mtype_limits(values: Optional[dict]) -> dict[MemoryType, int]:
    if values is None:
        return {}
    if not isinstance(values, dict):
        raise ValueError("mtype_limits must be an object of memory type to maximum count")
    normalized = {}
    for raw_key, raw_limit in islice(values.items(), len(MemoryType)):
        try:
            key = MemoryType(raw_key)
        except (TypeError, ValueError) as exc:
            choices = ", ".join(item.value for item in MemoryType)
            raise ValueError(f"mtype_limits keys must be one of: {choices}") from exc
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            raise ValueError("mtype_limits values must be non-negative integers")
        limit = raw_limit
        if limit < 0:
            raise ValueError("mtype_limits values must be non-negative integers")
        normalized[key] = limit
    return normalized


def _planned_filter(
    flt: SearchFilter,
    mtypes: tuple[MemoryType, ...],
) -> Optional[SearchFilter]:
    if not mtypes:
        return flt
    allowed = set(mtypes)
    if flt.mtypes is not None:
        allowed &= {MemoryType(value) for value in flt.mtypes}
    if not allowed:
        return None
    ordered = [item for item in MemoryType if item in allowed]
    return replace(flt, mtypes=ordered)


def _finite_arm_value(value: object) -> Optional[float]:
    # Retrieval adapters are injected, so accept every built-in conversion input
    # while declining arbitrary objects before asking float() to coerce them.
    if not isinstance(value, (str, bytes, bytearray, SupportsFloat, SupportsIndex)):
        return None
    try:
        coercible_value: Any = value
        score = float(coercible_value)
    except (TypeError, ValueError, OverflowError):
        return None
    return score if math.isfinite(score) else None


def _positive_graph_weight(value: object) -> Optional[float]:
    """Return bounded positive graph evidence; zero/invalid values are absent."""
    score = _finite_arm_value(value)
    if score is None or score <= 0.0:
        return None
    return min(max(score, 1e-6), 1e6)


def _finite_arm_score(value: object) -> float:
    score = _finite_arm_value(value)
    return score if score is not None else 0.0


def _fuse_query_runs(
    query_runs: list[dict[str, Any]],
    recs: dict[str, MemoryRecord],
) -> tuple[dict[str, dict[str, dict[str, float]]], dict[str, float]]:
    """Fuse query/arm rankings with priority-weighted RRF.

    Each arm is normalized within its own planned query before profile scaling.
    The best contribution per arm feeds the established six-term scorer; agreement
    across queries and arms is represented separately by weighted RRF.
    """
    names = {
        "vector": "semantic",
        "lexical": "lexical",
        "graph": "graph",
        "code": "code",
    }
    state = {
        category: {name: {} for name in names.values()}
        for category in ("raw", "normalized", "adjusted")
    }
    rrf: dict[str, float] = {}
    for run in query_runs or []:
        item = run["query"]
        config = run["config"]
        priority_weight = 1.0 / max(1, int(item.priority))
        for source_name, output_name in names.items():
            raw = {}
            for mid, number in _finite_arm_items(run.get(source_name)):
                if mid not in recs:
                    continue
                raw[mid] = number
            normalized = scoring.normalize(raw)
            scale = max(
                0.0,
                _finite_arm_score(getattr(config, f"{output_name}_scale", 0.0)),
            )
            bonus = max(
                0.0,
                _finite_arm_score(
                    getattr(config, f"{output_name}_presence_bonus", 0.0)
                ),
            )
            for mid, value in raw.items():
                state["raw"][output_name][mid] = max(
                    state["raw"][output_name].get(mid, float("-inf")),
                    value,
                )
                state["normalized"][output_name][mid] = max(
                    state["normalized"][output_name].get(mid, 0.0),
                    normalized.get(mid, 0.0),
                )
                adjusted = normalized.get(mid, 0.0) * scale
                # VectorIndex returns cosine similarity, unlike the opaque score
                # scales used by lexical, graph, and code adapters. A singleton
                # vector result min-max normalizes to 1.0 even when its raw cosine
                # is near zero. Calibration multiplies rank evidence by the
                # clamped raw cosine (floored at SEMANTIC_CONFIDENCE_FLOOR), so the
                # singleton keeps its measured support instead of a false 1.0; an
                # optional presence bonus remains a separate explicit signal.
                if (
                    output_name == "semantic"
                    and bool(getattr(config, "semantic_confidence_calibration", False))
                ):
                    adjusted *= max(SEMANTIC_CONFIDENCE_FLOOR, min(1.0, value))
                adjusted += bonus
                adjusted *= priority_weight
                state["adjusted"][output_name][mid] = max(
                    state["adjusted"][output_name].get(mid, 0.0),
                    adjusted,
                )
            for rank, mid in enumerate(_ranked(raw, recs)):
                rrf[mid] = rrf.get(mid, 0.0) + priority_weight / (60 + rank + 1)
    return state, rrf


def _apply_mtype_limits(
    candidates: list[Candidate],
    limits: dict[MemoryType, int],
    *,
    k: int,
) -> tuple[list[Candidate], list[dict[str, Any]]]:
    selected = []
    counts: dict[MemoryType, int] = {}
    drops = []
    for candidate in candidates:
        if len(selected) >= k:
            break
        if candidate.record is None:
            continue
        mtype = candidate.record.mtype
        limit = limits.get(mtype)
        if limit is not None and counts.get(mtype, 0) >= limit:
            drops.append({"id": candidate.id, "mtype": mtype.value, "limit": limit})
            continue
        selected.append(candidate)
        counts[mtype] = counts.get(mtype, 0) + 1
    return selected, drops


def _mtype_limits_can_fill(
    records: dict[str, MemoryRecord], limits: dict[MemoryType, int], target: int,
) -> bool:
    """Whether the fetched prompt-safe records can fill ``target`` after type caps."""
    if not limits:
        return True
    selected = 0
    counts: dict[MemoryType, int] = {}
    for record in records.values():
        limit = limits.get(record.mtype)
        if limit is not None and counts.get(record.mtype, 0) >= limit:
            continue
        selected += 1
        counts[record.mtype] = counts.get(record.mtype, 0) + 1
        if selected >= target:
            return True
    return False


def _type_aware_rerank_pool(
    candidates: list[Candidate],
    limits: dict[MemoryType, int],
    *,
    k: int,
) -> list[Candidate]:
    """Return a bounded pool that can still fill every eligible memory-type slot."""
    if k <= 0:
        return []
    ordinary = list(candidates[: max(k * 4, k)])
    if not limits:
        return ordinary
    selected_ids = {candidate.id for candidate in ordinary}
    per_type: dict[MemoryType, int] = {}
    needed = {
        mtype: min(k, limits.get(mtype, k))
        for mtype in MemoryType
    }
    for candidate in ordinary:
        if candidate.record is not None:
            mtype = candidate.record.mtype
            per_type[mtype] = per_type.get(mtype, 0) + 1
    for candidate in candidates[len(ordinary):]:
        if candidate.record is None or candidate.id in selected_ids:
            continue
        mtype = candidate.record.mtype
        if per_type.get(mtype, 0) >= needed[mtype]:
            continue
        ordinary.append(candidate)
        selected_ids.add(candidate.id)
        per_type[mtype] = per_type.get(mtype, 0) + 1
        if all(per_type.get(value, 0) >= count for value, count in needed.items()):
            break
    return ordinary


def _context_revision(
    usage: ContextUsage,
    packed: list[PackedChunk],
    context: str,
) -> str:
    payload = {
        "token_counter": usage.token_counter,
        "packed": [[chunk.id, chunk.excerpt] for chunk in packed],
        # Headers (including titles) are part of the emitted prompt but not part
        # of PackedChunk.excerpt. Hash the exact prompt text as well so any host-
        # visible change necessarily produces a new revision.
        "context": context,
    }
    canonical = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _pack_context(
    packer: ContextPacker,
    query: str,
    candidates: list[Candidate],
    budget: int,
    packing_mode: str,
) -> tuple[str, list[PackedChunk], ContextUsage]:
    """Dispatch the opt-in packer without changing the ContextPacker protocol."""
    if packing_mode == "coverage":
        coverage = cast(
            Optional[Callable[[str, list[Candidate], int], tuple[
                str, list[PackedChunk], ContextUsage,
            ]]],
            getattr(packer, "pack_coverage", None),
        )
        if coverage is None:
            raise ValueError(
                "packing_mode=coverage requires a ContextPacker with pack_coverage"
            )
        return coverage(query, candidates, budget)
    return packer.pack(query, candidates, budget)


def _arm_counts(query_runs: list[dict[str, Any]]) -> dict[str, int]:
    """Count unique finite candidate ids per retrieval arm across planned queries.

    Diagnostic telemetry for capacity planning: how much of the fused candidate
    universe each arm contributed. Counts raw arm output before filtering, so an
    arm that fires but contributes no surviving evidence is still visible.
    """
    counts: dict[str, int] = {}
    for source in ("vector", "lexical", "graph", "code"):
        seen: set[str] = set()
        for run in query_runs or []:
            for mid, _score in _finite_arm_items(run.get(source)):
                if isinstance(mid, str) and mid:
                    seen.add(mid)
        counts[source] = len(seen)
    return counts


def _scoring_summary(config: Any) -> dict[str, Any]:
    """Inspectable view of the profile-driven scoring knobs for diagnostics."""
    bonus = getattr(config, "consolidation_bonus", CONSOLIDATION_BONUS)
    try:
        bonus = float(bonus)
    except (TypeError, ValueError, OverflowError):
        bonus = CONSOLIDATION_BONUS
    if not math.isfinite(bonus) or bonus < 0.0:
        bonus = CONSOLIDATION_BONUS
    blend = getattr(config, "rerank_blend", (0.7, 0.3))
    try:
        fusion_weight, rerank_weight = float(blend[0]), float(blend[1])
    except (TypeError, ValueError, IndexError, OverflowError):
        fusion_weight, rerank_weight = 0.7, 0.3
    if not math.isfinite(fusion_weight) or not math.isfinite(rerank_weight):
        fusion_weight, rerank_weight = 0.7, 0.3
    return {
        "rerank_blend": [fusion_weight, rerank_weight],
        "consolidation_bonus": bonus,
    }


def _planning_details(
    plan: RetrievalPlan,
    query_runs: list[dict[str, Any]],
    recs: dict[str, MemoryRecord],
    limits: dict[MemoryType, int],
    drops: list[dict[str, Any]],
    fallback: str,
    planner_identity: str,
    *,
    rerank_pool_size: int,
    available_candidates: int,
    candidate_k_used: int = 0,
    arm_counts: Optional[dict[str, int]] = None,
    rerank_changed: bool = False,
    scoring: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    rankings = []
    for run in query_runs:
        item = run["query"]
        rankings.append({
            "text": item.text,
            "priority": item.priority,
            "profile": item.profile,
            "mtypes": [value.value for value in item.mtypes],
            "rankings": {
                name: _ranked(run[source], recs)
                for source, name in (
                    ("vector", "semantic"),
                    ("lexical", "lexical"),
                    ("graph", "graph"),
                    ("code", "code"),
                )
            },
        })
    return {
        "planner": str(planner_identity),
        "reason_codes": list(plan.reason_codes),
        "queries": rankings,
        "mtype_limits": {key.value: value for key, value in limits.items()},
        "type_limit_drops": drops,
        "fallback_reason": fallback or None,
        "candidate_k_used": candidate_k_used,
        "arm_counts": dict(arm_counts or {}),
        "rerank_changed": bool(rerank_changed),
        "scoring": dict(scoring or {}),
        "rerank_pool": {
            "strategy": "type_aware_bounded" if limits else "top_4k",
            "size": rerank_pool_size,
            "available_candidates": available_candidates,
        },
    }


def _graph_traversal_details(query_runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Expose bounded graph-policy decisions only in diagnostic recall results."""
    details = []
    for run in query_runs:
        plan = run.get("graph_traversal_plan")
        if not isinstance(plan, GraphTraversalPlan):
            continue
        candidates = sorted(
            _finite_arm_items(run.get("graph")),
            key=lambda item: (-item[1], str(item[0])),
        )[:50]
        details.append({
            "query": run["query"].text,
            "policy": str(run.get("graph_traversal_policy") or "unknown"),
            "plan": plan.as_dict(),
            "fallback_reason": run.get("graph_traversal_fallback") or None,
            "candidate_scores": [
                {"id": memory_id, "score": round(float(score), 8)}
                for memory_id, score in candidates
            ],
        })
    return details


_REMOTE_QUERY_SECRET_RE = re.compile(
    r"(?:"
    r"\bgh[pousr]_[A-Za-z0-9]{16,}"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bsk-[A-Za-z0-9_-]{16,}"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\."
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^\s:@/]+:[^\s@/]+@"
    r"|(?i:\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token)"
    r"\s*[=:]\s*\S{6,})"
    r")"
)


def _looks_sensitive_for_remote(query: str) -> bool:
    """Fail closed when a query carries credential-shaped content.

    ``core/`` may not import the backend secret scanner, so this is a deliberately
    narrow, deterministic screen run before any remote planner/LLM call.
    """
    return bool(_REMOTE_QUERY_SECRET_RE.search(str(query or "")))


def _source_safety_metadata(record: MemoryRecord) -> dict:
    """Project only trust flags needed by grounded recall, never caller metadata.

    ``sensitivity`` is included because every remote (Jev/LLM) boundary must be able
    to refuse secret-classified content. Omitting it let a confidential memory with no
    regex-detectable secret literal reach a remote endpoint verbatim.
    """
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    provenance = metadata.get("provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    quarantine = metadata.get("quarantine")
    quarantine = quarantine if isinstance(quarantine, dict) else {}
    # Always project the effective label: a legacy row may carry the secret flag in
    # metadata only, and a missing, empty or unknown label is treated as secret.
    column = getattr(record, "sensitivity", None)
    if not remote_processing_allowed(column, record.metadata):
        sensitivity = "secret"
    elif "sensitive" in {str(column).strip().casefold(),
                         str(metadata.get("sensitivity") or "").strip().casefold()}:
        sensitivity = "sensitive"
    else:
        sensitivity = "normal"
    out: dict[str, Any] = {"sensitivity": sensitivity}
    trust = {}
    if provenance.get("trusted") is False:
        trust["trusted"] = False
    if provenance.get("quarantined") is True:
        trust["quarantined"] = True
    if trust:
        out["provenance"] = trust
    if str(quarantine.get("state", "")).casefold() == "quarantined":
        out["quarantine"] = {"state": "quarantined"}
    # Grounded support scoring keeps secret sources away from remote embedders.
    if is_secret_memory(record.sensitivity, metadata):
        out["sensitivity"] = "secret"
    elif embedding_source_requires_locality(record):
        out["local_embedding_only"] = True
    return out


def _consolidated_source(record: MemoryRecord) -> bool:
    """Whether a candidate is a consolidated digest/profile (provenance-based).

    Reads the projected provenance field first, then falls back to the same marker
    inside ``metadata`` for legacy/synced rows that predate the dedicated column
    (the write path copies, not pops, so both views agree on current rows).
    """
    provenance = record.provenance if isinstance(record.provenance, dict) else {}
    source = str(provenance.get("source") or "").strip().casefold()
    if not source:
        metadata = record.metadata if isinstance(record.metadata, dict) else {}
        nested = metadata.get("provenance")
        nested = nested if isinstance(nested, dict) else {}
        source = str(nested.get("source") or "").strip().casefold()
    return source in CONSOLIDATION_SOURCES


def _consolidation_evidence(
    record: MemoryRecord, *, store=None, flt: Optional[SearchFilter] = None,
) -> list[str]:
    """Source memory ids a consolidated digest/profile summarizes (citable evidence).

    Returns the union of the persisted ``consolidates``/``profiles`` memory links and
    any equivalent id lists in the record's provenance/metadata.  When a caller
    supplies the active filter, every endpoint is reloaded and checked against that
    filter before its id is exposed; this prevents a cross-repository link or forged
    provenance list from widening a recall response.  This surfaces the digest's
    sources as evidence ids for citation without duplicating their bodies; ordinary
    memories have no such links and yield ``[]``.
    """
    # Collect all candidate IDs first, then batch-check visibility for efficiency.
    candidates: list[str] = []
    seen_candidates: set[str] = set()

    def collect_candidate(value: object) -> None:
        memory_id = str(value or "").strip()
        if memory_id and memory_id not in seen_candidates:
            seen_candidates.add(memory_id)
            candidates.append(memory_id)

    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    provenance = record.provenance if isinstance(record.provenance, dict) else {}
    nested = metadata.get("provenance")
    nested = nested if isinstance(nested, dict) else {}
    for container in (provenance, nested):
        for key in ("consolidates", "profiles"):
            values = container.get(key)
            if isinstance(values, str):
                values = [values]
            if isinstance(values, (list, tuple, set)):
                for value in values:
                    collect_candidate(value)
    if record.id and store is not None and hasattr(store, "get_links"):
        try:
            try:
                links = store.get_links(record.id, flt=flt)
            except TypeError:
                # Keep compatibility with older store adapters that do not yet
                # accept the temporal filter keyword; endpoint scope validation
                # below still applies when a filter is active.
                links = store.get_links(record.id)
            for link in links:
                relation = str(link.get("relation") or "")
                if relation not in ("consolidates", "profiles"):
                    continue
                endpoint_a = str(link.get("a") or "").strip()
                endpoint_b = str(link.get("b") or "").strip()
                # The digest is one endpoint of the link; the other is the
                # summarized source memory it must expose as evidence.
                other = endpoint_b if endpoint_a == record.id else endpoint_a
                if not other or other == record.id:
                    continue
                collect_candidate(other)
        except Exception as exc:
            # Link lookup is best-effort evidence enrichment, never a recall failure.
            logger.warning(
                "consolidation evidence link lookup failed (%s)",
                type(exc).__name__,
            )

    # Respect the store's bounded visibility query. A digest can accumulate more
    # sources than one SQL IN clause permits across repeated consolidations.
    evidence: list[str] = []
    if store is not None and flt is not None and candidates:
        try:
            visible_ids: set[str] = set()
            for start in range(0, len(candidates), IN_CLAUSE_CHUNK):
                visible_ids.update(store.visible_memory_ids(
                    candidates[start:start + IN_CLAUSE_CHUNK], flt=flt,
                ))
            for memory_id in candidates:
                if memory_id in visible_ids:
                    evidence.append(memory_id)
        except Exception as exc:
            logger.debug(
                "consolidation evidence batch visibility check failed (%s)",
                type(exc).__name__,
            )
    else:
        # No filter or no store - return all candidates
        evidence = candidates

    return evidence





def _absolute_retrieval_support(
    query: str,
    content: str,
    *,
    title: str = "",
    semantic_cosine: float,
) -> float:
    """Bounded, query-independent support from evidence retrieval already computed.

    Vector backends return raw cosine similarity. Lexical Jaccard supplies a useful
    absolute fallback when the vector arm is disabled or a lexical candidate fell
    outside the vector arm's top-k. Unlike fused rank, neither component is min-max
    normalised against the other candidates in this response.
    """
    try:
        raw_semantic = float(semantic_cosine)
    except (TypeError, ValueError, OverflowError):
        raw_semantic = 0.0
    semantic = max(0.0, min(1.0, raw_semantic)) if math.isfinite(raw_semantic) else 0.0
    # Titles improve candidate discovery, but are metadata rather than answer-bearing
    # evidence.  Keeping them out of the absolute gate aligns adaptive routing with
    # grounded recall and prevents a keyword-stuffed title from qualifying garbage.
    lexical = jaccard(tokenize(query), tokenize(content or ""))
    return max(semantic, lexical)


@functools.lru_cache(maxsize=4096)
def _entity_pattern(name: str) -> re.Pattern[str]:
    """Match an entity as a complete token/phrase, not inside unrelated words."""
    return re.compile(r"(?<!\w)" + re.escape(name) + r"(?!\w)", re.IGNORECASE)


def _significant_tokens(text: str) -> set[str]:
    """Casefolded significant tokens: separator-split sub-tokens of length >= 3,
    so "sync-job" yields {"sync", "job"}; plus the full folded token when it is
    at least 3 characters (ids like "paseto" or "c++" stay matchable)."""
    tokens: set[str] = set()
    for raw in re.findall(r"[\w@#.+-]+", text):
        folded = raw.casefold()
        if len(folded) >= 3:
            tokens.add(folded)
        for part in re.split(r"[\s_\-@#.+/]+", raw):
            if len(part) >= 3:
                tokens.add(part.casefold())
    return tokens


def _finite_arm_items(arm: object) -> list[tuple[object, float]]:
    if not isinstance(arm, dict):
        return []
    return [
        (memory_id, score)
        for memory_id, raw_score in arm.items()
        if (score := _finite_arm_value(raw_score)) is not None
    ]


def _ranked(arm: dict[str, float], recs: dict) -> list[str]:
    # Tie-break on id: RRF depends on rank position, so equal arm scores must not order
    # differently between runs (they feed the final score). Adapters can return
    # malformed scores; those are absent evidence, not zero-scored memories.
    return [
        memory_id
        for memory_id, _ in sorted(
            _finite_arm_items(arm),
            key=lambda item: (-item[1], str(item[0])),
        )
        if isinstance(memory_id, str) and memory_id in recs
    ]


def _call_temporal_store(
    method,
    flt: SearchFilter,
    *args,
    requested_historical: Optional[bool] = None,
    **kwargs,
):
    """Call an optional code-store extension without masking implementation bugs.

    Older third-party stores may not expose the v5 ``flt`` keyword. Current reads can
    retain their legacy behavior, but historical reads must fail closed: retrying a
    method without the filter would silently substitute present-day code evidence.
    Signature inspection distinguishes an unsupported keyword from a genuine
    ``TypeError`` raised inside the implementation, which is allowed to propagate.
    """
    try:
        parameters = inspect.signature(method).parameters.values()
        supports_filter = any(
            parameter.name == "flt"
            or parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        )
    except (TypeError, ValueError):
        supports_filter = False
    if supports_filter:
        return method(*args, flt=flt, **kwargs)
    if flt.historical if requested_historical is None else requested_historical:
        return []
    return method(*args, **kwargs)
