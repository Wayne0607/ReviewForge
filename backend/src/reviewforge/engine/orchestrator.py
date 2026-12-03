"""Orchestrator — the main review loop.

Coordinates Planner → Reviewers → Dynamic Calibration → Commenter.
Persists all results to the database for dashboard consumption.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from langchain_openai import ChatOpenAI

from reviewforge.core.candidate_evidence import check_approval, check_packet, claim_digest, decision_for, packet_for
from reviewforge.core.config import DiscoveryConfig, PipelineV4Config
from reviewforge.core.database import Database
from reviewforge.core.evaluation_telemetry import build_evaluation_telemetry
from reviewforge.core.events import EventBus
from reviewforge.core.loop_detector import LoopDetector
from reviewforge.core.reviewer_catalog import REVIEWER_CATALOG
from reviewforge.core.scheduler import Scheduler
from reviewforge.core.specs import SpecRegistry
from reviewforge.core.state import Finding, Note, ReviewTask, StateStore
from reviewforge.engine.calibrator import DynamicCalibrator, apply_actionability_gate, apply_code_evidence_gate
from reviewforge.engine.candidate_verification import POLICY as CANDIDATE_POLICY
from reviewforge.engine.candidate_verification import CandidateVerifier, consolidate_candidates
from reviewforge.engine.context_engine import ContextEngine, render_impact_manifest
from reviewforge.engine.contract_discovery import STRATEGY as DISCOVERY_STRATEGY
from reviewforge.engine.coverage_gap import build_evidence_cards, filter_gap_findings
from reviewforge.engine.coverage_ledger import (
    CoverageCell,
    CoverageDimension,
    CoverageLedger,
    CoverageStatus,
)
from reviewforge.engine.cross_pr_analyzer import CrossPRAnalyzer
from reviewforge.engine.detectors.unified_diff import iter_right_lines
from reviewforge.engine.escalation import EscalationReviewer, PublicationGateReviewer
from reviewforge.engine.evidence_verifier import (
    EvidenceItem,
    EvidenceVerdict,
    EvidenceVerifier,
)
from reviewforge.engine.finding_anchors import (
    reanchor_accessibility_findings,
    reanchor_quality_detector_duplicates,
    reanchor_security_detector_duplicates,
    unsupported_python_open_redirect_findings,
)
from reviewforge.engine.hypothesis import HypothesisStatus
from reviewforge.engine.model_router import ModelRouter
from reviewforge.engine.phase0 import finding_identity, scan_changed_files
from reviewforge.engine.pipeline_v4 import run_hypothesis_pipeline
from reviewforge.engine.planner import Planner
from reviewforge.engine.proof_gate import accepted as publication_accepted
from reviewforge.engine.proof_gate import completed as publication_completed
from reviewforge.engine.publication_evidence import protect_publication_finding
from reviewforge.engine.publication_policy import (
    PolicyDecision,
    PublicationPolicy,
    PublicationPolicyConfig,
    format_verify_reason,
)
from reviewforge.engine.publication_triage import (
    TRIAGE_TAG_CONFIRMED,
    TRIAGE_TAG_FILTERED,
    TRIAGE_TAG_NEEDS_TOOL,
    VERDICT_CONFIRMED,
    VERDICT_FALSE_POSITIVE,
    PublicationTriage,
    PublicationTriageConfig,
    TriageStats,
)
from reviewforge.engine.reviewers import REVIEWER_MAP, BaseReviewer
from reviewforge.engine.root_cause import cluster_root_causes
from reviewforge.engine.run_health import RunHealth
from reviewforge.engine.security_categories import is_security_category
from reviewforge.engine.semantic_diff import SemanticUnit, compile_semantic_changeset
from reviewforge.engine.sibling_invariants import findings_from_sibling_invariants
from reviewforge.engine.token_tracker import RunContext, TrackedChatLLM
from reviewforge.engine.verifier import Verifier
from reviewforge.tools.gateway import ToolGateway
from reviewforge.tools.github_api import MAX_REVIEW_COMMENTS_PER_REQUEST

logger = logging.getLogger(__name__)

# ── Correctness-task slicing budget ──────────────────────────────────────
# The reviewer prompt has a 36k-char diff ceiling (_REVIEWER_MAX_DIFF_CHARS
# in prompt.py).  System preamble, skill body, impact manifest, and
# per-file "### path" headers all consume that budget, so a 24k-char
# chunk target leaves ~12k for non-diff content and avoids the blanket
# shallow truncation that defeats deep correctness review on large PRs.
_SLICE_MAX_FILES = 8
_SLICE_MAX_DIFF_CHARS = 24_000


def _split_oversized_correctness_tasks(
    tasks: list[ReviewTask],
    file_diffs: dict[str, str],
    *,
    max_files: int = _SLICE_MAX_FILES,
    relation_aware: bool = False,
) -> list[ReviewTask]:
    """Split oversized ``correctness_reviewer`` tasks into bounded chunks.

    Only tasks whose ``reviewer`` is exactly ``correctness_reviewer`` are
    candidates for splitting.  Non-correctness tasks and correctness tasks
    already within both budgets are returned unchanged (same object / id).

    Chunking uses deterministic sequential greedy packing in original file
    order.  A single file whose rendered cost exceeds the character budget
    becomes a one-file chunk and is never dropped or duplicated.

    Args:
        tasks: Planner-proposed tasks (may be empty).
        file_diffs: Per-file patch cache from ``state.file_diffs``.

    Returns:
        A flat list of tasks ready for ``state.add_task``.
    """
    if not tasks:
        return tasks

    result: list[ReviewTask] = []
    for task in tasks:
        # Non-correctness tasks pass through regardless of size.
        if task.reviewer != "correctness_reviewer":
            result.append(task)
            continue

        files = task.files
        # A single file (or empty list) cannot be split further — return unchanged.
        if len(files) <= 1:
            result.append(task)
            continue

        # Check whether splitting is needed: file-count *or* char budget.
        needs_split = len(files) > max_files
        if not needs_split:
            total_cost = sum(len(f"### {fp}\n{file_diffs.get(fp, '')}\n\n") for fp in files)
            needs_split = total_cost > _SLICE_MAX_DIFF_CHARS

        if not needs_split:
            result.append(task)
            continue

        if relation_aware:
            from reviewforge.engine.discovery_grouping import related_file_groups

            for group in related_file_groups(files, file_diffs, max_files=max_files, max_chars=_SLICE_MAX_DIFF_CHARS):
                result.append(ReviewTask(reviewer=task.reviewer, files=group, rationale=task.rationale))
            continue

        # Sequential greedy packing — preserve original file order for the baseline.
        chunks: list[list[str]] = []
        current: list[str] = []
        current_cost = 0

        for fp in files:
            patch = str(file_diffs.get(fp, ""))
            cost = len(f"### {fp}\n{patch}\n\n")

            if current:
                # Would adding this file exceed either budget?
                if len(current) + 1 > max_files or current_cost + cost > _SLICE_MAX_DIFF_CHARS:
                    chunks.append(current)
                    current = []
                    current_cost = 0

            current.append(fp)
            current_cost += cost

        if current:
            chunks.append(current)

        # Emit fresh ReviewTask instances with distinct ids, preserving
        # the original reviewer and rationale.
        for chunk_files in chunks:
            result.append(
                ReviewTask(
                    reviewer=task.reviewer,
                    files=chunk_files,
                    rationale=task.rationale,
                )
            )

    return result


@dataclass(frozen=True)
class CommentDeliveryResult:
    """Per-finding delivery outcome used to decide whether a run is resumable."""

    reported: int = 0
    permanent_rejections: int = 0
    transient_failures: int = 0
    errors: tuple[str, ...] = ()

    @property
    def retryable(self) -> bool:
        return self.transient_failures > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "reported": self.reported,
            "comments_posted": self.reported,
            "permanent_rejections": self.permanent_rejections,
            "transient_failures": self.transient_failures,
            "retryable": self.retryable,
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class _TaskRecovery:
    """Trusted task identities restored from one persisted run."""

    checkpoint_version: int = 0
    incomplete_task_ids: frozenset[str] = frozenset()
    runnable_task_ids: frozenset[str] = frozenset()
    planner_rounds_complete: bool = False

    @property
    def publication_only_safe(self) -> bool:
        return self.checkpoint_version >= 2 and self.planner_rounds_complete and not self.incomplete_task_ids


class _RunFinalizationError(RuntimeError):
    """Raised after a terminal database transition could not be made reliable."""


@dataclass
class _DedupStats:
    """Phase 2 (perf/gate-dedup-20260729): measurement of gate-input dedup."""

    collapsed: int = 0
    buckets: int = 0


def _should_escalate_finding(
    finding: Finding,
    confidence_min: float,
    confidence_max: float,
    high_confidence_security_threshold: float = 0.75,
) -> bool:
    """Route only ambiguous findings into the expensive agentic verifier."""
    if is_security_category(finding.category) and finding.confidence >= high_confidence_security_threshold:
        return False
    return EscalationReviewer.should_escalate(finding, confidence_min, confidence_max)


class Orchestrator:
    """Main review loop: Planner → Reviewers → Dynamic Calibration → Commenter."""

    def __init__(
        self,
        registry: SpecRegistry,
        gateway: ToolGateway,
        event_bus: EventBus,
        planner_llm: ChatOpenAI,
        reviewer_llm: ChatOpenAI,
        calibrator_llm: ChatOpenAI,
        db: Database | None = None,
        cross_pr_llm: ChatOpenAI | None = None,
        github_client: Any = None,
        model_router: ModelRouter | None = None,
        agentic_reviewers: list[str] | None = None,
        agentic_default: bool = False,
        escalation_enabled: bool = True,
        escalation_confidence_min: float = 0.4,
        escalation_confidence_max: float = 0.7,
        escalation_max_steps: int = 3,
        escalation_max_tokens: int = 5000,
        escalation_llm: ChatOpenAI | None = None,
        publication_gate_enabled: bool = False,
        publication_gate_max_steps: int = 4,
        publication_gate_max_tokens: int = 6000,
        publication_gate_concurrency: int = 4,
        publication_gate_dedup: bool = True,
        root_cause_extended_families: bool = True,
        publication_triage_enabled: bool = False,
        publication_triage_batch_size: int = 6,
        publication_triage_concurrency: int = 1,
        publication_triage_max_candidates: int = 24,
        publication_triage_context_lines: int = 12,
        publication_triage_max_tokens: int = 4000,
        # Optional independent LLM for the publication gate role.  When
        # omitted the orchestrator falls back to ``reviewer_llm`` so older
        # callers keep working.
        publication_gate_llm: ChatOpenAI | None = None,
        publication_policy: PublicationPolicy | None = None,
        coverage_gap_enabled: bool = False,
        coverage_gap_min_risk_score: int = 4,
        coverage_gap_max_cards: int = 3,
        coverage_gap_min_confidence: float = 0.65,
        skills_dir: str | Path | None = None,
        # V3 coverage-driven pipeline (all default off)
        v3_enabled: bool = False,
        v3_coverage_min_risk_score: float = 0.15,
        v3_coverage_max_cells_per_round: int = 24,
        v3_coverage_max_attempts: int = 2,
        v3_evidence_mode: str = "shadow",
        v3_evidence_max_candidates: int = 20,
        output_language: str = "zh-CN",
        pipeline_v4_config: PipelineV4Config | None = None,
        discovery_config: DiscoveryConfig | None = None,
    ) -> None:
        self._registry = registry
        self._gateway = gateway
        self._events = event_bus
        self._db = db
        self._model_router = model_router  # D6: 多模型路由
        self._output_language = output_language
        self._pipeline_v4_config = pipeline_v4_config or PipelineV4Config()
        self._discovery_config = discovery_config or DiscoveryConfig()
        self._agentic_reviewers = set(agentic_reviewers or [])  # W1: agentic 显式 allowlist
        self._agentic_default = agentic_default  # #1: 无 allowlist 时所有 reviewer 默认走工具循环

        # Escalation config
        self._escalation_enabled = escalation_enabled
        self._escalation_confidence_min = escalation_confidence_min
        self._escalation_confidence_max = escalation_confidence_max
        self._escalation_max_steps = escalation_max_steps
        self._escalation_max_tokens = escalation_max_tokens
        self._publication_gate_enabled = publication_gate_enabled
        self._publication_gate_max_steps = max(1, publication_gate_max_steps)
        self._publication_gate_max_tokens = max(1, publication_gate_max_tokens)
        self._publication_gate_concurrency = max(1, publication_gate_concurrency)
        self._publication_gate_dedup = bool(publication_gate_dedup)
        self._root_cause_extended_families = bool(root_cause_extended_families)
        self._publication_triage_config = PublicationTriageConfig(
            enabled=publication_triage_enabled,
            batch_size=publication_triage_batch_size,
            concurrency=publication_triage_concurrency,
            max_candidates=publication_triage_max_candidates,
            context_lines=publication_triage_context_lines,
            max_tokens=publication_triage_max_tokens,
        ).normalized()
        # The publication gate has its own functional role, so it must be
        # able to use a dedicated LLM instead of inheriting reviewer_llm.
        # Older call sites can omit ``publication_gate_llm`` and the
        # orchestrator falls back to reviewer_llm.
        self._publication_gate_llm_raw = publication_gate_llm or reviewer_llm
        self._publication_gate_reviewer: PublicationGateReviewer | None = None
        self._publication_policy: PublicationPolicy = publication_policy or PublicationPolicy(PublicationPolicyConfig())
        self._coverage_gap_enabled = coverage_gap_enabled
        self._coverage_gap_min_risk_score = max(0, coverage_gap_min_risk_score)
        self._coverage_gap_max_cards = max(0, coverage_gap_max_cards)
        self._coverage_gap_min_confidence = min(1.0, max(0.0, coverage_gap_min_confidence))

        # V3 coverage-driven pipeline config
        self._v3_enabled = v3_enabled
        self._v3_coverage_min_risk_score = min(1.0, max(0.0, v3_coverage_min_risk_score))
        self._v3_coverage_max_cells_per_round = max(1, v3_coverage_max_cells_per_round)
        self._v3_coverage_max_attempts = max(1, v3_coverage_max_attempts)
        normalized_evidence_mode = str(v3_evidence_mode).strip().lower()
        self._v3_evidence_mode = (
            normalized_evidence_mode if normalized_evidence_mode in {"off", "shadow", "enforce"} else "off"
        )
        self._v3_evidence_max_candidates = max(1, v3_evidence_max_candidates)

        # V3 runtime tracking (populated per-run)
        # TODO(architecture): these mutable fields belong to a per-run context.
        # Add a same-Orchestrator concurrent-run isolation test before enabling
        # V3 on a singleton runtime; moving them is intentionally out of scope
        # for the RunHealth/finalization change.
        self._v3_change_set = None
        self._v3_ledger: CoverageLedger | None = None
        self._v3_task_dimensions: dict[str, list[str]] = {}  # task_id → [dimension, ...]
        self._v3_closure_task_ids: set[str] = set()
        self._v3_closure_finding_ids: set[str] = set()

        # V3 evidence verifier (lazy-init, only when v3_enabled and mode != off)
        self._v3_evidence_verifier: EvidenceVerifier | None = None
        self._calibrator_llm_raw = calibrator_llm  # store for lazy evidence LLM init
        self._v3_evidence_summary: dict[str, Any] | None = None

        # Token tracking context — updated per-run
        self._token_ctx = RunContext()
        self._escalation_llm_raw = escalation_llm or reviewer_llm

        # Wrap LLMs with token tracking if DB available
        if db:
            tracked_planner = TrackedChatLLM(inner=planner_llm, ctx=self._token_ctx, agent_name="planner")
            tracked_calibrator = TrackedChatLLM(inner=calibrator_llm, ctx=self._token_ctx, agent_name="calibrator")
            self._planner = Planner(tracked_planner, registry, output_language=self._output_language)
            self._calibrator = DynamicCalibrator(tracked_calibrator, registry)
            self._reviewer_llm = TrackedChatLLM(inner=reviewer_llm, ctx=self._token_ctx, agent_name="reviewer")
            if cross_pr_llm:
                cross_pr_llm = TrackedChatLLM(inner=cross_pr_llm, ctx=self._token_ctx, agent_name="cross_pr_analyzer")
        else:
            self._planner = Planner(planner_llm, registry, output_language=self._output_language)
            self._calibrator = DynamicCalibrator(calibrator_llm, registry)
            self._reviewer_llm = reviewer_llm

        self._cross_pr = CrossPRAnalyzer(db, cross_pr_llm, github_client) if db else None
        self._context_engine = ContextEngine(gateway, db)
        self._verifier = Verifier()  # #5: 纯逻辑去重/合并阶段（在 LLM 校准之前）
        self._escalation_reviewer: EscalationReviewer | None = None
        # B4: LoopDetector 每 run 新建，避免跨 run 状态污染
        # Plugin-loaded reviewers (merged at init time)
        self._extra_reviewers: dict[str, type[BaseReviewer]] = {}

        # 渐进式 Skill 加载（Level 1）：发现 skills，建立 reviewer_type -> [SkillMeta] 1:N 映射
        from reviewforge.skills.loader import SkillLoader

        self._skill_loader = SkillLoader(skills_dir or Path(__file__).resolve().parent.parent / "skills")
        self._skills_by_type: dict[str, list[Any]] = {}
        try:
            for meta in self._skill_loader.discover():
                if meta.reviewer_type:
                    self._skills_by_type.setdefault(meta.reviewer_type, []).append(meta)
        except Exception as e:
            logger.warning(f"Skill discovery failed: {e}")

    def register_plugin_reviewers(self, plugins: dict[str, type[BaseReviewer]]) -> None:
        """Merge plugin-loaded reviewers into the reviewer map."""
        self._extra_reviewers.update(plugins)

    @property
    def skills_dir(self):
        """Directory the SkillLoader scans (for console-driven skill CRUD)."""
        return self._skill_loader._skills_dir

    def reload_skills(self) -> int:
        """Re-scan the skills directory and rebuild the reviewer_type → [SkillMeta] map.

        Skill *bodies* are already read fresh per run; this picks up new skills and
        changed frontmatter (the type mapping) without a restart. Returns skill count.
        """
        self._skills_by_type = {}
        metas = self._skill_loader.discover()
        for meta in metas:
            if meta.reviewer_type:
                self._skills_by_type.setdefault(meta.reviewer_type, []).append(meta)
        return len(metas)

    def register_config_agent(
        self,
        *,
        reviewer_type: str,
        description: str,
        allowed_tools: list[str],
        model_profile: str = "default",
        max_steps: int = 6,
        instructions: str = "",
    ) -> str:
        """Register a config-type reviewer into the live registry + reviewer map (no restart).

        Returns the reviewer name (``<reviewer_type>_reviewer``).
        """
        from reviewforge.core.specs import AgentSpec
        from reviewforge.engine.generic_reviewer import make_config_reviewer

        name = f"{reviewer_type}_reviewer"
        self._registry.register_agent(
            AgentSpec(
                name=name,
                role="executor",
                description=description,
                allowed_tools=list(allowed_tools),
                model_profile=model_profile,
                max_steps=max_steps,
            )
        )
        self._extra_reviewers[name] = make_config_reviewer(
            name=name, reviewer_type=reviewer_type, instructions=instructions, max_steps=max_steps
        )
        return name

    def unregister_config_agent(self, reviewer_type: str) -> bool:
        """Remove a config-type reviewer from the live registry + reviewer map."""
        name = f"{reviewer_type}_reviewer"
        removed = self._extra_reviewers.pop(name, None) is not None
        self._registry.unregister_agent(name)
        return removed

    def _resolve_skill(self, metas: list[Any], language: str | None = None, framework: str | None = None) -> Any | None:
        """从同 reviewer_type 的多个 skill 中按语言/框架选出最佳匹配。

        优先级:
          1. (lang, fw)   精确匹配 — 例如 Vue TS 文件走 vue_patterns
          2. (lang, none)  语言匹配且无框架限制 — 例如 Go 文件走 go_best_practices
          3. (*, fw)      框架匹配（语言不限）— 例如 Vue JS 文件也走 vue_patterns
          4. (*, *)       通用 skill（无语言无框架限制）— 例如 security_rules, code_quality
          5. 兜底: 同类型任意一个
        """
        if not metas:
            return None

        # 1. (language, framework) exact
        if language and framework:
            for m in metas:
                if language in m.languages and framework in m.frameworks:
                    return m

        # 2. (language, no framework restriction) — best when we know the language
        if language:
            for m in metas:
                if language in m.languages and not m.frameworks:
                    return m

        # 3. (*, framework) — framework match with any (or no) language
        if framework:
            for m in metas:
                langs = m.languages
                has_lang_match = (not langs) or (language and language in langs)
                if framework in m.frameworks and has_lang_match:
                    return m

        # 4. (language, *) only when framework IS known but no exact (lang,fw) match
        if language and framework:
            for m in metas:
                if language in m.languages:
                    return m

        # 5. Universal — no language or framework constraints
        for m in metas:
            if not m.languages and not m.frameworks:
                return m

        # 6. Any skill of this type
        for m in metas:
            return m

        return None

    def _detect_task_language(self, task: Any) -> str | None:
        """从 task 文件列表检测主导语言（多数投票）。"""
        from collections import Counter

        from reviewforge.engine.symbol_extractor import detect_language

        if not task.files:
            return None
        langs = [detect_language(f) for f in task.files]
        known = [lang for lang in langs if lang and lang != "unknown"]
        if not known:
            return None
        return Counter(known).most_common(1)[0][0]

    def _detect_task_framework(self, task: Any) -> str | None:
        """从前端文件中检测使用的框架。

        仅处理 JS/TS 文件，通过特征导入或文件扩展名判断框架。
        """
        if not task.files:
            return None

        # 扩展名特征（最强信号）
        ext_fw = {".vue": "vue", ".svelte": "svelte"}
        for f in task.files:
            for ext, fw in ext_fw.items():
                if f.endswith(ext):
                    return fw

        # JSX/TSX 默认 React（后续可通过 import 内容精判）
        has_jsx = any(f.endswith((".jsx", ".tsx")) for f in task.files)
        if has_jsx:
            return "react"

        return None

    @staticmethod
    def _task_checkpoint_kind(task: ReviewTask) -> str:
        if task.rationale.startswith("v3 targeted closure:"):
            return "v3_closure"
        if task.reviewer == "coverage_gap_reviewer":
            return "coverage_gap"
        return "reviewer"

    @staticmethod
    def _stable_specialized_task_id(kind: str, *identity_parts: str) -> str:
        identity = "\x00".join((kind, *identity_parts))
        return f"task_{kind}_{uuid.uuid5(uuid.NAMESPACE_URL, identity).hex}"

    async def _checkpoint_task(self, run_id: str, task: ReviewTask) -> None:
        """Persist one task state without using reviewer metrics as recovery data."""

        if not self._db:
            return
        await self._db.upsert_task_checkpoint(
            run_id=run_id,
            task_id=task.id,
            reviewer_name=task.reviewer,
            files=task.files,
            status=task.status,
            error=task.error,
            rationale=task.rationale,
            task_kind=self._task_checkpoint_kind(task),
        )

    async def _add_task_checkpointed(self, state: StateStore, run_id: str, task: ReviewTask) -> None:
        state.add_task(task)
        await self._checkpoint_task(run_id, task)

    async def _add_planner_round_checkpointed(
        self,
        state: StateStore,
        run_id: str,
        tasks: list[ReviewTask],
    ) -> tuple[str, str]:
        """Atomically seal a complete Planner proposal before exposing tasks."""

        round_id = f"planner_{uuid.uuid4().hex}"
        task_hash = ""
        if self._db:
            task_hash = await self._db.checkpoint_task_round(
                run_id=run_id,
                round_id=round_id,
                tasks=[
                    {
                        "task_id": task.id,
                        "reviewer_name": task.reviewer,
                        "files": task.files,
                        "task_kind": self._task_checkpoint_kind(task),
                        "rationale": task.rationale,
                    }
                    for task in tasks
                ],
            )
        for task in tasks:
            state.add_task(task)
        return round_id, task_hash

    async def _update_task_checkpointed(
        self,
        state: StateStore,
        run_id: str,
        task_id: str,
        **updates: Any,
    ) -> None:
        state.update_task(task_id, **updates)
        await self._checkpoint_task(run_id, state.get_task(task_id))

    async def _flush_task_checkpoints(self, state: StateStore, run_id: str) -> None:
        """Flush terminal task states after their findings are durable.

        Completed tasks are intentionally not checkpointed as completed in the
        worker callback: review findings are persisted later in the pipeline.
        Retaining ``claimed`` across that crash window forces a safe retry
        instead of skipping a task whose output was never stored.
        """

        for task in state.list_tasks():
            await self._checkpoint_task(run_id, task)

    def _evaluation_coverage(self, *, available: bool) -> dict[str, Any]:
        """Return a bounded, explicit coverage snapshot for evaluation."""
        if not available or not self._v3_enabled or self._v3_ledger is None:
            high_risk = {"total": 0, "resolved": 0, "unresolved": 0, "status": "unavailable"}
            return {
                "available": False,
                "threshold": self._v3_coverage_min_risk_score,
                "status": "unavailable",
                "high_risk": high_risk,
            }

        high_risk_cells = [cell for cell in self._v3_ledger.cells if cell.risk >= self._v3_coverage_min_risk_score]
        # Operational terminality is not evidence of coverage: ABSTAINED and
        # FAILED remain visible as unresolved evaluation gaps. They do not,
        # however, directly fail RunHealth (NO_ISSUE closure is not wired yet).
        resolved = sum(cell.status in (CoverageStatus.COVERED, CoverageStatus.NO_ISSUE) for cell in high_risk_cells)
        unresolved = len(high_risk_cells) - resolved
        status = "complete" if unresolved == 0 else "incomplete"
        return {
            "available": True,
            "threshold": self._v3_coverage_min_risk_score,
            "status": status,
            "high_risk": {
                "total": len(high_risk_cells),
                "resolved": resolved,
                "unresolved": unresolved,
                "status": status,
            },
        }

    @staticmethod
    def _evaluation_funnel(
        state: StateStore,
        summary: dict[str, Any],
        publication: TriageStats | None,
        delivery: CommentDeliveryResult,
    ) -> dict[str, int]:
        """Capture only counters that are authoritative at finalization."""
        findings = state.list_findings()
        status_counts = {
            status: 0 for status in ("candidate", "confirmed", "false_positive", "reported", "duplicate", "withheld")
        }
        for finding in findings:
            if finding.status not in status_counts:
                raise ValueError(f"unsupported final finding status for telemetry: {finding.status!r}")
            status_counts[finding.status] += 1
        delivery_attempted = delivery.reported + delivery.permanent_rejections + delivery.transient_failures
        return {
            "findings_detected": len(findings),
            "findings_confirmed": status_counts["confirmed"] + status_counts["reported"],
            "findings_filtered": status_counts["false_positive"],
            "findings_reported": status_counts["reported"],
            "publication_candidates": publication.dedup_input if publication is not None else 0,
            "delivery_attempted": delivery_attempted,
            "delivery_reported": delivery.reported,
            "tasks_completed": int(summary.get("tasks_completed", 0)),
            "tasks_failed": int(summary.get("tasks_failed", 0)),
        }

    @staticmethod
    def _evaluation_validation_funnel(state: StateStore) -> list[dict[str, int | str]]:
        """Partition every final finding status exactly once, failing closed on drift."""
        counts = {
            status: 0 for status in ("candidate", "confirmed", "false_positive", "reported", "duplicate", "withheld")
        }
        for finding in state.list_findings():
            if finding.status not in counts:
                raise ValueError(f"unsupported final finding status for telemetry: {finding.status!r}")
            counts[finding.status] += 1
        total = sum(counts.values())
        return [
            {
                "stage": "finding_status",
                "input": total,
                "added": 0,
                "kept": counts["confirmed"] + counts["reported"],
                "filtered": counts["false_positive"],
                "merged": 0,
                # v1's residual bucket is retained for old consumers. Precise
                # dispositions live in the independent candidate_pipeline block.
                "inconclusive": counts["candidate"] + counts["duplicate"] + counts["withheld"],
                "failed": 0,
            }
        ]

    async def _finalize_run(
        self,
        *,
        run_id: str,
        state: StateStore,
        summary: dict[str, Any],
        health: RunHealth,
        publication: TriageStats | None,
        delivery: CommentDeliveryResult,
        coverage_available: bool,
        failure_prefix: str,
        resume_mode: str = "normal",
    ) -> dict[str, Any]:
        """Apply one health/event/DB policy to every successful exit path.

        A terminal event is an assertion that the matching database mutation
        committed.  Build/validate telemetry first, commit the database second,
        and only then publish telemetry and terminal events.
        """
        health.apply_to_summary(summary)
        telemetry = build_evaluation_telemetry(
            resume_mode=resume_mode,
            failures=health.failures_payload(),
            coverage=self._evaluation_coverage(available=coverage_available),
            funnel=self._evaluation_funnel(state, summary, publication, delivery),
            validation_funnel=self._evaluation_validation_funnel(state),
            candidate_pipeline=summary.get("candidate_pipeline"),
        )

        if self._db:
            intended_status = "failed" if health.operationally_incomplete else "completed"
            try:
                if health.operationally_incomplete:
                    await self._db.fail_run(
                        run_id,
                        failure_prefix + "; ".join(health.errors),
                        summary=summary,
                    )
                else:
                    await self._db.complete_run(run_id, summary)
            except Exception as exc:
                fallback_status = "unknown"
                fallback_error = ""
                if intended_status == "completed":
                    try:
                        await self._db.fail_run(
                            run_id,
                            f"finalization failed before completion event: {exc}",
                            summary=summary,
                        )
                        fallback_status = "failed"
                    except Exception as fallback_exc:
                        fallback_error = str(fallback_exc)
                self._events.emit(
                    "review.finalization_failed",
                    {
                        "run_id": run_id,
                        "intended_status": intended_status,
                        "persisted_status": fallback_status,
                        "error": str(exc),
                        "fallback_error": fallback_error,
                    },
                )
                raise _RunFinalizationError(f"could not finalize review run {run_id}: {exc}") from exc

        self._events.emit("evaluation.telemetry", telemetry)
        if health.operationally_incomplete:
            self._events.emit("review.partial", {**summary, "errors": health.errors})
        self._events.emit("review.completed", summary)
        return summary

    async def run(self, state: StateStore) -> dict[str, Any]:
        """Dispatch without changing the legacy execution contract."""

        mode = self._pipeline_v4_config.mode
        if mode == "legacy":
            try:
                return await self._run_legacy(state)
            finally:
                await self._gateway.cleanup_workspace(state)
        if mode == "hypothesis":
            return await self._run_hypothesis(state)
        if mode == "review_v42":
            from reviewforge.review_v42.integration import run_review_v42

            return await run_review_v42(self, state)
        if mode == "review_delivery":
            from reviewforge.review_delivery.integration import run_review_delivery

            return await run_review_delivery(self, state)
        if mode != "shadow":
            raise ValueError(f"unsupported pipeline mode: {mode!r}")

        summary = await self._run_legacy(state)
        if summary.get("status") == "duplicate_skipped":
            return summary
        try:
            await run_hypothesis_pipeline(self, state)
        except Exception as exc:
            logger.exception("Hypothesis shadow pipeline failed")
            self._events.emit("pipeline_v4.failed", {"mode": "shadow", "error_type": type(exc).__name__})
        finally:
            await self._gateway.cleanup_workspace(state)
        return summary

    async def _run_hypothesis(self, state: StateStore) -> dict[str, Any]:
        """Primary hypothesis pipeline: run the new path and publish it.

        Mirrors the legacy resume gate: a failed / stale run for the same PR head
        is resumed (reusing its run_id and a restored ledger so CONFIRMED/REFUTED
        hypotheses are not re-investigated), a freshly-active run is skipped, and
        otherwise a fresh run is created.
        """

        resumed = await self._db.get_resumable_run(state.repo, state.pr_number, state.head_sha) if self._db else None
        if resumed:
            run_id = resumed["run_id"]
            if not await self._db.restart_run(run_id):
                logger.info(
                    "Hypothesis run for %s/%s@%s was already claimed",
                    state.repo,
                    state.pr_number,
                    state.head_sha,
                )
                return {"status": "duplicate_skipped", "mode": "hypothesis"}
            state.ledger = await self._db.load_hypothesis_ledger(run_id)
            self._events.set_run_id(run_id)
            self._events.emit("review.resumed", {"repo": state.repo, "pr": state.pr_number, "run_id": run_id})
        else:
            if self._db and await self._db.has_active_run_for_head(state.repo, state.pr_number, state.head_sha):
                logger.info(
                    "Hypothesis run for %s/%s@%s is already active/completed",
                    state.repo,
                    state.pr_number,
                    state.head_sha,
                )
                return {"status": "duplicate_skipped", "mode": "hypothesis"}
            run_id = uuid.uuid4().hex[:12]
            self._events.set_run_id(run_id)
            self._events.emit("review.started", {"repo": state.repo, "pr": state.pr_number, "run_id": run_id})
            if self._db:
                await self._db.create_run(
                    run_id=run_id,
                    repo=state.repo,
                    pr_number=state.pr_number,
                    head_sha=state.head_sha,
                    base_sha=state.base_sha,
                )

        try:
            health = await run_hypothesis_pipeline(self, state)
        except (Exception, asyncio.CancelledError) as exc:
            if self._db:
                await self._db.fail_run(run_id, f"hypothesis pipeline interrupted: {type(exc).__name__}")
            self._events.emit("pipeline_v4.failed", {"mode": "hypothesis", "error_type": type(exc).__name__})
            raise
        finally:
            await self._gateway.cleanup_workspace(state)

        ledger = state.ledger
        hypotheses = list(ledger.items.values()) if ledger else []
        summary = {
            "status": "completed" if health.completed else "partial",
            "mode": "hypothesis",
            "confirmed": sum(1 for hypothesis in hypotheses if hypothesis.status == HypothesisStatus.CONFIRMED),
            "refuted": sum(1 for hypothesis in hypotheses if hypothesis.status == HypothesisStatus.REFUTED),
            "unknown": sum(1 for hypothesis in hypotheses if hypothesis.status == HypothesisStatus.UNKNOWN),
            "retryable": health.retryable,
        }
        if ledger is not None and ledger.protocol_version >= 3:
            # Investigation confirmation is a proposed explanation. Only a
            # current independent proof permits publication; neither number is
            # the count of comments actually sent to GitHub.
            investigated = [item for item in hypotheses if item.status == HypothesisStatus.CONFIRMED]
            reviewed = [item for item in investigated if publication_completed(item, ledger)]
            verified = sum(publication_accepted(item, ledger) for item in investigated)
            summary.update(
                protocol_version=ledger.protocol_version,
                total_findings=len(hypotheses),
                investigation_confirmed=summary["confirmed"],
                confirmed=verified,
                publication_verified=verified,
                publication_refuted=sum(
                    ledger.publication_reviews[item.id]["decision"] == "refuted" for item in reviewed
                ),
                publication_unknown=sum(
                    ledger.publication_reviews[item.id]["decision"] == "unknown" for item in reviewed
                ),
                publication_failures=len(investigated) - len(reviewed),
            )
        if self._db:
            try:
                if health.operationally_incomplete:
                    await self._db.fail_run(run_id, "; ".join(health.errors), summary=summary)
                else:
                    await self._db.complete_run(run_id, summary)
            except Exception:
                # A successful result must not mask an uncommitted DB state.
                logger.exception("hypothesis run finalization failed for %s", run_id)
                raise
        return summary

    async def _run_legacy(self, state: StateStore) -> dict[str, Any]:
        """Execute the full review pipeline. Returns summary."""
        loop_detector = LoopDetector()  # B4: per-run instance
        self._v3_evidence_summary = None
        task_recovery = _TaskRecovery()

        # Resume (可恢复): if a prior run for this exact (repo, pr, head_sha) didn't
        # complete, reuse its run_id and rehydrate findings + completed reviewers from
        # the DB so already-done work is skipped instead of redone.
        resumed = await self._db.get_resumable_run(state.repo, state.pr_number, state.head_sha) if self._db else None
        if resumed:
            run_id = resumed["run_id"]
            if not await self._db.restart_run(run_id):
                logger.info(
                    "Review retry for %s/%s@%s was already claimed", state.repo, state.pr_number, state.head_sha
                )
                return {
                    "status": "duplicate_skipped",
                    "total_findings": 0,
                    "confirmed": 0,
                    "false_positives": 0,
                    "tasks_completed": 0,
                    "tasks_failed": 0,
                }
            task_recovery = await self._rehydrate(
                state,
                run_id,
                checkpoint_version=int(resumed.get("task_checkpoint_version", 0)),
            )
            self._events.set_run_id(run_id)
            self._events.emit(
                "review.resumed",
                {
                    "repo": state.repo,
                    "pr": state.pr_number,
                    "run_id": run_id,
                    "prior_findings": len(state.findings),
                    "done_reviewers": len(state.list_tasks()),
                },
            )
        else:
            if self._db and await self._db.has_active_run_for_head(state.repo, state.pr_number, state.head_sha):
                logger.info(
                    "Review for %s/%s@%s is already active/completed", state.repo, state.pr_number, state.head_sha
                )
                return {
                    "status": "duplicate_skipped",
                    "total_findings": 0,
                    "confirmed": 0,
                    "false_positives": 0,
                    "tasks_completed": 0,
                    "tasks_failed": 0,
                }
            run_id = uuid.uuid4().hex[:12]
            self._events.set_run_id(run_id)
            self._events.emit("review.started", {"repo": state.repo, "pr": state.pr_number, "run_id": run_id})
            if self._db:
                await self._db.create_run(
                    run_id=run_id,
                    repo=state.repo,
                    pr_number=state.pr_number,
                    head_sha=state.head_sha,
                    base_sha=state.base_sha,
                )

        # Set token tracking context for this run
        if self._db:
            self._token_ctx.set(run_id, self._db)

        planner_errors: list[str] = []
        try:
            publication_retry_ids = {
                finding.id
                for finding in state.list_findings()
                if finding.status == "candidate" and finding.verified_by == "publication-gate-provider-error"
            }
            if resumed and publication_retry_ids and task_recovery.publication_only_safe:
                return await self._resume_publication_only(
                    state,
                    run_id,
                    publication_retry_ids,
                )

            # Build repository-aware context before planning. Failure is
            # non-fatal: the original diff-only pipeline remains available.
            self._events.emit("context_engine.started", {"file_count": len(state.files_changed)})
            try:
                manifest = await self._context_engine.build(state)
                self._events.emit(
                    "context_engine.completed",
                    {
                        "indexed_files": manifest.get("coverage", {}).get("indexed_files", 0),
                        "references": sum(len(item.get("paths", [])) for item in manifest.get("references", [])),
                        "wiki_pages": len(manifest.get("wiki_pages", [])),
                        "risk_signals": len(manifest.get("risk_signals", [])),
                    },
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Context Engine failed; continuing with diff-only review: %s", exc, exc_info=True)
                state.impact_manifest = {}
                self._events.emit("context_engine.failed", {"error": str(exc)})

            # Phase 0: deterministic coverage is independent of Planner routing
            # and Reviewer health. Keep its keys so later reviewer overlap can be
            # merged at ingestion instead of becoming duplicate findings.
            self._events.emit("deterministic_scan.started", {"file_count": len(state.files_changed)})
            scan_options = {"preserve_claims": True} if self._discovery_config.enabled else {}
            scan_result = await scan_changed_files(self._gateway, state, **scan_options)
            sibling_findings = findings_from_sibling_invariants(state.impact_manifest)
            scan_result.findings.extend(sibling_findings)
            phase0_keys = {finding_identity(finding) for finding in scan_result.findings}
            scan_identity = claim_digest if self._discovery_config.enabled else finding_identity
            existing_keys = {scan_identity(finding) for finding in state.list_findings()}
            added_count = 0
            for finding in scan_result.findings:
                key = scan_identity(finding)
                if key in existing_keys:
                    continue
                state.add_finding(finding)
                existing_keys.add(key)
                added_count += 1
            self._events.emit(
                "deterministic_scan.completed",
                {
                    "files_scanned": scan_result.files_scanned,
                    "files_failed": len(scan_result.file_errors),
                    "scanners_failed": len(scan_result.scanner_errors),
                    "findings_count": added_count,
                    "sibling_invariants": len(sibling_findings),
                },
            )

            # V3: compile SemanticChangeSet and build CoverageLedger
            if self._v3_enabled:
                await self._v3_compile_and_build_ledger(state)

            # Phase 1+2: iterative plan → schedule → execute (re-planning loop).
            # #4 Scheduler dispatches reviewers by priority with bounded concurrency.
            # #2/#3 bounded rounds; loop-detector rescue→stall guards repeats and writes
            # a Note that the Planner consumes when re-planning the next round.
            scheduler = Scheduler(concurrency=4)
            max_rounds = 3
            discovery_outcomes: dict[str, Any] = {}

            async def _run_one(task: ReviewTask) -> None:
                self._events.emit("reviewer.started", {"reviewer": task.reviewer, "files": task.files})
                t_start = time.monotonic()
                try:
                    reviewer = self._create_reviewer(task.reviewer)
                    if not reviewer:
                        await self._update_task_checkpointed(
                            state,
                            run_id,
                            task.id,
                            status="failed",
                            error=f"unknown reviewer: {task.reviewer}",
                        )
                        if self._db:
                            await self._db.insert_metric(
                                run_id, task.reviewer, status="failed", error=f"unknown reviewer: {task.reviewer}"
                            )
                        return
                    if reviewer._agentic and not self._has_agentic_context(task, state):
                        reviewer._agentic = False
                        self._events.emit(
                            "reviewer.agentic_skipped",
                            {
                                "reviewer": task.reviewer,
                                "reason": "impact manifest has no cross-file or historical graph evidence",
                            },
                        )
                    # 按 task 文件检测语言/框架，注入匹配的 skill
                    lang = self._detect_task_language(task)
                    fw = self._detect_task_framework(task)
                    self._attach_skill(reviewer, lang, fw)
                    reviewer._target_language = lang or ""
                    reviewer._target_framework = fw or ""
                    findings = await reviewer.execute(task, state)
                    accepted_task_findings: list[Finding] = []
                    for f in findings:
                        if not self._discovery_config.enabled and finding_identity(f) in phase0_keys:
                            continue
                        if self._discovery_config.enabled and f.id in state.findings:
                            prior = state.get_finding(f.id)
                            if claim_digest(prior) != claim_digest(f):
                                raise ValueError("resumed discovery changed an existing candidate's claim")
                            accepted_task_findings.append(prior)
                            continue
                        state.add_finding(f)
                        accepted_task_findings.append(f)
                    # Completion is flushed only after findings are persisted;
                    # until then the durable task stays claimed and is safely
                    # retried after a crash.
                    outcome = getattr(reviewer, "_discovery_result", None)
                    if outcome is not None:
                        discovery_outcomes[task.id] = outcome
                    partial = outcome is not None and not outcome.completed
                    state.update_task(
                        task.id,
                        status="failed" if partial else "completed",
                        error="discovery partial: " + "; ".join(outcome.gaps)[:450] if partial else "",
                    )
                    if self._v3_enabled and not partial:
                        self._track_broad_pass_coverage(
                            task_id=task.id,
                            reviewer=task.reviewer,
                            task_files=task.files,
                            findings=accepted_task_findings,
                        )
                    self._events.emit(
                        "reviewer.partial" if partial else "reviewer.completed",
                        {"reviewer": task.reviewer, "findings_count": len(accepted_task_findings)},
                    )
                    if self._db:
                        await self._db.insert_metric(
                            run_id,
                            task.reviewer,
                            findings_count=len(accepted_task_findings),
                            duration_ms=int((time.monotonic() - t_start) * 1000),
                            status="failed" if partial else "completed",
                        )
                except Exception as e:
                    await self._update_task_checkpointed(
                        state,
                        run_id,
                        task.id,
                        status="failed",
                        error=str(e),
                    )
                    self._events.emit("reviewer.failed", {"reviewer": task.reviewer, "error": str(e)})
                    if self._db:
                        await self._db.insert_metric(
                            run_id,
                            task.reviewer,
                            duration_ms=int((time.monotonic() - t_start) * 1000),
                            status="failed",
                            error=str(e),
                        )

            for round_no in range(max_rounds):
                pending = state.list_tasks(status="pending")
                if pending:
                    # Recovered exact task identities run before re-planning.
                    # This avoids creating a duplicate all-files task when only
                    # one chunk of a multi-chunk reviewer failed.
                    self._events.emit(
                        "reviewer.checkpoints_resumed",
                        {"round": round_no, "task_ids": [task.id for task in pending]},
                    )
                else:
                    self._events.emit("planner.started", {"round": round_no})
                    notes = state.consume_notes()  # #3: feed prior-round hints to the planner
                    planner_succeeded = True
                    try:
                        proposed = await self._planner.plan(state, notes=notes)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        # Phase 0 findings remain actionable when the planner model or
                        # provider is unavailable. Continue through verification and
                        # commenting instead of failing the whole review.
                        logger.error("Planner failed in round %d: %s", round_no, e, exc_info=True)
                        self._events.emit("planner.failed", {"round": round_no, "error": str(e)})
                        planner_errors.append(f"round {round_no}: {e}")
                        planner_succeeded = False
                        proposed = []
                    # Slice oversized correctness tasks before they enter
                    # StateStore/Scheduler so each chunk fits the reviewer
                    # prompt's 36k-char diff budget.
                    proposed = _split_oversized_correctness_tasks(
                        proposed,
                        state.file_diffs or {},
                        max_files=4 if self._discovery_config.enabled else _SLICE_MAX_FILES,
                        relation_aware=self._discovery_config.enabled,
                    )
                    if planner_succeeded:
                        round_id, task_hash = await self._add_planner_round_checkpointed(
                            state,
                            run_id,
                            proposed,
                        )
                        self._events.emit(
                            "planner.completed",
                            {
                                "round": round_no,
                                "round_id": round_id,
                                "task_count": len(proposed),
                                "task_hash": task_hash,
                            },
                        )
                    pending = state.list_tasks(status="pending")
                if not pending:
                    break  # planner proposed nothing new → converged

                # Loop detection (rescue → stall) before dispatch
                runnable = []
                for task in pending:
                    sig = LoopDetector.make_signature(task.reviewer, task.files)
                    loop_result = loop_detector.check(sig)
                    if loop_result == "stall":
                        await self._update_task_checkpointed(
                            state,
                            run_id,
                            task.id,
                            status="failed",
                            error="loop_stalled",
                        )
                        self._events.emit("reviewer.stalled", {"task_id": task.id, "signature": sig})
                    elif loop_result == "rescue":
                        await self._update_task_checkpointed(
                            state,
                            run_id,
                            task.id,
                            status="failed",
                            error="rescue_drain",
                        )
                        self._events.emit("reviewer.rescued", {"task_id": task.id})
                        # #3: hint the Planner that this reviewer/file combo is looping
                        state.add_note(
                            Note(
                                from_agent="loop_detector",
                                type="rescue_hint",
                                content=f"Reviewer {task.reviewer} 在相同文件上重复，已排空；请改派其他维度或停止。",
                            )
                        )
                    else:
                        await self._update_task_checkpointed(state, run_id, task.id, status="claimed")
                        runnable.append(task)

                if runnable:
                    await scheduler.dispatch(runnable, _run_one)  # #4: priority + concurrency

                if any(t.error.startswith("discovery partial:") for t in state.list_tasks(status="failed")):
                    break  # Keep this task/pass identity; no fresh-budget re-plan.

                if loop_detector.is_stalled:
                    self._events.emit("planner.stalled", {"round": round_no})
                    break
                # Re-plan only when fresh hints (notes) exist; otherwise converged.
                if not state.notes:
                    break

            # Phase 2.5: spend one bounded call only on high-risk changed
            # symbols that the broad first pass did not cover. Its output still
            # passes through every normal verifier/calibration gate below.
            if self._coverage_gap_enabled and not self._discovery_config.enabled:
                await self._run_coverage_gap_pass(state, run_id, phase0_keys)

            # V3: mark unresolved broad-pass cells as ABSTAINED, then run targeted closure
            if self._v3_enabled:
                self._v3_mark_unresolved_cells()
                if not self._discovery_config.enabled:
                    await self._v3_run_targeted_closure(state, run_id, phase0_keys)

            if self._discovery_config.enabled:
                publication_gate_stats, publication_dedup_stats = await self._run_v51_evidence_pipeline(state, run_id)
            else:
                # Phase 3: Verifier (#5, pure-logic de-dupe/merge) → Dynamic Calibration.
                raw_candidates = state.list_findings(status="candidate")
                unsupported_redirects = unsupported_python_open_redirect_findings(raw_candidates, state.diff_summary)
                unsupported_redirect_ids = {finding.id for finding in unsupported_redirects}
                for finding in unsupported_redirects:
                    state.update_finding(
                        finding.id,
                        status="false_positive",
                        verified_by="diff-evidence",
                        verify_reason="The enclosing Python function contains no redirect response API.",
                    )
                raw_candidates = [finding for finding in raw_candidates if finding.id not in unsupported_redirect_ids]
                reanchored = [
                    *reanchor_accessibility_findings(raw_candidates, state.diff_summary),
                    *reanchor_security_detector_duplicates(raw_candidates, state.diff_summary),
                    *reanchor_quality_detector_duplicates(raw_candidates, state.diff_summary),
                ]
                for finding in reanchored:
                    state.update_finding(finding.id, line=finding.line, category=finding.category)
                if reanchored:
                    self._events.emit("anchors.repaired", {"count": len(reanchored)})
                if unsupported_redirects:
                    self._events.emit("anchors.rejected", {"count": len(unsupported_redirects)})
                candidates, dropped_ids = self._verifier.verify(raw_candidates)
                for fid in dropped_ids:
                    state.update_finding(
                        fid, status="false_positive", verified_by="verifier", verify_reason="重复/低置信，已合并"
                    )
                if dropped_ids:
                    self._events.emit("verifier.completed", {"kept": len(candidates), "merged": len(dropped_ids)})
                self._audit_finding_stage(state, "verifier")

                # Remove generic "missing tests/docs" advice before the escalation
                # split.  This deterministic evidence gate avoids spending an
                # agentic tool loop on findings that cannot become actionable.
                candidates, actionability_rejected = apply_actionability_gate(candidates, state.diff_summary)
                for finding in actionability_rejected:
                    state.update_finding(
                        finding.id,
                        status="false_positive",
                        verified_by=finding.verified_by,
                        verify_reason=finding.verify_reason,
                    )
                if actionability_rejected:
                    self._events.emit(
                        "actionability.completed",
                        {"kept": len(candidates), "filtered": len(actionability_rejected)},
                    )

                # Apply zero-token static proofs before fuzzy findings reach escalation.
                # Escalation and calibration are exclusive paths, so leaving this gate
                # inside the calibrator lets provably-safe findings bypass it.
                candidates, code_evidence_rejected = apply_code_evidence_gate(
                    candidates,
                    state.diff_summary,
                )
                for finding in code_evidence_rejected:
                    state.update_finding(
                        finding.id,
                        status="false_positive",
                        verified_by=finding.verified_by,
                        verify_reason=finding.verify_reason,
                    )
                if code_evidence_rejected:
                    self._events.emit(
                        "code_evidence.completed",
                        {"kept": len(candidates), "filtered": len(code_evidence_rejected)},
                    )

                # Phase 2.6: collapse duplicate descriptions before any expensive
                # evidence or calibration calls.
                candidates = self._apply_root_cause_clustering(candidates, state)

                # V3: Evidence verification (after deterministic gates, before escalation/calibration)
                if self._v3_enabled and self._v3_evidence_mode != "off":
                    candidates = await self._run_v3_evidence_verification(candidates, state, run_id)

                # Phase 3.5/4: split candidates — trace/uncertain findings → Escalation
                # (agentic verify, verdict is FINAL); the rest → Dynamic Calibration. Mutually
                # exclusive, so a finding is judged once and escalation verdicts are never
                # overwritten by the calibrator's security auto-confirm.
                esc_set: list[Finding] = []
                calib_set: list[Finding] = []
                if candidates and self._escalation_enabled:
                    if self._escalation_reviewer is None:
                        esc_llm = self._escalation_llm_raw
                        if self._db:
                            esc_llm = TrackedChatLLM(inner=esc_llm, ctx=self._token_ctx, agent_name="escalation")
                        self._escalation_reviewer = EscalationReviewer(
                            llm=esc_llm,
                            gateway=self._gateway,
                            max_steps=self._escalation_max_steps,
                            max_tokens=self._escalation_max_tokens,
                            confidence_min=self._escalation_confidence_min,
                            confidence_max=self._escalation_confidence_max,
                            event_bus=self._events,
                        )
                    for f in candidates:
                        bucket = (
                            esc_set
                            if _should_escalate_finding(
                                f, self._escalation_confidence_min, self._escalation_confidence_max
                            )
                            else calib_set
                        )
                        bucket.append(f)
                else:
                    calib_set = list(candidates)

                if esc_set:
                    self._events.emit("escalation.started", {"candidate_count": len(esc_set)})
                    escalated = await self._escalation_reviewer.escalate_batch(esc_set, state)
                    for f in escalated:
                        if f.status in ("confirmed", "false_positive"):
                            state.update_finding(
                                f.id, status=f.status, verified_by=f.verified_by, verify_reason=f.verify_reason
                            )
                    self._events.emit(
                        "escalation.completed",
                        {
                            "confirmed": len([f for f in escalated if f.status == "confirmed"]),
                            "filtered": len([f for f in escalated if f.status == "false_positive"]),
                        },
                    )

                if calib_set:
                    self._events.emit("calibration.started", {"candidate_count": len(calib_set)})
                    wiki_pages = state.impact_manifest.get("wiki_pages", [])
                    calibration_context = (
                        render_impact_manifest(
                            {
                                "version": state.impact_manifest.get("version", 1),
                                "files": [],
                                "references": [],
                                "historical_graph": [],
                                "risk_signals": [],
                                "wiki_pages": wiki_pages,
                                "coverage_gap": state.impact_manifest.get("coverage_gap", {}),
                            },
                            max_chars=3_000,
                        )
                        if wiki_pages
                        else ""
                    )
                    calibrated = await self._calibrator.calibrate(
                        calib_set,
                        state.diff_summary,
                        context_evidence=calibration_context,
                    )
                    for f in calibrated:
                        if f.status == "confirmed":
                            state.update_finding(
                                f.id, status="confirmed", verified_by=f.verified_by, verify_reason=f.verify_reason
                            )
                        elif f.status == "false_positive":
                            state.update_finding(
                                f.id, status="false_positive", verified_by=f.verified_by, verify_reason=f.verify_reason
                            )
                    confirmed_count = len([f for f in calibrated if f.status == "confirmed"])
                    filtered_count = len([f for f in calibrated if f.status == "false_positive"])
                    self._events.emit(
                        "calibration.completed",
                        {"confirmed": confirmed_count, "filtered": filtered_count},
                    )

                # Phase 3.5: Cross-PR Analysis
                if self._cross_pr:
                    # A retry rehydrates already-delivered Phase-0 findings as
                    # ``reported``. They still need to seed graph provenance under
                    # the run that is about to complete, but must not be commented
                    # a second time.
                    confirmed_findings = [
                        *state.list_findings(status="confirmed"),
                        *state.list_findings(status="reported"),
                    ]
                    self._events.emit("cross_pr.started")
                    try:
                        cross_findings = await self._cross_pr.analyze(
                            run_id=run_id,
                            state=state,
                            existing_findings=confirmed_findings,
                        )
                        existing_cross_keys = {finding_identity(finding) for finding in state.list_findings()}
                        accepted_cross_findings = []
                        for f in cross_findings:
                            key = finding_identity(f)
                            if key in existing_cross_keys:
                                continue
                            state.add_finding(f)
                            existing_cross_keys.add(key)
                            accepted_cross_findings.append(f)
                        if accepted_cross_findings:
                            self._events.emit(
                                "cross_pr.completed",
                                {
                                    "cross_pr_findings": len(accepted_cross_findings),
                                },
                            )
                            logger.info(f"Cross-PR: found {len(accepted_cross_findings)} cross-PR issues")
                        else:
                            self._events.emit("cross_pr.completed", {"cross_pr_findings": 0})
                    except Exception as e:
                        logger.error(f"Cross-PR analysis failed: {e}")
                        self._events.emit("cross_pr.failed", {"error": str(e)})

                # Run the same zero-token root-cause pass over the much smaller
                # confirmed set.  Some model variants only converge onto a common
                # causal description during calibration; removing those duplicates
                # here also avoids repeated Publication Gate calls.
                confirmed_for_publication = state.list_findings(status="confirmed")
                self._audit_finding_stage(state, "calibration-and-escalation")
                if confirmed_for_publication:
                    self._apply_root_cause_clustering(
                        confirmed_for_publication,
                        state,
                        phase="pre-publication",
                    )

                # Publication Policy is independent of the Publication Gate.
                # Pre-filter (invalid coordinates, generic advice, root-cause
                # dedup) and post-budget (top-N sort + overflow) run whenever
                # the policy itself is enabled, regardless of whether the
                # expensive LLM gate runs.  This lets operators deploy the
                # policy alone for shadow replay validation.
                if self._publication_policy.enabled:
                    # Stage 1 — model-agnostic pre-filter.  Trims invalid
                    # coordinates, generic advice and cross-reviewer duplicates
                    # from the confirmed set so the expensive Publication Gate
                    # runs over fewer, higher-quality candidates.
                    self._run_publication_policy_pre(state)
                publication_gate_stats: TriageStats | None = None
                if self._publication_gate_enabled:
                    publication_gate_stats = await self._run_publication_gate(state)
                if self._publication_policy.enabled:
                    # Stage 2 — final sort + budget.  Applies a deterministic
                    # ranking + ``max_comments`` cap plus a bounded
                    # ``high_risk_overflow`` for detector-backed error findings.
                    self._run_publication_policy_post(state)

                publication_dedup_stats = self._apply_publication_global_dedup(
                    state,
                    phase="normal-publication",
                )
                self._audit_finding_stage(state, "publication")

            # Persist all findings to DB
            if self._db:
                for f in state.findings.values():
                    await self._db.insert_finding(run_id, f.to_dict())
                # A completed task becomes resumable only after all of its
                # outputs are durable.  If the process dies before this flush,
                # its latest checkpoint remains claimed and will be retried.
                await self._flush_task_checkpoints(state, run_id)

            # Phase 4: Comment
            confirmed = state.list_findings(status="confirmed")
            comment_result = CommentDeliveryResult()
            publication_blocked = bool(publication_gate_stats and publication_gate_stats.retryable)
            if confirmed and publication_blocked:
                self._events.emit(
                    "commenter.partial",
                    {
                        "finding_count": len(confirmed),
                        "reason": "publishing independently verified findings while provider failures remain retryable",
                    },
                )
                comment_result = await self._post_comments(confirmed, state)
                self._events.emit("commenter.completed", comment_result.to_dict())
            elif confirmed:
                self._events.emit("commenter.started", {"finding_count": len(confirmed)})
                comment_result = await self._post_comments(confirmed, state)
                self._events.emit("commenter.completed", comment_result.to_dict())

            failed_tasks = state.list_tasks(status="failed")
            failed_task_ids = {task.id for task in failed_tasks}
            durable_incomplete_task_ids: set[str] = set()
            if self._db and (not resumed or task_recovery.checkpoint_version >= 2):
                durable_incomplete_task_ids = {
                    str(checkpoint["task_id"])
                    for checkpoint in await self._db.get_task_checkpoints(run_id)
                    if checkpoint["status"] != "completed"
                }
            failed_task_ids.update(durable_incomplete_task_ids)
            summary = {
                "total_findings": len(state.findings),
                "confirmed": len(state.list_findings(status="confirmed")) + len(state.list_findings(status="reported")),
                "false_positives": len(state.list_findings(status="false_positive")),
                "tasks_completed": len(state.list_tasks(status="completed")),
                "tasks_failed": len(failed_task_ids),
                "comment_delivery": comment_result.to_dict(),
                "publication_global_dedup": publication_dedup_stats,
            }
            if self._discovery_config.enabled:
                summary["duplicates"] = len(state.list_findings(status="duplicate"))
                summary["withheld"] = len(state.list_findings(status="withheld"))
                summary["candidate_pipeline"] = {
                    "policy": CANDIDATE_POLICY,
                    "outcomes": {
                        outcome: sum(f.assessment.get("outcome") == outcome for f in state.findings.values())
                        for outcome in ("confirmed", "refuted", "needs_evidence", "error", "duplicate", "withheld")
                    },
                }
                summary["discovery"] = {
                    "strategy": DISCOVERY_STRATEGY,
                    "tasks": len(discovery_outcomes),
                    "partial_tasks": sum(not result.completed for result in discovery_outcomes.values()),
                    "requests": sum(result.requests for result in discovery_outcomes.values()),
                    "known_tokens": sum(result.known_tokens for result in discovery_outcomes.values()),
                    "unknown_usage_responses": sum(
                        result.unknown_usage_responses for result in discovery_outcomes.values()
                    ),
                    "gaps": {task_id: result.gaps for task_id, result in discovery_outcomes.items() if result.gaps},
                }

            # V3: add coverage summary
            if self._v3_enabled:
                v3_cov = self._build_v3_coverage_summary()
                if v3_cov:
                    summary["v3_coverage"] = v3_cov
                if self._v3_evidence_summary:
                    summary["v3_evidence"] = self._v3_evidence_summary
            if publication_gate_stats is not None:
                summary["publication_gate"] = publication_gate_stats.public_summary()
            publication_errors = (
                tuple(publication_gate_stats.errors)
                if publication_gate_stats is not None and publication_gate_stats.retryable
                else ()
            )
            publication_failures = (
                max(
                    publication_gate_stats.provider_errors,
                    publication_gate_stats.triage_failed,
                    len(publication_errors),
                    int(publication_gate_stats.retryable),
                )
                if publication_gate_stats is not None
                else 0
            )
            delivery_errors = (
                tuple(comment_result.errors or ("Transient comment delivery failure",))
                if comment_result.retryable
                else ()
            )
            health = RunHealth.build(
                tasks_failed=summary["tasks_failed"],
                planner_errors=tuple(planner_errors),
                publication_failures=publication_failures,
                publication_errors=publication_errors,
                publication_retryable=bool(publication_gate_stats and publication_gate_stats.retryable),
                delivery_failures=comment_result.transient_failures,
                delivery_errors=delivery_errors,
                delivery_retryable=comment_result.retryable,
                protocol_version=2 if self._discovery_config.enabled else 1,
                investigation_failures=(
                    sum(f.assessment.get("outcome") in {"needs_evidence", "error"} for f in state.findings.values())
                    if self._discovery_config.enabled
                    else 0
                ),
            )

            # Failed tasks, Planner/provider outages, and transient delivery
            # errors all leave this same run resumable. Rehydration preserves
            # reported findings, so a retry does not post them twice.
            return await self._finalize_run(
                run_id=run_id,
                state=state,
                summary=summary,
                health=health,
                publication=publication_gate_stats,
                delivery=comment_result,
                coverage_available=self._v3_enabled and self._v3_ledger is not None,
                failure_prefix="Review incomplete and retryable: ",
            )

        except asyncio.CancelledError:
            if self._db:
                await self._db.fail_run(run_id, "review task cancelled")
            raise
        except _RunFinalizationError:
            # _finalize_run already attempted a reliable failed fallback and
            # emitted the sole terminal-failure event for this exit path.
            raise
        except Exception as e:
            if self._db:
                await self._db.fail_run(run_id, str(e))
            raise

    def _audit_finding_stage(self, state: StateStore, phase: str) -> None:
        """Observe candidate dispositions without changing the review state."""
        self._events.emit(
            "finding.pipeline_snapshot",
            {
                "phase": phase,
                "findings": [
                    {
                        "finding_id": finding.id,
                        "status": finding.status,
                        "verified_by": finding.verified_by,
                        "reason": finding.verify_reason,
                    }
                    for finding in state.list_findings()
                ],
            },
        )

    async def _run_v51_evidence_pipeline(self, state: StateStore, run_id: str) -> tuple[TriageStats, dict]:
        """One evidence-bearing independent decision, then publication policy.

        The legacy verifier/calibrator/escalation/triage stack remains frozen
        for baseline comparison. It cannot silently replace this contract.
        """
        stats = TriageStats()
        started = time.monotonic()
        eligible = []
        for finding in state.list_findings():
            if finding.status not in {"candidate", "confirmed", "reported"}:
                continue
            if not finding.evidence:
                finding.evidence = packet_for(finding, state, origin="detector-or-legacy-reviewer")
            try:
                check_packet(finding, state)
            except ValueError as error:
                if finding.status == "reported":
                    raise ValueError("reported candidate evidence is no longer valid") from error
                finding.status = "candidate"
                finding.verified_by = CANDIDATE_POLICY
                finding.verify_reason = str(error)
                finding.assessment = decision_for(finding, "error", "handoff", str(error))
                state.update_finding(finding.id, **{k: v for k, v in finding.to_dict().items() if k != "id"})
                continue
            eligible.append(finding)
        kept, duplicates = consolidate_candidates(eligible, state)
        for finding in [*kept, *duplicates]:
            if finding.status != "reported":
                state.update_finding(finding.id, **{k: v for k, v in finding.to_dict().items() if k != "id"})
        candidates = [f for f in kept if f.status != "reported"]
        stats.dedup_input = len(eligible)
        stats.dedup_collapsed = len(duplicates)
        stats.dedup_output = len(candidates)
        # Actionability is a publication policy, not a disproof of the claim.
        candidates, withheld = apply_actionability_gate(candidates, state.diff_summary)
        for finding in withheld:
            finding.status = "withheld"
            finding.assessment = decision_for(finding, "withheld", "actionability", finding.verify_reason)
        candidates, refuted = apply_code_evidence_gate(candidates, state.diff_summary)
        for finding in refuted:
            finding.assessment = decision_for(finding, "refuted", "deterministic-code-proof", finding.verify_reason)
        for finding in [*withheld, *refuted]:
            state.update_finding(finding.id, **{k: v for k, v in finding.to_dict().items() if k != "id"})
        # Make the handoff durable before the first independent model request.
        if self._db:
            for finding in state.findings.values():
                await self._db.insert_finding(run_id, finding.to_dict())
        gate_llm = self._publication_gate_llm_raw
        if self._db:
            gate_llm = TrackedChatLLM(inner=gate_llm, ctx=self._token_ctx, agent_name="publication_gate")
        verifier = CandidateVerifier(
            gate_llm,
            self._gateway,
            self._discovery_config,
            db=self._db,
            run_id=run_id,
            events=self._events,
        )
        self._events.emit("candidate_pipeline.started", {"policy": CANDIDATE_POLICY, "candidates": len(candidates)})
        results = await verifier.verify_batch(candidates, state, concurrency=min(3, self._publication_gate_concurrency))
        stats.agentic_attempted = len(results)
        for finding in results:
            outcome = finding.assessment["outcome"]
            stats.agentic_confirmed += int(outcome == "confirmed")
            stats.agentic_filtered += int(outcome == "refuted")
            stats.agentic_inconclusive += int(outcome in {"needs_evidence", "error"})
            stats.agentic_withheld += int(outcome == "withheld")
            stats.provider_errors += int(outcome == "error")
            if outcome == "error":
                stats.errors.append(f"Independent verification paused for {finding.id}; explicit recovery required.")
            state.update_finding(finding.id, **{k: v for k, v in finding.to_dict().items() if k != "id"})
            if self._db:
                await self._db.insert_finding(run_id, finding.to_dict())
        if self._publication_policy.enabled:
            self._run_publication_policy_post(state)
        self._audit_finding_stage(state, "v51-evidence-verification")
        stats.duration_ms = int((time.monotonic() - started) * 1000)
        dedup = {
            "reported_input": sum(f.status == "reported" for f in eligible),
            "pending_input": len(eligible),
            "collapsed": len(duplicates),
            "pending_output": len(state.list_findings(status="confirmed")),
        }
        self._events.emit("candidate_pipeline.completed", {"policy": CANDIDATE_POLICY, **stats.to_dict()})
        return stats, dedup

    def _apply_root_cause_clustering(
        self,
        candidates: list[Finding],
        state: StateStore,
        *,
        phase: str = "pre-evidence",
    ) -> list[Finding]:
        """Apply the pure root-cause layer and fail open on any defect."""

        try:
            result = cluster_root_causes(
                candidates,
                state.diff_summary,
                file_diffs=state.file_diffs or {},
                extended_families=getattr(self, "_root_cause_extended_families", True),
            )
        except Exception as exc:
            logger.warning("Root-cause clustering failed; passing candidates through: %s", exc, exc_info=True)
            self._events.emit(
                "root_cause_cluster.failed",
                {"error": str(exc)[:200], "input": len(candidates), "phase": phase},
            )
            return candidates

        representative_by_id = dict(result.absorbed_to_representative)
        family_by_id = {
            member_id: cluster.causal_family for cluster in result.clusters for member_id in cluster.member_ids
        }
        publication_evidence = state.impact_manifest.setdefault("publication_evidence", {})
        consensus_ids = set(publication_evidence.get("consensus_ids", []))
        cluster_evidence = list(publication_evidence.get("root_cause_clusters", []))
        for cluster in result.clusters:
            reviewer_roles = {
                role.strip().lower().replace("-", "_")
                for reviewer in cluster.reviewers
                for role in str(reviewer or "").split(",")
                if role.strip()
            }
            if len(reviewer_roles) >= 2:
                consensus_ids.add(cluster.representative_id)
            cluster_evidence.append(
                {
                    "representative_id": cluster.representative_id,
                    "member_ids": list(cluster.member_ids),
                    "reviewers": sorted(reviewer_roles),
                    "causal_family": cluster.causal_family,
                }
            )
        publication_evidence["consensus_ids"] = sorted(consensus_ids)
        publication_evidence["root_cause_clusters"] = cluster_evidence[-500:]
        for absorbed in result.absorbed:
            representative_id = representative_by_id[absorbed.id]
            state.update_finding(
                absorbed.id,
                status="false_positive",
                verified_by="root-cause-cluster",
                verify_reason=(
                    f"Merged into root-cause representative {representative_id} (family={family_by_id[absorbed.id]})."
                ),
            )
        self._events.emit(
            "root_cause_cluster.completed",
            {**result.stats, "phase": phase, "absorbed_to_representative": representative_by_id},
        )
        return list(result.kept)

    def _apply_publication_global_dedup(
        self,
        state: StateStore,
        *,
        phase: str,
    ) -> dict[str, int]:
        """Retire final duplicates across pending and already reported findings.

        Reported findings are immutable representatives. This closes the
        publication-only resume gap where a provider-retry candidate could
        repeat a comment posted before the interruption.
        """

        reported = state.list_findings(status="reported")
        pending = state.list_findings(status="confirmed")
        stats = {
            "reported_input": len(reported),
            "pending_input": len(pending),
            "collapsed": 0,
            "pending_output": len(pending),
        }
        if not pending:
            self._events.emit("publication_global_dedup.completed", {**stats, "phase": phase})
            return stats

        reported_ids = {finding.id for finding in reported}
        pending_ids = {finding.id for finding in pending}
        try:
            result = cluster_root_causes(
                [*reported, *pending],
                state.diff_summary,
                file_diffs=state.file_diffs or {},
                extended_families=getattr(self, "_root_cause_extended_families", True),
                preferred_representative_ids=reported_ids,
            )
        except Exception as exc:
            logger.warning(
                "Publication global dedup failed; passing pending findings through: %s",
                exc,
                exc_info=True,
            )
            self._events.emit(
                "publication_global_dedup.failed",
                {"error": str(exc)[:200], **stats, "phase": phase},
            )
            return stats

        representative_by_id = dict(result.absorbed_to_representative)
        for absorbed in result.absorbed:
            if absorbed.id not in pending_ids:
                continue
            representative_id = representative_by_id[absorbed.id]
            state.update_finding(
                absorbed.id,
                status="false_positive",
                verified_by="publication-global-dedup",
                verify_reason=f"Duplicate of publication representative {representative_id}.",
            )
            stats["collapsed"] += 1
        stats["pending_output"] = len(state.list_findings(status="confirmed"))
        self._events.emit(
            "publication_global_dedup.completed",
            {**stats, "phase": phase, "absorbed_to_representative": representative_by_id},
        )
        return stats

    @staticmethod
    def _dedup_key(finding: Finding) -> tuple[str, int, str] | None:
        """Stable root-cause key for the gate-input dedup.

        Same ``(file, line, category)`` means the same defect, regardless of
        which reviewer or closure subround surfaced it.  Findings without a
        usable file or line are returned as ``None`` to opt out of dedup —
        the orchestrator keeps them as-is so they still reach the gate.
        """

        path = (finding.file or "").strip()
        if not path or finding.line <= 0:
            return None
        category = (finding.category or "").strip().lower().replace("_", "-")
        return path, int(finding.line), category

    def _dedup_by_root_cause(
        self,
        candidates: list[Finding],
    ) -> tuple[list[Finding], list[Finding], _DedupStats]:
        """Collapse findings with the same root cause before triage / gate.

        Returns ``(kept, absorbed, stats)``.  Callers must transition every
        absorbed finding out of ``confirmed`` before publication; otherwise a
        duplicate omitted from the gate would bypass verification and still
        be posted.  When the feature flag is disabled the candidates are
        returned untouched and the absorbed list is empty.
        """

        stats = _DedupStats()
        if not candidates or not self._publication_gate_dedup:
            return list(candidates), [], stats

        buckets: dict[tuple[str, int, str], Finding] = {}
        order: list[tuple[str, int, str]] = []
        absorbed: list[Finding] = []
        for finding in candidates:
            key = self._dedup_key(finding)
            if key is None:
                # Keep unkeyed findings in their original order.
                synthetic_key = ("__unkeyed__", len(order), "")
                order.append(synthetic_key)
                buckets[synthetic_key] = finding
                continue
            if key not in buckets:
                buckets[key] = finding
                order.append(key)
                continue
            existing = buckets[key]
            # Prefer the higher-confidence representative.  The demoted
            # finding is the one absorbed; the higher-confidence one stays
            # as the bucket head.  Ties keep the first encountered.
            if finding.confidence > existing.confidence + 1e-9:
                absorbed.append(existing)
                buckets[key] = finding
                order.remove(key)
                order.append(key)
            else:
                absorbed.append(finding)

        stats.collapsed = len(absorbed)
        stats.buckets = len({k for k in order if k[0] != "__unkeyed__"})
        return [buckets[key] for key in order], absorbed, stats

    def _run_publication_policy_pre(self, state: StateStore) -> None:
        """Apply the Stage-1 publication policy before the LLM gate runs."""
        if not self._publication_policy.enabled:
            return
        confirmed = state.list_findings(status="confirmed")
        if not confirmed:
            return
        mode = self._publication_policy.mode
        self._events.emit(
            "publication_policy.pre.started",
            {"mode": mode, "candidate_count": len(confirmed)},
        )
        decision = self._publication_policy.pre_filter(confirmed, state)
        self._apply_policy_decision(state, decision, phase="pre")
        self._events.emit(
            "publication_policy.pre.completed",
            {**decision.metrics, "phase": "pre", "mode": mode},
        )

    def _run_publication_policy_post(self, state: StateStore) -> None:
        """Apply the Stage-2 budget after the LLM gate has run."""
        if not self._publication_policy.enabled:
            return
        confirmed = state.list_findings(status="confirmed")
        if not confirmed:
            return
        mode = self._publication_policy.mode
        self._events.emit(
            "publication_policy.post.started",
            {"mode": mode, "candidate_count": len(confirmed)},
        )
        decision = self._publication_policy.post_finalize(confirmed, state)
        self._apply_policy_decision(state, decision, phase="post")
        self._events.emit(
            "publication_policy.post.completed",
            {**decision.metrics, "phase": "post", "mode": mode},
        )

    def _apply_policy_decision(
        self,
        state: StateStore,
        decision: PolicyDecision,
        *,
        phase: str,
    ) -> None:
        """Mark dropped findings false_positive in enforce mode.

        ``off`` and ``shadow`` modes never mutate state.  This keeps the
        reported / retry semantics untouched: status="reported" never enters
        the policy input set, and findings already past the gate whose
        policy verdict is shadow/off continue past untouched.
        """
        mode = self._publication_policy.mode
        if mode != "enforce":
            return
        for finding in decision.dropped:
            if finding.status == "reported":
                continue
            try:
                reason = format_verify_reason(decision, finding)
                if self._discovery_config.enabled:
                    state.update_finding(
                        finding.id,
                        status="withheld",
                        verified_by="publication-policy",
                        verify_reason=reason,
                        assessment=decision_for(finding, "withheld", "publication-policy", reason),
                    )
                    continue
                state.update_finding(
                    finding.id,
                    status="false_positive",
                    verified_by="publication-policy",
                    verify_reason=reason,
                )
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning(
                    "publication-policy %s phase could not mark %s as false_positive: %s",
                    phase,
                    finding.id,
                    exc,
                )

    async def _resume_publication_only(
        self,
        state: StateStore,
        run_id: str,
        retry_ids: set[str],
    ) -> dict[str, Any]:
        """Retry only provider-failed publication candidates.

        Reviewer, calibration and successful gate work is immutable for the
        same PR head.  Re-running those stages changes the candidate set and
        can double the token bill, so a publication-provider failure resumes
        directly from the persisted finding checkpoint.
        """

        self._events.emit(
            "publication_gate.resumed",
            {"run_id": run_id, "retry_count": len(retry_ids), "finding_ids": sorted(retry_ids)},
        )
        for finding_id in retry_ids:
            state.update_finding(finding_id, status="confirmed")

        stats = await self._run_publication_gate(state, candidate_ids=retry_ids)
        if self._publication_policy.enabled:
            self._run_publication_policy_post(state)
        publication_dedup_stats = self._apply_publication_global_dedup(
            state,
            phase="publication-only-resume",
        )

        if self._db:
            for finding in state.findings.values():
                await self._db.insert_finding(run_id, finding.to_dict())

        confirmed = state.list_findings(status="confirmed")
        comment_result = CommentDeliveryResult()
        if confirmed:
            self._events.emit("commenter.resumed", {"finding_count": len(confirmed)})
            comment_result = await self._post_comments(confirmed, state)
            self._events.emit("commenter.completed", comment_result.to_dict())

        summary: dict[str, Any] = {
            "total_findings": len(state.findings),
            "confirmed": len(state.list_findings(status="confirmed")) + len(state.list_findings(status="reported")),
            "false_positives": len(state.list_findings(status="false_positive")),
            "tasks_completed": len(state.list_tasks(status="completed")),
            "tasks_failed": len(state.list_tasks(status="failed")),
            "comment_delivery": comment_result.to_dict(),
            "publication_gate": stats.public_summary(),
            "publication_global_dedup": publication_dedup_stats,
            "resume": {
                "mode": "publication-only",
                "retried_findings": len(retry_ids),
            },
        }
        publication_errors = tuple(stats.errors) if stats.retryable else ()
        delivery_errors = (
            tuple(comment_result.errors or ("Transient comment delivery failure",)) if comment_result.retryable else ()
        )
        health = RunHealth.build(
            tasks_failed=summary["tasks_failed"],
            publication_failures=max(
                stats.provider_errors,
                stats.triage_failed,
                len(publication_errors),
                int(stats.retryable),
            ),
            publication_errors=publication_errors,
            publication_retryable=stats.retryable,
            delivery_failures=comment_result.transient_failures,
            delivery_errors=delivery_errors,
            delivery_retryable=comment_result.retryable,
        )
        # Publication-only recovery has no rehydrated V3 ledger checkpoint, so
        # coverage is explicitly unavailable instead of borrowing singleton
        # state from another run.
        return await self._finalize_run(
            run_id=run_id,
            state=state,
            summary=summary,
            health=health,
            publication=stats,
            delivery=comment_result,
            coverage_available=False,
            failure_prefix="Publication retry incomplete: ",
            resume_mode="publication-only",
        )

    async def _run_publication_gate(
        self,
        state: StateStore,
        *,
        candidate_ids: set[str] | None = None,
    ) -> TriageStats:
        """Independently verify every not-yet-reported finding before publication."""

        started = time.monotonic()
        stats = TriageStats()
        candidates = state.list_findings(status="confirmed")
        if candidate_ids is not None:
            candidates = [finding for finding in candidates if finding.id in candidate_ids]
        if not candidates:
            payload = (
                stats.to_dict()
                if self._publication_triage_config.enabled
                else {"attempted": 0, "confirmed": 0, "filtered": 0, "inconclusive": 0}
            )
            self._events.emit("publication_gate.completed", payload)
            return stats

        # Phase 2 (perf/gate-dedup-20260729): collapse same-root-cause findings
        # before triage / gate.  See ``_dedup_by_root_cause`` for the key.
        # Multiple reviewers + closure subrounds routinely flag the same
        # (file, line, category) defect; without this pass each downstream
        # LLM call is duplicated per duplicate.  Toggle off via env var
        # ``REVIEWFORGE_PUBLICATION_GATE_DEDUP=0`` if a regression appears.
        original_candidate_count = len(candidates)
        candidates, absorbed, dedup_stats = self._dedup_by_root_cause(candidates)
        stats.dedup_input = original_candidate_count
        stats.dedup_collapsed = dedup_stats.collapsed
        stats.dedup_output = len(candidates)
        for duplicate in absorbed:
            state.update_finding(
                duplicate.id,
                status="false_positive",
                verified_by="publication-gate-dedup",
                verify_reason="与同文件、同代码行、同问题类别的更高置信候选重复，已在发布门前合并。",
            )
        if dedup_stats.collapsed:
            logger.info(
                "publication-gate dedup: %d -> %d candidates (collapsed %d)",
                original_candidate_count,
                len(candidates),
                dedup_stats.collapsed,
            )
            self._events.emit(
                "publication_gate.dedup",
                {
                    "input_count": original_candidate_count,
                    "collapsed": dedup_stats.collapsed,
                    "output_count": len(candidates),
                    "enabled": self._publication_gate_dedup,
                },
            )

        protected: list[Finding] = []
        prioritized_verification: list[Finding] = []
        needs_verification: list[Finding] = []
        protected_keys: dict[tuple[str, str], str] = {}
        for finding in candidates:
            protection = protect_publication_finding(finding, state)
            if protection.protected:
                evidence_key = (
                    (finding.file or "").strip(),
                    protection.dedup_key,
                )
                representative_id = protected_keys.get(evidence_key) if protection.dedup_key else None
                if representative_id:
                    state.update_finding(
                        finding.id,
                        status="false_positive",
                        verified_by="publication-evidence-duplicate",
                        verify_reason=(
                            f"Same changed-source proof as publication-evidence representative {representative_id}."
                        ),
                    )
                    stats.evidence_collapsed += 1
                    stats.dedup_collapsed += 1
                    stats.dedup_output = max(0, stats.dedup_output - 1)
                    continue
                state.update_finding(
                    finding.id,
                    verified_by=(
                        finding.verified_by
                        if (finding.verified_by or "").strip().lower() in {"detector", "detector-auto"}
                        else "publication-evidence"
                    ),
                    verify_reason=protection.reason,
                )
                protected_finding = state.get_finding(finding.id)
                protected.append(protected_finding)
                if protection.dedup_key:
                    protected_keys[evidence_key] = finding.id
            else:
                if protection.priority:
                    prioritized_verification.append(finding)
                else:
                    needs_verification.append(finding)
        stats.evidence_bypassed = len(protected)
        stats.consensus_routed = len(prioritized_verification)
        if protected:
            self._events.emit(
                "publication_gate.evidence_bypassed",
                {
                    "count": len(protected),
                    "collapsed": stats.evidence_collapsed,
                    "finding_ids": [finding.id for finding in protected],
                },
            )
        if prioritized_verification:
            self._events.emit(
                "publication_gate.consensus_routed",
                {
                    "count": len(prioritized_verification),
                    "finding_ids": [finding.id for finding in prioritized_verification],
                },
            )

        if self._publication_triage_config.enabled:
            # Consensus is useful routing evidence, not source proof.  Send
            # these findings straight to the tool-using gate: a cheaper
            # model-only triage must neither publish nor discard them.
            candidates = needs_verification
            triage_llm = self._publication_gate_llm_raw
            if self._db:
                triage_llm = TrackedChatLLM(
                    inner=triage_llm,
                    ctx=self._token_ctx,
                    agent_name="publication_triage",
                )
            triage = PublicationTriage(
                triage_llm,
                config=self._publication_triage_config,
                event_bus=self._events,
                gateway=self._gateway,
            )
            verdicts, triage_stats = await triage.classify(candidates, state)
            triage_stats.dedup_input = stats.dedup_input
            triage_stats.dedup_collapsed = stats.dedup_collapsed
            triage_stats.dedup_output = stats.dedup_output
            triage_stats.evidence_bypassed = stats.evidence_bypassed
            triage_stats.evidence_collapsed = stats.evidence_collapsed
            triage_stats.consensus_routed = stats.consensus_routed
            stats = triage_stats
            needs_tool: list[Finding] = list(prioritized_verification)
            for finding in candidates:
                verdict = verdicts[finding.id]
                if verdict.verdict == VERDICT_CONFIRMED:
                    state.update_finding(
                        finding.id,
                        verified_by=TRIAGE_TAG_CONFIRMED,
                        verify_reason=verdict.reason,
                    )
                elif verdict.verdict == VERDICT_FALSE_POSITIVE:
                    state.update_finding(
                        finding.id,
                        status="false_positive",
                        verified_by=TRIAGE_TAG_FILTERED,
                        verify_reason=verdict.reason,
                    )
                else:
                    state.update_finding(
                        finding.id,
                        verified_by=TRIAGE_TAG_NEEDS_TOOL,
                        verify_reason=verdict.reason,
                    )
                    needs_tool.append(state.get_finding(finding.id))
            candidates = needs_tool
        else:
            candidates = prioritized_verification + needs_verification

        stats.agentic_attempted = len(candidates)
        if not candidates:
            stats.duration_ms = int((time.monotonic() - started) * 1000)
            self._events.emit("publication_gate.completed", stats.to_dict())
            return stats
        if candidates and self._publication_gate_reviewer is None:
            # Always dial the publication_gate role LLM, never the generic
            # reviewer_llm — operators configure a strong model here on
            # purpose.  Falls back to the orchestrator-provided
            # ``publication_gate_llm`` which the runtime manager sources
            # from the role override (or the global config).
            gate_llm = self._publication_gate_llm_raw
            if self._db:
                gate_llm = TrackedChatLLM(
                    inner=gate_llm,
                    ctx=self._token_ctx,
                    agent_name="publication_gate",
                )
            self._publication_gate_reviewer = PublicationGateReviewer(
                llm=gate_llm,
                gateway=self._gateway,
                max_steps=self._publication_gate_max_steps,
                max_tokens=self._publication_gate_max_tokens,
                event_bus=self._events,
            )

        self._events.emit(
            "publication_gate.started",
            {"candidate_count": len(candidates)},
        )
        verdicts = await self._publication_gate_reviewer.escalate_batch(
            candidates,
            state,
            concurrency=self._publication_gate_concurrency,
        )
        counts = {"confirmed": 0, "filtered": 0, "inconclusive": 0}
        for finding in verdicts:
            if finding.status == "confirmed":
                counts["confirmed"] += 1
                stats.agentic_confirmed += 1
            elif finding.status == "false_positive":
                counts["filtered"] += 1
                stats.agentic_filtered += 1
                if finding.verified_by == "publication-gate-ungrounded":
                    stats.agentic_ungrounded += 1
            else:
                counts["inconclusive"] += 1
                stats.agentic_inconclusive += 1
                if finding.verified_by == "publication-gate-provider-error":
                    stats.provider_errors += 1
                    stats.retryable = True
                    stats.errors.append(f"Publication gate provider failed for finding {finding.id}.")
            state.update_finding(
                finding.id,
                status=finding.status,
                verified_by=finding.verified_by,
                verify_reason=finding.verify_reason,
                confidence=finding.confidence,
            )
        stats.duration_ms = int((time.monotonic() - started) * 1000)
        event_data: dict[str, Any] = {
            "attempted": len(candidates),
            **counts,
        }
        if self._publication_triage_config.enabled:
            event_data = {**stats.to_dict(), **event_data}
        self._events.emit(
            "publication_gate.completed",
            event_data,
        )
        return stats

    async def _run_coverage_gap_pass(
        self,
        state: StateStore,
        run_id: str,
        phase0_keys: set[tuple[Any, ...]],
    ) -> None:
        """Run one evidence-constrained correctness pass when coverage warrants it."""

        if any(task.reviewer == "coverage_gap_reviewer" and task.status == "completed" for task in state.list_tasks()):
            self._events.emit("coverage_gap.skipped", {"reason": "already completed in resumed run"})
            return

        cards = build_evidence_cards(
            state.impact_manifest,
            state.list_findings(),
            min_risk_score=self._coverage_gap_min_risk_score,
            max_cards=self._coverage_gap_max_cards,
        )
        state.impact_manifest["coverage_gap"] = {
            "version": 1,
            "selected": len(cards),
            "cards": [card.to_dict() for card in cards],
        }
        self._events.emit(
            "coverage_gap.analyzed",
            {
                "selected": len(cards),
                "min_risk_score": self._coverage_gap_min_risk_score,
                "max_cards": self._coverage_gap_max_cards,
            },
        )
        if not cards:
            return

        files = list(dict.fromkeys(card.file for card in cards))
        task_id = self._stable_specialized_task_id("coverage_gap", *sorted(set(files)))
        if self._db:
            durable = {
                checkpoint["task_id"]: checkpoint for checkpoint in await self._db.get_task_checkpoints(run_id)
            }.get(task_id)
            if durable is not None and durable["status"] == "completed":
                self._events.emit(
                    "coverage_gap.skipped",
                    {"reason": "durable completed checkpoint", "task_id": task_id},
                )
                return
        task = ReviewTask(
            id=task_id,
            reviewer="coverage_gap_reviewer",
            files=files,
            rationale="selective high-risk uncovered-symbol correctness pass",
            status="claimed",
        )
        await self._add_task_checkpointed(state, run_id, task)
        reviewer = self._create_reviewer(
            "correctness_reviewer",
            model_agent_name="coverage_gap_reviewer",
            force_agentic=False,
        )
        if reviewer is None:
            await self._update_task_checkpointed(
                state,
                run_id,
                task.id,
                status="failed",
                error="correctness reviewer unavailable",
            )
            self._events.emit("coverage_gap.failed", {"error": "correctness reviewer unavailable"})
            return

        lang = self._detect_task_language(task)
        fw = self._detect_task_framework(task)
        self._attach_skill(reviewer, lang, fw)
        reviewer._target_language = lang or ""
        reviewer._target_framework = fw or ""
        reviewer._review_focus = (
            "This is a selective coverage-gap pass. Inspect only the symbols in "
            "coverage_gap.cards. A coverage gap is not itself a defect. Report only a "
            "concrete, observable correctness or security failure supported by the diff "
            "and Evidence Card. Anchor every finding to one of the card's added_lines. "
            "Do not report missing tests, documentation, style, speculative hardening, "
            "or generic advice. Return an empty findings array when evidence is insufficient."
        )

        started = time.monotonic()
        self._events.emit("coverage_gap.started", {"cards": len(cards), "files": files})
        try:
            findings = await reviewer.execute(task, state)
            accepted, rejected = filter_gap_findings(
                findings,
                cards,
                min_confidence=self._coverage_gap_min_confidence,
            )
            existing_keys = {finding_identity(finding) for finding in state.list_findings()}
            added = 0
            for finding in accepted:
                key = finding_identity(finding)
                if key in phase0_keys or key in existing_keys:
                    continue
                state.add_finding(finding)
                existing_keys.add(key)
                added += 1
            state.update_task(task.id, status="completed")
            duration_ms = int((time.monotonic() - started) * 1000)
            self._events.emit(
                "coverage_gap.completed",
                {
                    "cards": len(cards),
                    "accepted": added,
                    "rejected": len(rejected) + len(accepted) - added,
                    "duration_ms": duration_ms,
                },
            )
            if self._db:
                await self._db.insert_metric(
                    run_id,
                    "coverage_gap_reviewer",
                    findings_count=added,
                    duration_ms=duration_ms,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._update_task_checkpointed(
                state,
                run_id,
                task.id,
                status="failed",
                error=str(exc),
            )
            self._events.emit("coverage_gap.failed", {"error": str(exc)})
            if self._db:
                await self._db.insert_metric(
                    run_id,
                    "coverage_gap_reviewer",
                    duration_ms=int((time.monotonic() - started) * 1000),
                    status="failed",
                    error=str(exc),
                )

    # ── V3 integration helpers ─────────────────────────────────────────────

    async def _v3_compile_and_build_ledger(self, state: StateStore) -> None:
        """Compile SemanticChangeSet and build CoverageLedger from state."""
        self._v3_task_dimensions.clear()
        self._v3_closure_task_ids.clear()
        self._v3_closure_finding_ids.clear()
        try:
            cs = compile_semantic_changeset(state)
            self._v3_change_set = cs

            cs_dict = cs.to_dict()
            self._v3_ledger = CoverageLedger.from_change_set(cs_dict)

            # Store bounded summaries in impact_manifest (avoid exploding prompts)
            unit_summaries = [
                {
                    "id": u.id,
                    "path": u.path,
                    "symbol": u.symbol,
                    "start_line": u.start_line,
                    "end_line": u.end_line,
                    "risk_score": u.risk_score,
                    "risk_reasons": list(u.risk_reasons),
                }
                for u in cs.units
            ]
            state.impact_manifest["v3"] = {
                "semantic": {
                    "repo": cs.repo,
                    "pr_number": cs.pr_number,
                    "head_sha": cs.head_sha,
                    "unit_count": len(cs.units),
                    "unresolved_count": len(cs.unresolved_files),
                    "units": unit_summaries,
                },
                "coverage_summary": self._v3_ledger.completion_summary(),
            }

            self._events.emit(
                "v3.semantic.compiled",
                {
                    "repo": cs.repo,
                    "pr_number": cs.pr_number,
                    "unit_count": len(cs.units),
                    "unresolved_files": len(cs.unresolved_files),
                },
            )
            self._events.emit(
                "v3.coverage.created",
                {
                    "cell_count": len(self._v3_ledger.cells),
                    "mandatory_total": self._v3_ledger.completion_summary()["mandatory_total"],
                },
            )
        except Exception as exc:
            logger.warning("V3 semantic compilation failed: %s", exc, exc_info=True)
            self._v3_change_set = None
            self._v3_ledger = None
            self._events.emit("v3.semantic.failed", {"error": str(exc)})

    def _track_broad_pass_coverage(
        self,
        task_id: str,
        reviewer: str,
        task_files: list[str],
        findings: list[Finding],
    ) -> None:
        """Track which coverage cells were addressed by a broad-pass reviewer task."""
        if not self._v3_ledger or not self._v3_change_set:
            return

        dimensions = self._reviewer_dimensions(reviewer)
        self._v3_task_dimensions[task_id] = dimensions

        task_files_set = set(task_files)

        for dim_name in dimensions:
            try:
                dim = CoverageDimension(dim_name)
            except ValueError:
                continue
            cells = self._v3_ledger.cells_by_dimension(dim)
            for cell in cells:
                if cell.status != CoverageStatus.PENDING:
                    continue
                if cell.path not in task_files_set:
                    continue
                unit = self._find_unit_by_id(cell.unit_id)
                # Check if any finding is unit-specific
                has_unit_specific = False
                for f in findings:
                    if self._finding_matches_unit(f, unit):
                        has_unit_specific = True
                        break
                if has_unit_specific:
                    # Find the matching finding to record
                    for f in findings:
                        if self._finding_matches_unit(f, unit):
                            try:
                                cell.transition(CoverageStatus.ASSIGNED, task_id=task_id)
                                cell.transition(CoverageStatus.COVERED, terminal_reason=f"finding:{f.id}")
                                cell.add_finding(f.id)
                            except (ValueError, KeyError):
                                pass
                            break
                else:
                    # No unit-specific finding — mark as ABSTAINED
                    try:
                        cell.transition(CoverageStatus.ASSIGNED, task_id=task_id)
                        cell.transition(
                            CoverageStatus.ABSTAINED,
                            terminal_reason="broad pass produced no unit-specific finding for this cell",
                        )
                    except (ValueError, KeyError):
                        pass

    def _v3_mark_unresolved_cells(self) -> None:
        """Mark broad-pass cells that were not resolved as ABSTAINED."""
        if not self._v3_ledger:
            return
        for cell in self._v3_ledger.cells:
            if cell.status == CoverageStatus.PENDING:
                if cell.assigned_task_ids:
                    try:
                        cell.transition(CoverageStatus.ASSIGNED, task_id=cell.assigned_task_ids[-1])
                        cell.transition(
                            CoverageStatus.ABSTAINED,
                            terminal_reason="broad pass produced no unit-specific finding for this cell",
                        )
                    except (ValueError, KeyError):
                        pass

    async def _v3_run_targeted_closure(
        self,
        state: StateStore,
        run_id: str,
        phase0_keys: set[tuple[Any, ...]],
    ) -> None:
        """Run bounded targeted coverage closure for unresolved mandatory cells."""
        if not self._v3_ledger or not self._v3_change_set:
            return

        self._events.emit("v3.coverage.started", {"cell_count": len(self._v3_ledger.cells)})

        # Select cells: unresolved mandatory, prioritized by risk
        selected = self._select_closure_cells(
            state,
            state.list_findings(),
            self._v3_ledger,
        )
        if not selected:
            self._events.emit(
                "v3.coverage.completed",
                {"total_cells": len(self._v3_ledger.cells), "selected": 0, "closure_findings": 0},
            )
            return

        existing_keys = {finding_identity(f) for f in state.list_findings()}
        scheduler = Scheduler(concurrency=4)
        durable_checkpoints = (
            {checkpoint["task_id"]: checkpoint for checkpoint in await self._db.get_task_checkpoints(run_id)}
            if self._db
            else {}
        )

        # Run one attempt per eligible cell in each wave. Reviewer calls are
        # independent and expensive, so they may overlap; all shared-state
        # integration stays below, in the stable ``selected`` order.
        for _wave in range(self._v3_coverage_max_attempts):
            wave_cells = [
                cell
                for cell in selected
                if cell.status in (CoverageStatus.PENDING, CoverageStatus.ABSTAINED, CoverageStatus.FAILED)
                and len(cell.assigned_task_ids) < self._v3_coverage_max_attempts
            ]
            if not wave_cells:
                break

            wave_items: list[tuple[CoverageCell, Any, ReviewTask, Any]] = []
            item_by_task_id: dict[str, tuple[CoverageCell, Any, ReviewTask, Any]] = {}
            execution_results: dict[str, tuple[list[Finding] | None, Exception | None, int]] = {}

            for cell in wave_cells:
                unit = self._find_unit_by_id(cell.unit_id)
                dim = cell.dimension.value
                reviewer = self._dimension_reviewer(dim)
                task_id = self._stable_specialized_task_id(
                    "v3_closure",
                    cell.unit_id,
                    dim,
                    str(_wave),
                )
                focus = self._build_review_focus(
                    path=cell.path,
                    symbol=getattr(unit, "symbol", "") if unit else "",
                    start_line=getattr(unit, "start_line", 0) if unit else 0,
                    end_line=getattr(unit, "end_line", 0) if unit else 0,
                    dimension=dim,
                    risk_reasons=getattr(unit, "risk_reasons", []) if unit else [],
                    is_retry=bool(cell.assigned_task_ids),
                )

                task = ReviewTask(
                    id=task_id,
                    reviewer=reviewer,
                    files=[cell.path],
                    rationale=f"v3 targeted closure: {dim} for {cell.unit_id}",
                    status="claimed",
                )
                durable = durable_checkpoints.get(task_id)
                if durable is not None and durable["status"] == "completed":
                    task.status = "completed"
                    state.add_task(task)
                    self._v3_closure_task_ids.add(task.id)
                    cell.transition(CoverageStatus.ASSIGNED, task_id=task.id)
                    matching = [
                        finding for finding in state.list_findings() if self._finding_matches_unit(finding, unit)
                    ]
                    if matching:
                        cell.transition(
                            CoverageStatus.COVERED,
                            terminal_reason=f"restored finding:{matching[0].id}",
                        )
                        cell.add_finding(matching[0].id)
                    else:
                        cell.transition(
                            CoverageStatus.ABSTAINED,
                            terminal_reason="restored completed closure produced no unit-specific finding",
                        )
                    self._events.emit(
                        "v3.coverage.cell_restored",
                        {
                            "unit_id": cell.unit_id,
                            "dimension": dim,
                            "task_id": task.id,
                            "findings": len(matching),
                        },
                    )
                    continue
                await self._add_task_checkpointed(state, run_id, task)
                self._v3_closure_task_ids.add(task.id)

                try:
                    cell.transition(CoverageStatus.ASSIGNED, task_id=task.id)
                except ValueError:
                    await self._update_task_checkpointed(
                        state,
                        run_id,
                        task.id,
                        status="failed",
                        error="invalid cell state",
                    )
                    self._events.emit(
                        "v3.coverage.cell_failed",
                        {"unit_id": cell.unit_id, "dimension": dim, "error": "invalid cell state"},
                    )
                    continue

                reviewer_obj = self._create_reviewer(reviewer)
                if not reviewer_obj:
                    error = f"unknown reviewer: {reviewer}"
                    await self._update_task_checkpointed(
                        state,
                        run_id,
                        task.id,
                        status="failed",
                        error=error,
                    )
                    try:
                        cell.transition(CoverageStatus.FAILED, terminal_reason=error)
                    except ValueError:
                        pass
                    self._events.emit(
                        "v3.coverage.cell_failed",
                        {"unit_id": cell.unit_id, "dimension": dim, "error": error},
                    )
                    continue

                lang = self._detect_task_language(task)
                fw = self._detect_task_framework(task)
                self._attach_skill(reviewer_obj, lang, fw)
                reviewer_obj._target_language = lang or ""
                reviewer_obj._target_framework = fw or ""
                reviewer_obj._review_focus = focus

                item = (cell, unit, task, reviewer_obj)
                wave_items.append(item)
                item_by_task_id[task.id] = item

            async def _execute_closure_task(task: ReviewTask) -> None:
                reviewer_obj = item_by_task_id[task.id][3]
                started = time.monotonic()
                try:
                    findings = await reviewer_obj.execute(task, state)
                    execution_results[task.id] = (
                        findings,
                        None,
                        int((time.monotonic() - started) * 1000),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    execution_results[task.id] = (
                        None,
                        exc,
                        int((time.monotonic() - started) * 1000),
                    )

            await scheduler.dispatch([item[2] for item in wave_items], _execute_closure_task)

            # Deterministic commit barrier: execution completion order cannot
            # affect finding de-duplication, state insertion, or emitted events.
            for cell, unit, task, _reviewer_obj in wave_items:
                findings, error, duration_ms = execution_results.get(
                    task.id,
                    (None, RuntimeError("closure worker produced no result"), 0),
                )
                dim = cell.dimension.value
                reviewer = task.reviewer
                if error is not None:
                    await self._update_task_checkpointed(
                        state,
                        run_id,
                        task.id,
                        status="failed",
                        error=str(error),
                    )
                    try:
                        cell.transition(CoverageStatus.FAILED, terminal_reason=str(error)[:200])
                    except ValueError:
                        pass
                    self._events.emit(
                        "v3.coverage.cell_failed",
                        {"unit_id": cell.unit_id, "dimension": dim, "error": str(error)},
                    )
                    if self._db:
                        await self._db.insert_metric(
                            run_id,
                            f"v3_closure_{reviewer}",
                            duration_ms=duration_ms,
                            status="failed",
                            error=str(error)[:200],
                        )
                    continue

                accepted_task_findings: list[Finding] = []
                for finding in findings or []:
                    key = finding_identity(finding)
                    if key in phase0_keys or key in existing_keys:
                        continue
                    state.add_finding(finding)
                    existing_keys.add(key)
                    accepted_task_findings.append(finding)
                    self._v3_closure_finding_ids.add(finding.id)
                state.update_task(task.id, status="completed")

                matching_findings = [
                    finding for finding in accepted_task_findings if self._finding_matches_unit(finding, unit)
                ]
                if matching_findings:
                    finding = matching_findings[0]
                    cell.transition(
                        CoverageStatus.COVERED,
                        terminal_reason=f"closure finding:{finding.id}",
                    )
                    cell.add_finding(finding.id)
                else:
                    cell.transition(
                        CoverageStatus.ABSTAINED,
                        terminal_reason="targeted closure produced no unit-specific finding",
                    )

                self._events.emit(
                    "v3.coverage.cell_reviewed",
                    {
                        "unit_id": cell.unit_id,
                        "dimension": dim,
                        "attempt": len(cell.assigned_task_ids),
                        "findings": len(accepted_task_findings),
                        "unit_specific_findings": len(matching_findings),
                        "duration_ms": duration_ms,
                    },
                )
                if self._db:
                    await self._db.insert_metric(
                        run_id,
                        f"v3_closure_{reviewer}",
                        findings_count=len(accepted_task_findings),
                        duration_ms=duration_ms,
                    )

        self._events.emit(
            "v3.coverage.completed",
            {
                "total_cells": len(self._v3_ledger.cells),
                "selected": len(selected),
                "closure_findings": len(self._v3_closure_finding_ids),
            },
        )

    def _select_closure_cells(
        self,
        state: StateStore,
        findings: list[Finding],
        ledger: CoverageLedger,
    ) -> list[CoverageCell]:
        """Select unresolved cells for targeted closure, respecting risk and attempt limits."""
        # Use assigned_task_ids count (number of dispatches) rather than
        # raw attempts (which increments on both ASSIGNED and FAILED).
        unresolved = [
            c
            for c in ledger.cells
            if c.status == CoverageStatus.PENDING
            or (
                c.status in (CoverageStatus.ABSTAINED, CoverageStatus.FAILED)
                and len(c.assigned_task_ids) < self._v3_coverage_max_attempts
            )
        ]
        unresolved.sort(key=lambda c: (not c.mandatory, -c.risk, c.path, c.line, c.dimension.value))

        # Normal selection: above risk threshold (mandatory status does not
        # bypass the risk gate — only the zero-candidate fallback does).
        selected = [c for c in unresolved if c.risk >= self._v3_coverage_min_risk_score][
            : self._v3_coverage_max_cells_per_round
        ]

        # Zero-candidate fallback: if the PR has zero candidate findings,
        # include correctness cells regardless of risk.
        if not findings and not selected:
            correctness_unresolved = [c for c in unresolved if c.dimension == CoverageDimension.CORRECTNESS]
            selected = correctness_unresolved[: self._v3_coverage_max_cells_per_round]

        return selected

    def _build_v3_coverage_summary(self) -> dict[str, Any]:
        """Build bounded v3_coverage summary for the run result."""
        if not self._v3_ledger:
            return {}
        cs = self._v3_ledger.completion_summary()
        return {
            "units": len(self._v3_change_set.units) if self._v3_change_set else 0,
            "cells": cs["total"],
            "mandatory_total": cs["mandatory_total"],
            "mandatory_success": cs["mandatory_success"],
            "abstained": cs["by_status"].get("abstained", 0),
            "failed": cs["by_status"].get("failed", 0),
            "attempts": sum(len(c.assigned_task_ids) for c in self._v3_ledger.cells),
            "selected": len(
                [
                    c
                    for c in self._v3_ledger.cells
                    if any(tid in self._v3_closure_task_ids for tid in c.assigned_task_ids)
                ]
            ),
            "closure_findings": len(self._v3_closure_finding_ids),
        }

    # ── V3 Evidence Verifier ──────────────────────────────────────────────────

    def _init_v3_evidence_verifier(self) -> EvidenceVerifier | None:
        """Lazy-init the EvidenceVerifier with three separate LLM wrappers.

        Prover, refuter, and arbiter are separately attributable, derived from
        calibrator_llm by default. When DB is available, each is wrapped with
        a distinct agent_name for token tracking.
        """
        if self._v3_evidence_verifier is not None:
            return self._v3_evidence_verifier

        if not self._v3_enabled or self._v3_evidence_mode == "off":
            return None

        base = self._calibrator_llm_raw
        if self._db:
            prover_llm = TrackedChatLLM(inner=base, ctx=self._token_ctx, agent_name="evidence_prover")
            refuter_llm = TrackedChatLLM(inner=base, ctx=self._token_ctx, agent_name="evidence_refuter")
            arbiter_llm = TrackedChatLLM(inner=base, ctx=self._token_ctx, agent_name="evidence_arbiter")
        else:
            prover_llm = base
            refuter_llm = base
            arbiter_llm = base

        self._v3_evidence_verifier = EvidenceVerifier(
            prover_model=prover_llm,
            refuter_model=refuter_llm,
            arbiter_model=arbiter_llm,
            max_candidates=self._v3_evidence_max_candidates,
        )
        return self._v3_evidence_verifier

    def _build_evidence_items(
        self,
        finding: Finding,
        state: StateStore,
    ) -> list[EvidenceItem]:
        """Build EvidenceItems from exact RIGHT-side diff lines for a finding.

        Only lines parsed by iter_right_lines where path matches finding.file,
        sha equals state.head_sha, and line equals finding.line are used.
        trigger and violated_contract are left empty to avoid activating the
        deterministic-confirm shortcut (an assertion is not proof).
        """
        patch = (state.file_diffs or {}).get(finding.file)
        if not patch:
            return []

        right_lines = iter_right_lines(patch)
        evidence: list[EvidenceItem] = []
        for line_no, content in right_lines:
            if line_no == finding.line:
                evidence.append(
                    EvidenceItem(
                        kind="supporting",
                        path=finding.file,
                        sha=state.head_sha,
                        line=line_no,
                        snippet=content[:500],
                        trigger="",
                        violated_contract="",
                    )
                )
        return evidence

    async def _run_v3_evidence_verification(
        self,
        candidates: list[Finding],
        state: StateStore,
        run_id: str,
    ) -> list[Finding]:
        """Run v3 evidence verification on candidates.

        Returns the list of candidates that should continue through the
        existing escalation/calibration path (i.e., not resolved by enforce mode).

        In shadow mode: records events/summary but does not mutate any finding.
        In enforce mode: CONFIRMED → confirmed, REJECTED → false_positive,
                         ABSTAIN/failure → continue through existing path.
        Respects v3_evidence_max_candidates cap.
        """
        verifier = self._init_v3_evidence_verifier()
        if verifier is None:
            return candidates

        mode = self._v3_evidence_mode
        if mode == "off":
            return candidates

        cap = self._v3_evidence_max_candidates
        capped = candidates[:cap]
        skipped = candidates[cap:]

        self._events.emit(
            "v3_evidence.started",
            {
                "mode": mode,
                "candidate_count": len(candidates),
                "capped": len(capped),
                "skipped": len(skipped),
            },
        )

        # Build evidence items and diff for each candidate
        evidence_map: dict[str, list[EvidenceItem]] = {}
        for f in capped:
            evidence_map[f.id] = self._build_evidence_items(f, state)

        # Use the full PR diff (existing truncation handled by verifier)
        full_diff = "\n\n".join(f"### {path}\n{patch}" for path, patch in (state.file_diffs or {}).items())

        # A batch-level operational failure must never suppress candidates or
        # fail the surrounding review.
        try:
            capsules = await verifier.verify_batch(
                capped,
                evidence_map,
                full_diff,
                expected_head_sha=state.head_sha,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("V3 evidence batch failed: %s", exc, exc_info=True)
            summary = {
                "mode": mode,
                "attempted": 0,
                "confirmed": 0,
                "rejected": 0,
                "abstained": 0,
                "failed": len(capped),
                "capped": len(skipped),
                "skipped": len(skipped),
            }
            self._events.emit("v3_evidence.failed", {**summary, "error": str(exc)[:200]})
            self._events.emit("v3_evidence.completed", summary)
            self._v3_evidence_summary = summary
            return list(candidates)

        # Track summary
        attempted = len(capsules)
        confirmed = 0
        rejected = 0
        abstained = 0
        failed = 0

        resolved_ids: set[str] = set()

        for finding, capsule in zip(capped, capsules):
            verdict = capsule.final_verdict

            operational_failure = capsule.has_failure or bool(capsule.retry_metadata)
            if operational_failure:
                failed += 1
            elif verdict == EvidenceVerdict.CONFIRMED:
                confirmed += 1
            elif verdict == EvidenceVerdict.REJECTED:
                rejected += 1
            else:
                abstained += 1

            # Emit per-capsule event (bounded, no full prompts/diffs)
            self._events.emit(
                "v3_evidence.capsule",
                {
                    "finding_id": finding.id,
                    "verdict": verdict.value,
                    "confidence": round(capsule.confidence, 3),
                    "has_failure": operational_failure,
                    "evidence_count": len(capsule.evidence),
                },
            )

            if mode == "shadow":
                # Shadow: never mutate, all candidates pass through
                continue
            elif mode == "enforce":
                if verdict == EvidenceVerdict.CONFIRMED and not operational_failure:
                    state.update_finding(
                        finding.id,
                        status="confirmed",
                        verified_by="v3-evidence",
                        verify_reason=capsule.rationale[:500],
                        confidence=capsule.confidence,
                    )
                    resolved_ids.add(finding.id)
                    # Do NOT add to passthrough — removed from escalation/calibration
                elif verdict == EvidenceVerdict.REJECTED and not operational_failure:
                    state.update_finding(
                        finding.id,
                        status="false_positive",
                        verified_by="v3-evidence",
                        verify_reason=capsule.rationale[:500],
                        confidence=max(0.0, 1.0 - capsule.confidence),
                    )
                    resolved_ids.add(finding.id)
                    # Do NOT add to passthrough — removed from escalation/calibration
                else:
                    # ABSTAIN or failure → continue through existing path
                    pass

        # Emit summary event
        summary = {
            "mode": mode,
            "attempted": attempted,
            "confirmed": confirmed,
            "rejected": rejected,
            "abstained": abstained,
            "failed": failed,
            "capped": len(skipped),
            "skipped": len(skipped),
        }
        self._events.emit("v3_evidence.completed", summary)

        # Store summary for run result
        self._v3_evidence_summary = summary

        return [finding for finding in candidates if finding.id not in resolved_ids]

    @staticmethod
    def _reviewer_dimensions(reviewer: str) -> list[str]:
        """Map a reviewer name to the coverage dimensions it addresses."""
        definition = REVIEWER_CATALOG.get(reviewer)
        return list(definition.broad_dimensions) if definition is not None else []

    @staticmethod
    def _dimension_reviewer(dimension: str) -> str:
        """Map a coverage dimension to its reviewer."""
        return REVIEWER_CATALOG.reviewer_for_closure_dimension(dimension)

    @staticmethod
    def _finding_matches_unit(finding: Finding, unit: SemanticUnit | None) -> bool:
        """Check if a finding is unit-specific (same file, line within range)."""
        if unit is None:
            return False
        if finding.file != unit.path:
            return False
        if finding.line <= 0:
            return False
        if unit.start_line > 0 and unit.end_line > 0:
            return unit.start_line <= finding.line <= unit.end_line
        return True

    def _find_unit_by_id(self, unit_id: str) -> SemanticUnit | None:
        """Look up a SemanticUnit by ID from the current change set."""
        if not self._v3_change_set:
            return None
        for u in self._v3_change_set.units:
            if u.id == unit_id:
                return u
        return None

    @staticmethod
    def _build_review_focus(
        *,
        path: str,
        symbol: str,
        start_line: int,
        end_line: int,
        dimension: str,
        risk_reasons: list[str],
        is_retry: bool,
    ) -> str:
        """Build concise review_focus text for a targeted closure task."""
        line_range = f"{start_line}-{end_line}" if start_line > 0 and end_line > 0 else "unknown"
        focus = (
            f"Targeted coverage closure. Focus on: "
            f"path={path}, symbol={symbol or '<file>'}, "
            f"lines={line_range}, dimension={dimension}."
        )
        if risk_reasons:
            focus += f" Risk reasons: {', '.join(risk_reasons)}."
        if is_retry:
            focus += (
                " This is an adversarial retry — the first attempt found no issue. Look harder for subtle problems."
            )
        return focus

    def _create_reviewer(
        self,
        name: str,
        *,
        model_agent_name: str | None = None,
        force_agentic: bool | None = None,
    ) -> BaseReviewer | None:
        """D6+W2: 按 reviewer 名字解析 LLM + agentic 标志。"""
        cls = REVIEWER_MAP.get(name) or self._extra_reviewers.get(name)
        if cls:
            # D6: 如果有 ModelRouter，按 agent 名字取对应 LLM
            route_name = model_agent_name or name
            if self._model_router:
                llm = self._model_router.get_llm(route_name)
                if self._db:
                    llm = TrackedChatLLM(inner=llm, ctx=self._token_ctx, agent_name=route_name)
            else:
                llm = self._reviewer_llm
            # W2/#1: 有显式 allowlist 时按成员判定，否则用默认（默认全部 reviewer 走工具循环）
            agentic = name in self._agentic_reviewers if self._agentic_reviewers else self._agentic_default
            if force_agentic is not None:
                agentic = force_agentic
            # Construct with the base (llm, registry, gateway) signature so custom plugins
            # (which only accept those three) work too; set per-run flags as attributes.
            reviewer = cls(llm, self._registry, self._gateway)
            reviewer._agentic = agentic
            reviewer._events = self._events
            # Keep custom plugin constructors on their historical three-arg
            # contract while still wiring output language into base prompts.
            reviewer._output_language = self._output_language
            if self._discovery_config.enabled and reviewer.reviewer_type == "correctness":
                from reviewforge.engine.contract_discovery import ContractDiscovery

                if self._model_router:
                    effective = self._model_router.effective(route_name)
                    reviewer._discovery_model = {name: effective[name] for name in ("model", "base_url")}
                reviewer._contract_discovery = ContractDiscovery(
                    reviewer, self._discovery_config, self._db, self._token_ctx.run_id
                )
            return reviewer
        return None

    @staticmethod
    def _has_agentic_context(task: ReviewTask, state: StateStore) -> bool:
        """Use the costly tool loop only when retrieval found evidence to inspect.

        Non-security reviewers retain their configured behavior. Security is the
        production allowlisted reviewer and needs cross-file/live-reference or
        historical graph evidence before an agentic investigation is useful.
        """
        if task.reviewer != "security_reviewer":
            return True
        manifest = state.impact_manifest or {}
        task_files = set(task.files or state.files_changed)
        sensitive_symbols = {
            (str(signal.get("file", "")), str(signal.get("symbol", "")))
            for signal in manifest.get("risk_signals", [])
            if signal.get("type") == "security-sensitive-symbol"
        }
        for signal in manifest.get("risk_signals", []):
            if signal.get("type") != "blast-radius":
                continue
            key = (str(signal.get("file", "")), str(signal.get("symbol", "")))
            if (
                int(signal.get("reference_count", 0)) >= 2
                and key in sensitive_symbols
                and (not key[0] or key[0] in task_files)
            ):
                return True
        for row in manifest.get("historical_graph", []):
            paths = {row.get("file"), row.get("source_file"), row.get("target_file")}
            if task_files.intersection(path for path in paths if path):
                return True
        return False

    def _attach_skill(
        self, reviewer: BaseReviewer, target_language: str | None = None, target_framework: str | None = None
    ) -> None:
        """渐进式 Skill 加载（Level 2）：按语言/框架选出最佳 SKILL.md 注入 reviewer。

        对于通用 skill（如 security_rules），如果知道目标语言，还会将对应的
        语言特定参考文件（如 rust_patterns.md）内联注入，确保 single-shot 模式
        下也能获得语言特定的漏洞模式。
        """
        # Config-type agents carry inline instructions as their skill body — don't clobber.
        if getattr(reviewer, "_skill_body", ""):
            return
        metas = self._skills_by_type.get(reviewer.reviewer_type, [])
        if not metas:
            return
        meta = self._resolve_skill(metas, target_language, target_framework)
        if not meta:
            return
        try:
            content = self._skill_loader.load(meta.name)
            body = content.body

            # For universal skills with language-specific references, inline the
            # matching reference so single-shot reviewers see language patterns.
            if target_language and meta.references:
                lang_ref_map = {
                    "python": "patterns.md",
                    "go": "go_patterns.md",
                    "java": "java_patterns.md",
                    "rust": "rust_patterns.md",
                    "ruby": "patterns.md",
                    "javascript": "frontend_patterns.md",
                    "typescript": "frontend_patterns.md",
                }
                ref_name = lang_ref_map.get(target_language)
                if ref_name and ref_name in meta.references:
                    try:
                        ref_body = self._skill_loader.read_ref(meta.name, ref_name)
                        body += (
                            f"\n\n## 语言特定安全规则 ({target_language})\n\n"
                            f"以下是针对 {target_language} 的详细安全检测模式：\n\n{ref_body}"
                        )
                        logger.debug(f"Inlined {ref_name} for {reviewer.name} ({target_language})")
                    except Exception:
                        pass

            reviewer._skill_body = body
            reviewer._skill_name = meta.name
            reviewer._skill_refs = list(meta.references or [])
            reviewer._skill_loader = self._skill_loader
        except Exception as e:
            logger.warning(f"Skill load failed for {meta.name}: {e}")

    async def _rehydrate(
        self,
        state: StateStore,
        run_id: str,
        *,
        checkpoint_version: int,
    ) -> _TaskRecovery:
        """Restore findings and stable task identities for a failed run.

        Pre-v2 runs intentionally restore no task completion from
        ``reviewer_metrics``.  Metrics are lossy when one reviewer owns several
        chunks, V3 prefixes the metric name, or a task fails before a metric is
        written.  Legacy runs therefore re-plan and can never take the
        publication-only shortcut.

        Specialized coverage tasks need phase-specific context that is not yet
        serialized.  Their incomplete identities still block publication-only
        recovery, but they are rerun by their owning phase rather than being
        disguised as restored coverage in StateStore.
        """
        state.ledger = await self._db.load_hypothesis_ledger(run_id)
        for fd in await self._db.get_findings(run_id=run_id, limit=10000):
            try:
                state.add_finding(
                    Finding(
                        id=fd["id"],
                        file=fd["file"],
                        line=fd["line"],
                        severity=fd["severity"],
                        category=fd["category"],
                        message=fd["message"],
                        suggestion=fd.get("suggestion", ""),
                        confidence=fd["confidence"],
                        reviewer=fd.get("reviewer", ""),
                        status=fd.get("status", "candidate"),
                        verified_by=fd.get("verified_by", ""),
                        verify_reason=fd.get("verify_reason", ""),
                        evidence=fd.get("evidence", {}),
                        assessment=fd.get("assessment", {}),
                    )
                )
            except Exception as e:
                logger.warning(f"resume: skip finding {fd.get('id')}: {e}")
        if checkpoint_version < 2:
            return _TaskRecovery(checkpoint_version=checkpoint_version)

        planner_rounds_complete = not any(
            int(task_round["sealed"]) != 1 for task_round in await self._db.get_task_rounds(run_id)
        )
        incomplete: set[str] = set()
        runnable: set[str] = set()
        for checkpoint in await self._db.get_task_checkpoints(run_id):
            task_id = str(checkpoint["task_id"])
            status = str(checkpoint["status"])
            task_kind = str(checkpoint.get("task_kind", "reviewer"))
            if status != "completed":
                incomplete.add(task_id)
            if task_kind != "reviewer":
                continue
            restored_status = "completed" if status == "completed" else "pending"
            state.add_task(
                ReviewTask(
                    id=task_id,
                    reviewer=str(checkpoint["reviewer_name"]),
                    files=list(checkpoint["files"]),
                    rationale=str(checkpoint.get("rationale", "")),
                    status=restored_status,
                )
            )
            if restored_status == "pending":
                runnable.add(task_id)
        return _TaskRecovery(
            checkpoint_version=checkpoint_version,
            incomplete_task_ids=frozenset(incomplete),
            runnable_task_ids=frozenset(runnable),
            planner_rounds_complete=planner_rounds_complete,
        )

    async def _post_comments(self, findings: list[Finding], state: StateStore) -> CommentDeliveryResult:
        """Post confirmed findings in serialized, bounded GitHub reviews.

        Coordinates are checked against the visible RIGHT side of the PR patch
        before making a write request. GitHub validation failures are then
        isolated by splitting the affected batch, so one rejected coordinate
        cannot discard otherwise valid comments. v5.1 requires an approval for
        the exact candidate revision and withholds permanent delivery failures;
        legacy retires them as false positives. Operational failures remain
        confirmed and make the containing run retryable.
        """

        if not findings:
            return CommentDeliveryResult()

        findings_by_id: dict[str, Finding] = {}
        for finding in findings:
            if finding.id not in findings_by_id and finding.status != "reported":
                findings_by_id[finding.id] = finding
        if not findings_by_id:
            return CommentDeliveryResult()

        reported_ids: set[str] = set()
        transient_ids: set[str] = set()
        permanent: dict[str, tuple[str, str]] = {}
        errors: list[str] = []

        def add_error(message: str) -> None:
            message = message[:1000]
            if message not in errors:
                errors.append(message)

        def mark_reported(finding: Finding) -> None:
            reported_ids.add(finding.id)
            transient_ids.discard(finding.id)
            permanent.pop(finding.id, None)

        def mark_transient(batch: list[tuple[Finding, dict[str, Any]]], message: str) -> None:
            add_error(message)
            for finding, _comment in batch:
                if finding.id not in reported_ids and finding.id not in permanent:
                    transient_ids.add(finding.id)

        def mark_permanent(finding: Finding, reason: str, verified_by: str) -> None:
            if finding.id in reported_ids:
                return
            transient_ids.discard(finding.id)
            permanent[finding.id] = (verified_by, reason[:500])

        async def finalize() -> CommentDeliveryResult:
            for finding_id in reported_ids:
                finding = findings_by_id[finding_id]
                state.update_finding(finding_id, status="reported")
                if self._db:
                    try:
                        await self._db.update_finding_status(finding_id, "reported", finding.verified_by)
                    except Exception as exc:
                        logger.error(
                            "Comment delivered but DB status update failed for %s: %s",
                            finding_id,
                            exc,
                        )

            for finding_id, (verified_by, reason) in permanent.items():
                status = "withheld" if self._discovery_config.enabled else "false_positive"
                updates = {"status": status, "verified_by": verified_by, "verify_reason": reason}
                if self._discovery_config.enabled:
                    updates["assessment"] = decision_for(findings_by_id[finding_id], "withheld", "delivery", reason)
                state.update_finding(finding_id, **updates)
                if self._db:
                    try:
                        if self._discovery_config.enabled:
                            await self._db.update_finding_status(
                                finding_id,
                                status,
                                verified_by,
                                verify_reason=reason,
                                assessment=state.get_finding(finding_id).assessment,
                            )
                        else:
                            await self._db.update_finding_status(finding_id, status, verified_by)
                    except Exception as exc:
                        logger.error(
                            "Permanent comment rejection recorded in memory but DB update failed for %s: %s",
                            finding_id,
                            exc,
                        )

            return CommentDeliveryResult(
                reported=len(reported_ids),
                permanent_rejections=len(permanent),
                transient_failures=len(transient_ids),
                errors=tuple(errors),
            )

        # Keep the identity map for final dispositions. Every operation that can
        # produce an external payload uses the same deduplicated eligible set;
        # neither the original input nor that map can restore a rejected item.
        eligible_findings = list(findings_by_id.values())
        if self._discovery_config.enabled:
            for finding in eligible_findings:
                try:
                    check_approval(finding, state)
                except ValueError as error:
                    mark_permanent(finding, str(error), "publication-binding")
            eligible_findings = [f for f in eligible_findings if f.id not in permanent]
            if not eligible_findings:
                return await finalize()

        try:
            await self._gateway.ensure_file_diffs(state)
        except Exception as exc:
            message = f"Unable to load PR patches for comment prevalidation: {exc}"
            logger.error(message)
            mark_transient(
                [(finding, {}) for finding in eligible_findings],
                message,
            )
            return await finalize()

        right_lines_by_file: dict[str, set[int]] = {}
        patch_errors: dict[str, str] = {}
        unique_files = {finding.file for finding in eligible_findings if finding.line > 0}
        for file_path in unique_files:
            patch = (state.file_diffs or {}).get(file_path)
            if patch is None:
                try:
                    patch = await self._gateway.invoke(
                        "read_diff",
                        {"file_path": file_path},
                        state,
                        agent_name="orchestrator",
                    )
                except Exception as exc:
                    patch_errors[file_path] = str(exc)
                    logger.warning(
                        "Comment prevalidation could not read %s: %s",
                        file_path,
                        exc,
                    )
                    continue
            if not (patch or "").strip():
                patch_errors[file_path] = "GitHub returned an empty patch"
                continue
            mapped_right_lines = iter_right_lines(patch)
            if not mapped_right_lines and "@@" not in patch:
                patch_errors[file_path] = "GitHub returned an unanchored or truncated patch"
                continue
            right_lines_by_file[file_path] = {line for line, _content in mapped_right_lines}

        pending: list[tuple[Finding, dict[str, Any]]] = []
        for finding in eligible_findings:
            if finding.line <= 0:
                logger.warning(
                    "Comment prevalidation rejected %s: invalid RIGHT line %d",
                    finding.id,
                    finding.line,
                )
                mark_permanent(
                    finding,
                    f"Invalid GitHub RIGHT-side line coordinate: {finding.line}",
                    "comment-coordinate-validator",
                )
                continue
            if finding.file in patch_errors:
                message = (
                    f"Unable to load patch for {finding.file} while delivering "
                    f"{finding.id}: {patch_errors[finding.file]}"
                )
                mark_transient([(finding, {})], message)
                continue
            if finding.line not in right_lines_by_file.get(finding.file, set()):
                logger.warning(
                    "Comment prevalidation rejected %s: %s:%d is not a visible RIGHT-side diff line",
                    finding.id,
                    finding.file,
                    finding.line,
                )
                mark_permanent(
                    finding,
                    f"{finding.file}:{finding.line} is not a visible RIGHT-side diff coordinate",
                    "comment-coordinate-validator",
                )
                continue
            pending.append(
                (
                    finding,
                    {
                        "file_path": finding.file,
                        "line": finding.line,
                        "body": self._format_comment(finding),
                    },
                )
            )

        async def deliver_batch(batch: list[tuple[Finding, dict[str, Any]]]) -> None:
            if not batch:
                return
            try:
                result = await self._gateway.invoke(
                    "post_review",
                    {"comments": [comment for _finding, comment in batch]},
                    state,
                    agent_name="orchestrator",
                )
            except Exception as exc:
                kind = str(getattr(exc, "kind", "unknown"))
                status_code = int(getattr(exc, "status_code", 0) or 0)
                response_body = str(getattr(exc, "response_body", ""))
                retryable = bool(getattr(exc, "retryable", False))
                error_text = str(exc)
                lowered = error_text.lower()
                if status_code == 0 and "422" in lowered:
                    status_code = 422
                if kind == "unknown":
                    if "spam" in lowered or "secondary rate limit" in lowered:
                        kind = "spam"
                        retryable = True
                    elif "rate limit" in lowered:
                        kind = "rate_limit"
                        retryable = True
                    elif status_code == 422:
                        kind = "validation"
                    elif any(marker in lowered for marker in ("network", "timeout", "connection")):
                        kind = "network"
                logger.error(
                    "GitHub review delivery failed (status=%d, kind=%s, comments=%d): %s; body=%s",
                    status_code,
                    kind,
                    len(batch),
                    exc,
                    response_body[:1000],
                )
                # A batch-level coordinate validation response does not identify
                # the offending entry. Bisect serially to salvage valid comments.
                is_validation = kind == "validation" or (
                    status_code == 422 and not retryable and kind not in {"spam", "rate_limit"}
                )
                if is_validation:
                    if len(batch) > 1:
                        midpoint = len(batch) // 2
                        await deliver_batch(batch[:midpoint])
                        await deliver_batch(batch[midpoint:])
                    else:
                        finding = batch[0][0]
                        mark_permanent(
                            finding,
                            f"GitHub permanently rejected the inline coordinate: {response_body or error_text}",
                            "github-comment-validation",
                        )
                else:
                    mark_transient(
                        batch,
                        f"GitHub comment delivery transient failure (status={status_code}, kind={kind}): {error_text}",
                    )
                return

            if not isinstance(result, dict):
                logger.error("GitHub review delivery returned an invalid result: %r", result)
                mark_transient(
                    batch,
                    f"GitHub review delivery returned an invalid result: {result!r}",
                )
                return

            raw_indexes = result.get("delivered_indexes", [])
            if not isinstance(raw_indexes, (list, tuple, set)):
                raw_indexes = []
            delivered_indexes = {
                index
                for index in raw_indexes
                if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(batch)
            }
            for index in sorted(delivered_indexes):
                mark_reported(batch[index][0])

            failed_indexes: set[int] = set()
            raw_failures = result.get("failures", [])
            if not isinstance(raw_failures, list):
                raw_failures = []
            for failure in raw_failures:
                if not isinstance(failure, dict):
                    continue
                index = failure.get("index")
                if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(batch):
                    add_error(f"GitHub comment delivery returned an invalid failure index: {index!r}")
                    continue
                failed_indexes.add(index)
                finding = batch[index][0]
                finding_id = finding.id
                kind = str(failure.get("kind", "unknown"))
                status_code = int(failure.get("status_code", 0) or 0)
                retryable = bool(failure.get("retryable", False))
                error_text = str(failure.get("error", "unknown error"))
                response_body = str(failure.get("response_body", ""))
                logger.error(
                    "GitHub comment delivery failed for %s (status=%s, kind=%s): %s; body=%s",
                    finding_id,
                    status_code,
                    kind,
                    error_text,
                    response_body[:1000],
                )
                is_validation = kind == "validation" or (
                    status_code == 422 and not retryable and kind not in {"spam", "rate_limit"}
                )
                if is_validation:
                    mark_permanent(
                        finding,
                        f"GitHub permanently rejected the inline coordinate: {response_body or error_text}",
                        "github-comment-validation",
                    )
                else:
                    mark_transient(
                        [batch[index]],
                        f"GitHub comment delivery transient failure (status={status_code}, kind={kind}): {error_text}",
                    )

            unresolved = set(range(len(batch))) - delivered_indexes - failed_indexes
            if unresolved:
                unresolved_batch = [batch[index] for index in sorted(unresolved)]
                mark_transient(
                    unresolved_batch,
                    f"GitHub review result omitted delivery outcomes for {len(unresolved_batch)} comments",
                )

        for offset in range(0, len(pending), MAX_REVIEW_COMMENTS_PER_REQUEST):
            await deliver_batch(pending[offset : offset + MAX_REVIEW_COMMENTS_PER_REQUEST])

        return await finalize()

    @staticmethod
    def _format_comment(finding: Finding) -> str:
        severity_emoji = {"error": "🔴", "warning": "🟡", "info": "🔵"}.get(finding.severity, "⚪")
        return (
            f"{severity_emoji} **[{finding.category}]** (置信度: {finding.confidence:.0%})\n\n"
            f"{finding.message}\n\n"
            f"**建议:** {finding.suggestion}\n\n"
            f"<sub>ReviewForge • {finding.reviewer}</sub>"
        )
