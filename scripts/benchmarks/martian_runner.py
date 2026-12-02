"""Run ReviewForge read-only against Martian Code Review Bench PR snapshots."""
# ruff: noqa: E402 -- allow bootstrapping the isolated checkout before imports

from __future__ import annotations

import argparse
import asyncio
import faulthandler
import hashlib
import json
import logging
import os
import re
import signal
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from benchmark_support import (
    is_complete_result,
    read_metadata,
    validate_resume_metadata,
    wait_for_request_slot,
    wait_for_request_slot_async,
)
from dotenv import load_dotenv
from langchain_core.language_models import BaseChatModel
from pydantic import PrivateAttr
from source_cache import read_cached_tarball

REPO_ROOT = Path(os.environ.get("REVIEWFORGE_REPO_ROOT", "/opt/reviewforge"))
BACKEND_ROOT = REPO_ROOT / "backend"
load_dotenv(os.environ.get("REVIEWFORGE_ENV_FILE", REPO_ROOT / ".env"))
if str(BACKEND_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT / "src"))

import reviewforge.engine.orchestrator as orchestrator_module
from reviewforge.core.change_manifest import populate_file_changes
from reviewforge.core.config import ReviewForgeConfig
from reviewforge.core.database import Database
from reviewforge.core.events import EventBus
from reviewforge.core.llm_settings import (
    EncryptedLLMSettingsStore,
    apply_override,
)
from reviewforge.core.scheduler import Scheduler
from reviewforge.core.specs import build_registry
from reviewforge.core.state import StateStore
from reviewforge.engine.contract_discovery import STRATEGY as DISCOVERY_STRATEGY
from reviewforge.engine.model_router import ModelRouter
from reviewforge.engine.orchestrator import Orchestrator
from reviewforge.engine.provider_retry import (
    RetryChatLLM,
    RetryPolicy,
    current_retry_attempt,
    safe_provider_diagnostics,
)
from reviewforge.engine.publication_policy import (
    PublicationPolicy,
    PublicationPolicyConfig,
)
from reviewforge.engine.reviewers import BaseReviewer
from reviewforge.tools.gateway import ToolGateway
from reviewforge.tools.github_api import GitHubClient, validate_pr_issue_context

logger = logging.getLogger("martian_runner")
_SCHEDULER_CONCURRENCY = 4
_PUBLICATION_GATE_CONCURRENCY = 1
_SEARCH_INTERVAL_SECONDS = 7.0
_SEARCH_RATE_FILE = Path(tempfile.gettempdir()) / "reviewforge-martian-search-rate"
_LLM_RATE_FILE = Path(tempfile.gettempdir()) / "reviewforge-martian-llm-rate"


class BenchmarkLLM(BaseChatModel):
    """Trace below token wrappers and pace every actual provider request."""

    _inner: BaseChatModel = PrivateAttr()
    _root: Path = PrivateAttr()
    _agent: str = PrivateAttr()
    _interval: float = PrivateAttr()

    def __init__(self, inner, root, agent, interval):
        super().__init__()
        self._inner, self._root, self._agent, self._interval = (
            inner,
            root,
            agent,
            interval,
        )
        root.mkdir(parents=True, exist_ok=True)

    @property
    def v42_stream_transport(self) -> bool:
        """Tracing preserves the inner transport's explicit request capabilities."""
        return getattr(self._inner, "v42_stream_transport", False) is True

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        await wait_for_request_slot_async(_LLM_RATE_FILE, self._interval)
        request_id = uuid.uuid4().hex
        attempt = current_retry_attempt()
        _atomic_json(
            self._root / f"{request_id}-input.json",
            {
                "agent": self._agent,
                "provider_attempt": attempt,
                "messages": [{"role": m.type, "content": m.content} for m in messages],
                "max_tokens": kwargs.get("max_tokens", getattr(self._inner, "max_tokens", None)),
                "request_options": {
                    key: kwargs[key]
                    for key in (
                        "response_format",
                        "extra_body",
                        "reasoning_effort",
                        "tools",
                        "tool_choice",
                    )
                    if key in kwargs
                },
            },
        )
        try:
            result = await self._inner._agenerate(messages, stop, run_manager, **kwargs)
        except (Exception, asyncio.CancelledError) as exc:
            _atomic_json(
                self._root / f"{request_id}-error.json",
                {
                    "agent": self._agent,
                    "provider_attempt": attempt,
                    "error_type": type(exc).__name__,
                    "status_code": getattr(exc, "status_code", None),
                    "provider_diagnostics": safe_provider_diagnostics(exc),
                    "usage_status": "unknown",
                },
            )
            raise
        records = []
        for generation in result.generations:
            message = generation.message
            records.append(
                {
                    "content": message.content,
                    "usage": getattr(message, "usage_metadata", None),
                    "reasoning": message.additional_kwargs.get("reasoning_content", ""),
                    "finish_reason": generation.generation_info.get("finish_reason")
                    if generation.generation_info
                    else "",
                    "tool_calls": getattr(message, "tool_calls", []),
                    **(
                        {"raw_tool_calls": message.additional_kwargs["reviewforge_raw_tool_calls"]}
                        if "reviewforge_raw_tool_calls" in message.additional_kwargs
                        else {}
                    ),
                }
            )
        _atomic_json(
            self._root / f"{request_id}-output.json",
            {"agent": self._agent, "provider_attempt": attempt, "responses": records},
        )
        return result

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._inner._generate(messages, stop, run_manager, **kwargs)

    def bind_tools(self, tools, **kwargs):
        bound = self._inner.bind_tools(tools, **kwargs)
        return self.bind(**bound.kwargs)

    @property
    def _llm_type(self):
        return "benchmark"

    @property
    def _identifying_params(self):
        return {"agent": self._agent}


def _wait_for_llm_slot(interval: float) -> None:
    wait_for_request_slot(_LLM_RATE_FILE, interval)


class BenchmarkScheduler(Scheduler):
    """Allow benchmark sharding without raising aggregate reviewer concurrency."""

    def __init__(self, concurrency: int = 4) -> None:
        del concurrency
        super().__init__(concurrency=_SCHEDULER_CONCURRENCY)


class ReadOnlyGitHub:
    """Delegate reads to GitHub and turn all review writes into local receipts."""

    def __init__(self, client: GitHubClient) -> None:
        self._client = client
        self._source_cache_attempts: set[tuple[str, str]] = set()
        self.comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.bodies: dict[tuple[str, int], list[str]] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    async def get_repo_tarball(self, repo: str, sha: str) -> bytes:
        cache_dir = os.environ.get("REVIEWFORGE_SOURCE_CACHE_DIR")
        if cache_dir:
            self._source_cache_attempts.add((repo, sha))
            return await asyncio.to_thread(read_cached_tarball, cache_dir, repo, sha)
        response = await self._client._client.get(f"/repos/{repo}/tarball/{sha}")
        response.raise_for_status()
        return response.content

    async def get_file_content(self, repo: str, sha: str, file_path: str) -> str:
        # The workspace may try a contents API fallback after tarball errors.
        # A configured cache entry must never silently switch source channels,
        # even if its hash matches but archive extraction later fails.
        if (repo, sha) in self._source_cache_attempts:
            raise RuntimeError("source cache is in use; contents fallback is disabled")
        return await self._client.get_file_content(repo, sha, file_path)

    async def search_code(self, repo: str, pattern: str, file_glob: str = "") -> str:
        for attempt in range(5):
            await asyncio.to_thread(_wait_for_search_slot)
            try:
                return await self._client.search_code(repo, pattern, file_glob)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in {403, 429} or attempt == 4:
                    raise
                await asyncio.sleep(15 * (attempt + 1))
        raise RuntimeError("GitHub code search retries exhausted")

    async def post_review_comment(self, **kwargs: Any) -> dict[str, Any]:
        key = (kwargs["repo"], kwargs["pr_number"])
        self.comments.setdefault(key, []).append(
            {
                "path": kwargs["file_path"],
                "line": kwargs["line"],
                "body": kwargs["body"],
            }
        )
        return {"id": 1, "benchmark_dry_run": True, **kwargs}

    async def post_review_comments(self, *, comments: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        key = (kwargs["repo"], kwargs["pr_number"])
        self.comments.setdefault(key, []).extend(
            {
                "path": item.get("path", item.get("file_path", "")),
                "line": item["line"],
                "body": item["body"],
            }
            for item in comments
        )
        if kwargs.get("body"):
            self.bodies.setdefault(key, []).append(kwargs["body"])
        return {
            "id": 1,
            "state": "COMMENTED",
            "commit_id": kwargs["commit_sha"],
            "benchmark_dry_run": True,
            "comments": comments,
            **kwargs,
        }


async def block_github_writes(request: httpx.Request) -> None:
    if request.method not in {"GET", "HEAD"}:
        raise RuntimeError("Benchmark blocked a GitHub write")


def _wait_for_search_slot() -> None:
    wait_for_request_slot(_SEARCH_RATE_FILE, _SEARCH_INTERVAL_SECONDS)


def _capture_invalid_reviewer_outputs(root: Path) -> None:
    original = BaseReviewer._extract_json
    output_dir = root / "invalid-outputs"
    output_dir.mkdir(parents=True, exist_ok=True)

    def capture(content: str) -> Any:
        parsed = original(content)
        if parsed is None:
            text = str(content or "")
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
            (output_dir / f"{digest}.txt").write_text(text, encoding="utf-8")
        return parsed

    BaseReviewer._extract_json = staticmethod(capture)


def _atomic_json(path: Path, payload: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _review_comments(state: StateStore) -> list[dict[str, Any]]:
    comments: list[dict[str, Any]] = []
    for finding in state.list_findings():
        if finding.status not in {"confirmed", "reported"}:
            continue
        body = f"[{finding.severity}] {finding.message}".strip()
        if finding.suggestion:
            body += f"\n\nSuggested fix: {finding.suggestion}"
        comments.append(
            {
                "path": finding.file,
                "line": int(finding.line or 0),
                "body": body,
                "category": finding.category,
                "confidence": finding.confidence,
                "reviewer": finding.reviewer,
            }
        )
    return comments


async def _build_runtime(
    root: Path,
    model_override: str = "",
    output_language: str = "",
    pipeline: str = "legacy",
    reasoning_effort: str = "",
    llm_min_interval: float = 30.0,
    thinking: str = "default",
    generator_max_input_chars: int = 0,
    investigator_thinking: str = "default",
    llm_max_attempts: int = 1,
    llm_retry_404: bool = False,
) -> tuple[Orchestrator, Database, GitHubClient]:
    retry_policy = RetryPolicy(
        max_attempts=llm_max_attempts,
        retry_404=llm_retry_404,
        extended_attempts=pipeline == "review_v42",
    )
    if investigator_thinking not in {"default", "enabled", "disabled"}:
        raise ValueError("investigator thinking must be default, enabled, or disabled")
    os.environ["REVIEWFORGE_PIPELINE"] = pipeline
    if output_language:
        # The legacy prompt builder has no runtime-config argument yet; keep
        # this benchmark override visible to both config loading and that
        # compatibility boundary.  The process is short-lived, so the
        # per-run override cannot leak into another benchmark invocation.
        os.environ["REVIEWFORGE_OUTPUT_LANGUAGE"] = output_language
    cfg = ReviewForgeConfig.load(REPO_ROOT / "reviewforge.yaml")
    protocol_version = getattr(cfg.pipeline_v4, "protocol_version", 2)
    if protocol_version >= 3:
        cfg.pipeline_v4.provider_max_attempts = retry_policy.max_attempts
        cfg.pipeline_v4.provider_retry_404 = retry_policy.retry_404
    if pipeline == "review_v42":
        cfg.pipeline_v4.v42_provider_max_attempts = retry_policy.max_attempts
    if generator_max_input_chars < 0:
        raise ValueError("generator input budget must be nonnegative")
    if generator_max_input_chars:
        cfg.pipeline_v4.generator_max_input_chars = generator_max_input_chars
    runtime_dir = Path(os.environ.get("REVIEWFORGE_SETTINGS_DIR", str(Path(cfg.events_dir).parent)))
    cfg.llm = apply_override(cfg.llm, EncryptedLLMSettingsStore(runtime_dir).load())
    if model_override:
        cfg.llm.model = model_override
        cfg.llm.role_overrides = {}
        # SPEC §7 requires plain global routing on both paired sides. Keeping
        # legacy profiles would retain their separate temperature/output caps.
        cfg.llm.profiles = {}
    db = None
    raw_github = None
    try:
        registry = build_registry()
        errors = registry.validate()
        if errors:
            raise RuntimeError(f"Spec validation failed: {errors}")

        raw_github = GitHubClient(token=cfg.github.token)

        raw_github._client.event_hooks["request"].append(block_github_writes)
        github = ReadOnlyGitHub(raw_github)
        router = ModelRouter(cfg.llm, max_retries=0)
        original_get_llm = router.get_llm
        traced = {}

        async def record_attempt(event):
            directory = root / "provider-attempts"
            directory.mkdir(parents=True, exist_ok=True)
            filename = f"{event['logical_request_id']}-{event['attempt']}-{event['phase']}.json"
            _atomic_json(directory / filename, event)

        def traced_llm(name, *args, **kwargs):
            cache_key = (
                name,
                kwargs.get("max_retries"),
                kwargs.get("stream_transport", False),
                kwargs.get("request_timeout"),
            )
            if cache_key in traced:
                return traced[cache_key]
            llm = original_get_llm(name, *args, **kwargs)
            if investigator_thinking != "default":
                # Global routing can return one cached instance for all agents.
                # Copy settings while sharing the SDK transports; per-stage
                # request fields must not mutate another agent's configuration.
                llm = llm.model_copy()
            stage_thinking = (
                investigator_thinking if name == "investigator" and investigator_thinking != "default" else thinking
            )
            if stage_thinking != "default":
                llm.extra_body = {"thinking": {"type": stage_thinking}}
            if stage_thinking == "disabled":
                llm.reasoning_effort = None
            elif reasoning_effort:
                llm.reasoning_effort = reasoning_effort
            wrapped = BenchmarkLLM(llm, root / "llm-traces", name, llm_min_interval)
            # Protocol v3 owns its retry/budget ordering. Wrapping here would
            # multiply attempts and hide each admission from its PR budget.
            v4_agent = name in {
                "hypothesis_generator",
                "investigator",
                "editor",
            } or name.startswith("lens_")
            product_retry = (pipeline in {"hypothesis", "shadow"} and protocol_version >= 3 and v4_agent) or (
                pipeline == "review_v42" and name in {"v42_reviewer", "v42_verifier"}
            )
            if not product_retry and (retry_policy.max_attempts > 1 or retry_policy.retry_404):
                wrapped = RetryChatLLM(wrapped, retry_policy, attempt_sink=record_attempt)
            traced[cache_key] = wrapped
            return wrapped

        router.get_llm = traced_llm
        policy_cfg = PublicationPolicyConfig(
            enabled=cfg.publication_policy.enabled,
            mode=cfg.publication_policy.mode,
            budget_enabled=cfg.publication_policy.budget_enabled,
            max_comments=cfg.publication_policy.max_comments,
            high_risk_overflow=cfg.publication_policy.high_risk_overflow,
        )
        # A benchmark process can be terminated deliberately by a production
        # deployment. A fixed DB would leave the interrupted run in "running" and
        # the immediate retry would be deduplicated as already in progress,
        # producing a false zero-comment completion. Each process attempt gets an
        # isolated DB; durable completion/skip state lives in result.json.
        db = Database(root / f"reviewforge-martian-{os.getpid()}.db")
        await db.connect()
        events = EventBus(log_dir=root / "events")
        orchestrator = Orchestrator(
            registry=registry,
            gateway=ToolGateway(registry, github, pipeline_mode=cfg.pipeline_v4.mode),
            event_bus=events,
            planner_llm=router.get_llm("planner"),
            reviewer_llm=router.get_llm("reviewer"),
            calibrator_llm=router.get_llm("verifier"),
            db=db,
            cross_pr_llm=router.get_llm("verifier"),
            github_client=github,
            model_router=router,
            agentic_reviewers=cfg.agentic_reviewers,
            agentic_default=cfg.agentic_default,
            escalation_enabled=cfg.escalation_enabled,
            escalation_confidence_min=cfg.escalation_confidence_min,
            escalation_confidence_max=cfg.escalation_confidence_max,
            escalation_max_steps=cfg.escalation_max_steps,
            escalation_max_tokens=cfg.escalation_max_tokens,
            escalation_llm=router.get_llm("verifier"),
            publication_gate_enabled=cfg.publication_gate_enabled,
            publication_gate_max_steps=cfg.publication_gate_max_steps,
            publication_gate_max_tokens=cfg.publication_gate_max_tokens,
            publication_gate_concurrency=_PUBLICATION_GATE_CONCURRENCY,
            publication_gate_dedup=cfg.publication_gate_dedup,
            root_cause_extended_families=cfg.root_cause_extended_families,
            publication_triage_enabled=cfg.publication_triage_enabled,
            publication_triage_batch_size=cfg.publication_triage_batch_size,
            publication_triage_concurrency=cfg.publication_triage_concurrency,
            publication_triage_max_candidates=cfg.publication_triage_max_candidates,
            publication_triage_context_lines=cfg.publication_triage_context_lines,
            publication_triage_max_tokens=cfg.publication_triage_max_tokens,
            publication_gate_llm=router.get_llm("publication_gate"),
            publication_policy=PublicationPolicy(policy_cfg),
            coverage_gap_enabled=cfg.coverage_gap_enabled,
            coverage_gap_min_risk_score=cfg.coverage_gap_min_risk_score,
            coverage_gap_max_cards=cfg.coverage_gap_max_cards,
            coverage_gap_min_confidence=cfg.coverage_gap_min_confidence,
            skills_dir=cfg.skills_dir,
            v3_enabled=cfg.v3.enabled,
            v3_coverage_min_risk_score=cfg.v3.coverage_min_risk_score,
            v3_coverage_max_cells_per_round=cfg.v3.coverage_max_cells_per_round,
            v3_coverage_max_attempts=cfg.v3.coverage_max_attempts,
            v3_evidence_mode=cfg.v3.evidence_mode,
            v3_evidence_max_candidates=cfg.v3.evidence_max_candidates,
            output_language=cfg.output_language,
            pipeline_v4_config=cfg.pipeline_v4,
            discovery_config=cfg.discovery if pipeline == "legacy" else None,
        )
        return orchestrator, db, raw_github
    except BaseException:
        try:
            if db is not None:
                await db.close()
        finally:
            if raw_github is not None:
                await raw_github.close()
        raise


async def _run_one(
    item: dict[str, Any],
    orchestrator: Orchestrator,
    db: Database,
    github: GitHubClient,
    *,
    workspace_preflight_dir: Path | None = None,
    knowledge_snapshot_dir: Path | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    repo = str(item["repo"])
    pr_number = int(item["pr_number"])
    pr = await github.get_pr_info(repo, pr_number)
    expected_head = item.get("expected_head_sha")
    if expected_head is not None and (
        not re.fullmatch(r"[0-9a-f]{40}", str(expected_head)) or pr["head"]["sha"] != expected_head
    ):
        raise RuntimeError("PR head differs from the predeclared workload; zero model calls")
    files = await github.get_pr_files(repo, pr_number)
    state = StateStore(
        pr_number=pr_number,
        repo=repo,
        head_sha=str(pr["head"]["sha"]),
        base_sha=str(pr["base"]["sha"]),
        head_repo=str((pr["head"].get("repo") or {}).get("full_name") or repo),
        pr_title=str(pr.get("title") or ""),
        pr_body=str(pr.get("body") or ""),
        files_changed=[str(file["filename"]) for file in files],
        diff_summary="\n".join(
            f"--- {file['filename']} (+{file.get('additions', 0)} -{file.get('deletions', 0)})\n"
            f"{file.get('patch') or ''}"
            for file in files
        ),
        file_diffs={str(file["filename"]): str(file.get("patch") or "") for file in files},
    )
    populate_file_changes(state, files)
    config = getattr(orchestrator, "_pipeline_v4_config", None)
    if getattr(config, "mode", "legacy") == "review_v42":
        # These historical PRs have no authenticated head-time issue snapshots.
        # Current cross-references may reveal their eventual bug/fix; exclude them.
        state.linked_issue_context = {
            "schema": "review-v42-no-external-context",
            "repo": repo,
            "pr_number": pr_number,
            "head_sha": state.head_sha,
            "status": "excluded-historical-leakage",
            "issues": [],
        }
    if getattr(config, "protocol_version", 0) >= 11 and getattr(config, "mode", "legacy") in {"hypothesis", "shadow"}:
        context = item.get("linked_issue_context")
        snapshot_path = None
        if knowledge_snapshot_dir is not None:
            key = hashlib.sha256(f"{repo}:{pr_number}:{state.head_sha}".encode()).hexdigest()
            snapshot_path = knowledge_snapshot_dir / f"{key}.json"
            if snapshot_path.exists():
                prepared = json.loads(snapshot_path.read_text(encoding="utf-8"))
                if context is not None and context != prepared:
                    raise ValueError("workload issue context differs from the prepared snapshot")
                context = prepared
        if context is None:
            context = await github.get_pr_issue_context(repo, pr_number, state.head_sha)
        context = validate_pr_issue_context(context, repo=repo, pr_number=pr_number, head_sha=state.head_sha)
        if snapshot_path is not None and not snapshot_path.exists():
            snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_json(snapshot_path, context)
        state.linked_issue_context = context
        state.linked_issues = context["issues"]
    if workspace_preflight_dir is not None:
        workspace_preflight_dir.mkdir(parents=True, exist_ok=True)
        try:
            workspace = await orchestrator._gateway.workspace_for(state)
            info = workspace.info
            payload = {
                "repo": repo,
                "pr_number": pr_number,
                "head_sha": info.head_sha,
                "source": info.source,
                "storage": info.storage,
                "archive_sha256": info.archive_sha256,
                "file_count": info.file_count,
                "byte_size": info.byte_size,
                "digest": info.digest,
                "truncated": info.truncated,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "before_model_requests": True,
            }
            key = hashlib.sha256(f"{repo}#{pr_number}".encode()).hexdigest()[:16]
            _atomic_json(workspace_preflight_dir / f"{key}.json", payload)
            if info.source != "tarball" or info.truncated or info.head_sha != state.head_sha:
                raise RuntimeError("Complete pinned workspace required; saved preflight diagnostic before model calls")
        except BaseException:
            await orchestrator._gateway.cleanup_workspace(state)
            raise
    try:
        summary = await orchestrator.run(state)
    finally:
        if workspace_preflight_dir is not None:
            # The hypothesis path also cleans up; this API is idempotent. Legacy
            # does not consume/own this preflight workspace, so release it here.
            await orchestrator._gateway.cleanup_workspace(state)
    runs = await db.get_runs(repo=repo, limit=5)
    run = next((row for row in runs if row.get("head_sha") == state.head_sha), {})
    token_rows = await db.get_token_usage(run_id=str(run.get("run_id") or "")) if run else []
    local = summary.get("review_v42_report") if summary.get("mode") == "review_v42" else None
    local_comments = (
        [
            {
                "path": comment["anchor"]["path"],
                "line": comment["anchor"]["line"],
                "side": comment["anchor"]["side"],
                "body": comment["body"],
            }
            for comment in local.get("comments", [])
        ]
        if local
        else None
    )
    result = {
        **item,
        "head_sha": state.head_sha,
        "base_sha": state.base_sha,
        "changed_files": len(files),
        "review_comments": local_comments
        if local_comments is not None
        else orchestrator._gateway._github.comments.get((repo, pr_number), []),
        "review_bodies": orchestrator._gateway._github.bodies.get((repo, pr_number), []),
        "ledger": state.ledger.to_dict() if state.ledger else None,
        "summary": summary,
        "run_id": run.get("run_id", ""),
        "tokens": (
            local["metrics"]["usage"]["input_tokens"] + local["metrics"]["usage"]["output_tokens"]
            if local
            else sum(int(row.get("total_tokens", 0) or 0) for row in token_rows)
        ),
        "tokens_by_agent": token_rows,
        "duration_seconds": round(time.monotonic() - started, 3),
        "status": "completed",
        **({"linked_issue_context": state.linked_issue_context} if state.linked_issue_context else {}),
        **({"review_v42_metrics": local["metrics"], "comment_delivery": "local-only"} if local else {}),
    }
    if not is_complete_result(result):
        result["status"] = "partial"
    return result


async def main_async(args: argparse.Namespace) -> None:
    from authorized_budget import authorized_budget

    limit = getattr(args, "token_budget", 0)
    path = Path(args.output).resolve().parent / "authorized-budget.json"
    if limit < 0 or limit and args.pipeline != "hypothesis":
        raise ValueError("--token-budget requires a positive limit and the hypothesis pipeline")
    if not limit:
        if path.exists():
            raise ValueError("resume requires the original --token-budget")
        return await _main_async(args)
    if not path.exists() and (Path(args.output).exists() or path.with_name("metadata.json").exists()):
        raise ValueError("cannot attach a fresh grant to an existing run; use a new output directory")
    identity = "benchmark:" + hashlib.sha256(str(path).encode()).hexdigest()[:24]
    with authorized_budget(path, limit=limit, identity=identity):
        await _main_async(args)


async def _main_async(args: argparse.Namespace) -> None:
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
    except NotImplementedError:
        # Windows uses process signals rather than Unix event-loop handlers.
        signal.signal(signal.SIGTERM, lambda *_: loop.call_soon_threadsafe(task.cancel))
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, lambda *_: loop.call_soon_threadsafe(task.cancel))
    global _PUBLICATION_GATE_CONCURRENCY, _SCHEDULER_CONCURRENCY
    _SCHEDULER_CONCURRENCY = args.reviewer_concurrency
    _PUBLICATION_GATE_CONCURRENCY = args.publication_gate_concurrency
    orchestrator_module.Scheduler = BenchmarkScheduler
    root = Path(args.output).resolve().parent
    root.mkdir(parents=True, exist_ok=True)
    if args.capture_invalid_outputs:
        _capture_invalid_reviewer_outputs(root)
    workload = json.loads(Path(args.workload).read_text(encoding="utf-8"))
    if args.shard_count > 1:
        workload = [item for index, item in enumerate(workload) if index % args.shard_count == args.shard_index]
    if args.limit:
        workload = workload[: args.limit]
    output_path = Path(args.output).resolve()
    existing = json.loads(output_path.read_text(encoding="utf-8")) if output_path.exists() else []
    results = {str(item["golden_url"]): item for item in existing if is_complete_result(item)}

    metadata = {
        "pipeline": args.pipeline,
        "model": args.model_override,
        "output_language": args.output_language,
        "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "support_sha256": hashlib.sha256(Path(__file__).with_name("benchmark_support.py").read_bytes()).hexdigest(),
        "config_sha256": hashlib.sha256((REPO_ROOT / "reviewforge.yaml").read_bytes()).hexdigest(),
        "workload_sha256": hashlib.sha256(Path(args.workload).read_bytes()).hexdigest(),
        "github_writes": "blocked",
        "source_revision": os.environ.get("REVIEWFORGE_SOURCE_REVISION", ""),
        "reasoning_effort": args.reasoning_effort or "provider-default",
        "llm_min_interval": args.llm_min_interval,
        "sdk_max_retries": 0,
        "provider_retry": RetryPolicy(
            max_attempts=args.llm_max_attempts,
            retry_404=args.llm_retry_404,
            extended_attempts=args.pipeline == "review_v42",
        ).to_dict(),
        "thinking": args.thinking,
        "investigator_thinking": args.investigator_thinking,
        "reviewer_concurrency": args.reviewer_concurrency,
        "publication_gate_concurrency": args.publication_gate_concurrency,
        "shard_count": args.shard_count,
        "shard_index": args.shard_index,
        "limit": args.limit,
        "generator_max_input_chars_override": args.generator_max_input_chars,
        "require_complete_workspace": args.require_complete_workspace,
        "authorized_token_budget": getattr(args, "token_budget", 0),
    }

    orchestrator, db, raw_github = await _build_runtime(
        root,
        args.model_override,
        args.output_language,
        args.pipeline,
        args.reasoning_effort,
        args.llm_min_interval,
        args.thinking,
        args.generator_max_input_chars,
        args.investigator_thinking,
        args.llm_max_attempts,
        args.llm_retry_404,
    )
    try:
        effective = orchestrator._model_router._config
        endpoint = urlsplit(effective.base_url)
        metadata["provider"] = {"host": endpoint.hostname, "path": endpoint.path}
        metadata["effective_model"] = effective.model
        discovery = getattr(orchestrator, "_discovery_config", None)
        if discovery is not None:
            metadata["discovery_strategy"] = DISCOVERY_STRATEGY if discovery.enabled else "v5.0-baseline"
        metadata["effective_generator_max_input_chars"] = orchestrator._pipeline_v4_config.generator_max_input_chars
        if args.pipeline == "review_v42":
            transport = orchestrator._pipeline_v4_config
            metadata["provider_retry"] = RetryPolicy(
                max_attempts=transport.v42_provider_max_attempts,
                retry_404=transport.provider_retry_404,
                retry_after_max_seconds=transport.v42_retry_after_max_seconds,
                extended_attempts=True,
            ).to_dict()
            metadata["review_v42"] = {
                "schema": "review-v42/1",
                "token_policy": "usage-only",
                "external_knowledge": "excluded-historical-leakage",
                "delivery": "local-only",
                "request_timeout_seconds": transport.v42_request_timeout_seconds,
            }
        if args.pipeline in {"hypothesis", "shadow"}:
            metadata["v4_protocol"] = {
                "version": getattr(orchestrator._pipeline_v4_config, "protocol_version", 2),
                "json_output_mode": orchestrator._pipeline_v4_config.json_output_mode,
                "investigator_closure_thinking": orchestrator._pipeline_v4_config.investigator_closure_thinking,
                "max_tokens_per_pr": (
                    None
                    if getattr(orchestrator._pipeline_v4_config, "protocol_version", 2) >= 8
                    else orchestrator._pipeline_v4_config.max_tokens_per_pr
                ),
                **(
                    {"token_policy": "usage-only-v1"}
                    if getattr(orchestrator._pipeline_v4_config, "protocol_version", 2) >= 8
                    else {}
                ),
            }
        validate_resume_metadata(
            read_metadata(root / "metadata.json"),
            metadata,
            has_results=output_path.exists(),
        )
        _atomic_json(root / "metadata.json", metadata)
        for index, item in enumerate(workload, 1):
            key = str(item["golden_url"])
            if key in results:
                current = await raw_github.get_pr_info(str(item["repo"]), int(item["pr_number"]))
                if results[key]["head_sha"] != current["head"]["sha"]:
                    raise RuntimeError("PR head changed since the saved result; use a new output directory")
                print(f"SKIP {index}/{len(workload)} {key}", flush=True)
                continue
            print(
                f"START {index}/{len(workload)} {key} -> {item['repo']}#{item['pr_number']}",
                flush=True,
            )
            try:
                result = await _run_one(
                    item,
                    orchestrator,
                    db,
                    raw_github,
                    workspace_preflight_dir=root / "workspace-preflight" if args.require_complete_workspace else None,
                    knowledge_snapshot_dir=root / "linked-issue-context",
                )
                results[key] = result
                print(
                    f"DONE {index}/{len(workload)} comments={len(result['review_comments'])} "
                    f"tokens={result['tokens']} seconds={result['duration_seconds']}",
                    flush=True,
                )
            except Exception as exc:
                logger.error("Benchmark PR failed: %s (%s)", key, type(exc).__name__)
                results[key] = {
                    **item,
                    "status": "failed",
                    "error": type(exc).__name__,
                    "status_code": getattr(exc, "status_code", None),
                }
                print(
                    f"FAIL {index}/{len(workload)} {type(exc).__name__}",
                    flush=True,
                )
            _atomic_json(output_path, list(results.values()))
    finally:
        orchestrator._gateway.cleanup_workspaces()
        await db.close()
        await raw_github.close()


def main() -> None:
    faulthandler.enable()
    parser = argparse.ArgumentParser()
    parser.add_argument("--workload", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument(
        "--token-budget",
        type=int,
        default=0,
        help="Already authorized shared token ceiling for hypothesis PRs; persisted across resume, including retries",
    )
    parser.add_argument("--reviewer-concurrency", type=int, default=4)
    parser.add_argument("--publication-gate-concurrency", type=int, default=1)
    parser.add_argument("--capture-invalid-outputs", action="store_true")
    parser.add_argument(
        "--require-complete-workspace",
        action="store_true",
        help="Reject degraded/truncated head snapshots before model calls; save preflight diagnostics",
    )
    parser.add_argument("--model-override", default="")
    parser.add_argument(
        "--generator-max-input-chars",
        type=int,
        default=0,
        help="Dev ablation; 0 keeps the YAML budget",
    )
    parser.add_argument(
        "--pipeline",
        choices=("legacy", "shadow", "hypothesis", "review_v42"),
        default="legacy",
    )
    parser.add_argument("--reasoning-effort", choices=("", "low", "high", "max"), default="")
    parser.add_argument("--llm-min-interval", type=float, default=30.0)
    parser.add_argument(
        "--llm-max-attempts",
        type=int,
        default=1,
        help=(
            "Finite attempts of the same request; legacy protocols allow 1–3; review_v42 accepts explicit larger counts"
        ),
    )
    parser.add_argument(
        "--llm-retry-404",
        action="store_true",
        help="Opt into bounded 404 recovery only for a relay with known transient routing failures",
    )
    parser.add_argument("--thinking", choices=("default", "enabled", "disabled"), default="default")
    parser.add_argument(
        "--investigator-thinking",
        choices=("default", "enabled", "disabled"),
        default="default",
        help="Dev stage ablation; default inherits --thinking, without changing the model or budgets",
    )
    parser.add_argument(
        "--output-language",
        choices=("auto", "en", "zh-CN"),
        default="",
        help="Override the review output language for this benchmark run",
    )
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--profile", action="store_true")
    args = parser.parse_args()
    if args.pipeline != "legacy":
        parser.error("v4 pipelines are retired; use legacy with the v5/v5.1 config, or an archived tag")
    if args.model_override and args.model_override not in {
        "deepseek-v4.1-flash",
        "deepseek-v4.1-flash-free",
    }:
        parser.error("v5.1 benchmarks keep the current DeepSeek Flash model fixed")
    if args.profile:
        faulthandler.dump_traceback_later(60, repeat=True)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
