"""Counterexamples from the paired 50-PR audit; all transports are local fakes."""

from __future__ import annotations

import asyncio
import io
import json
import re
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from reviewforge.core.config import ReviewForgeConfig
from reviewforge.core.specs import build_registry
from reviewforge.core.state import Finding, ReviewTask, StateStore
from reviewforge.engine.context_engine import ContextEngine
from reviewforge.engine.escalation import PublicationGateReviewer
from reviewforge.engine.mock_llm import MockChatLLM
from reviewforge.engine.orchestrator import Orchestrator
from reviewforge.engine.planner import Planner
from reviewforge.engine.reviewers import build_reviewer_tools
from reviewforge.engine.symbol_extractor import detect_language
from reviewforge.tools.gateway import ToolGateway
from reviewforge.tools.source_excerpt import project_tool_result
from reviewforge.tools.workspace import WorkspaceUnavailable

SAVED = json.loads((Path(__file__).parent / "fixtures/legacy_evidence_windows.json").read_text(encoding="utf-8-sig"))


class SnapshotGitHub:
    def __init__(self, files: dict[str, str], *, available: bool = True):
        self.files = files
        self.available = available
        self.tarball_calls = []
        self.content_calls = []

    async def get_repo_tarball(self, repo, ref):
        self.tarball_calls.append((repo, ref))
        if not self.available:
            raise OSError("archive unavailable")
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            for path, text in self.files.items():
                data = text.encode()
                item = tarfile.TarInfo("snapshot/" + path)
                item.size = len(data)
                archive.addfile(item, io.BytesIO(data))
        return output.getvalue()

    async def get_file_content(self, repo, ref, path):
        self.content_calls.append((repo, ref, path))
        return self.files[path]

    async def search_code(self, *_args):
        raise AssertionError("Unpinned repository search must not be used")


def state(**kwargs):
    return StateStore(
        repo="owner/repo",
        head_repo="fork/repo",
        head_sha="frozen-head",
        pr_number=47,
        files_changed=kwargs.pop("files_changed", ["src/caller.ts"]),
        **kwargs,
    )


async def test_legacy_search_finds_new_helper_at_head_and_reads_same_fork():
    github = SnapshotGitHub(
        {
            "src/caller.ts": "refreshOAuthTokens(fn, 'app', credentialId);\n",
            "src/helper.ts": "function refreshOAuthTokens(fn, app, userId) {}\n",
        }
    )
    gateway = ToolGateway(build_registry(), github, pipeline_mode="legacy")
    s = state()
    try:
        result = await gateway.invoke("search_code", {"pattern": r"function refreshOAuthTokens"}, s)
        assert "fork/repo@frozen-head" in result
        assert "src/helper.ts:1" in result and "userId" in result
        assert "snapshot_complete=true" in result
        body = await gateway.invoke("read_file", {"file_path": "src/helper.ts"}, s)
        assert "userId" in body
        assert github.tarball_calls == [("fork/repo", "frozen-head")]
        assert github.content_calls == [("fork/repo", "frozen-head", "src/helper.ts")]
    finally:
        await gateway.cleanup_workspace(s)


async def test_legacy_unavailable_search_is_not_a_negative_match():
    gateway = ToolGateway(
        build_registry(), SnapshotGitHub({"src/caller.ts": "source\n"}, available=False), pipeline_mode="legacy"
    )
    s = state()
    try:
        with pytest.raises(WorkspaceUnavailable, match="pinned-search-unavailable"):
            await gateway.invoke("search_code", {"pattern": "helper"}, s)
    finally:
        await gateway.cleanup_workspace(s)


async def test_legacy_search_reports_partial_scope_and_result_limit():
    github = SnapshotGitHub({f"src/{i:02d}.ts": "target\n" for i in range(13)})
    s = state(files_changed=["src/00.ts"])
    gateway = ToolGateway(build_registry(), github, pipeline_mode="legacy", workspace_max_bytes=84)
    try:
        result = await gateway.invoke("search_code", {"pattern": "target"}, s)
        assert "snapshot_complete=false" in result
        assert "matches_limited=true" in result
        assert len(re.findall(r"(?m)^- src/", result)) == 10
        missing = await gateway.invoke("search_code", {"pattern": "absent"}, s)
        assert "snapshot_complete=false" in missing and "available snapshot" in missing
        references = await ContextEngine(gateway)._find_references(["target", "absent"], s)
        assert all(item["status"] == "partial" for item in references)
        assert references[1]["paths"] == []
        assert all(path.endswith(".ts") and ":" not in path for path in references[0]["paths"])
    finally:
        await gateway.cleanup_workspace(s)


async def test_legacy_search_validates_regex_and_refuses_stale_workspace():
    github = SnapshotGitHub({"src/caller.ts": "target\n"})
    gateway = ToolGateway(build_registry(), github, pipeline_mode="legacy")
    s = state()
    try:
        with pytest.raises(re.error):
            await gateway.invoke("search_code", {"pattern": "["}, s)
        assert github.tarball_calls == []
        await gateway.invoke("search_code", {"pattern": "target"}, s)
        s.head_sha = "different-head"
        with pytest.raises(WorkspaceUnavailable, match="identity-mismatch"):
            await gateway.invoke("search_code", {"pattern": "target"}, s)
    finally:
        await gateway.cleanup_workspace(s)


def test_long_read_keeps_anchor_whole_and_exposes_actual_range():
    lines = [
        f"{n}: " + ("if remaining_time <= 0: break" if n == 339 else "# context " * 8) + "\n" for n in range(219, 460)
    ]
    raw = "".join(lines)
    assert "339:" not in raw[:6000]  # reproduces the old prefix-only behavior
    projected = project_tool_result(
        "read_file",
        {"file_path": "flusher.py", "start_line": 219, "end_line": 459},
        raw,
        limit=6000,
        anchor_file="flusher.py",
        anchor_line=339,
    )
    assert "339: if remaining_time <= 0: break\n" in projected
    assert "tool output incomplete" in projected and "delivered lines=" in projected
    assert len(projected) <= 6000
    assert all(line + "\n" in lines for line in projected.splitlines()[1:])


def test_overlong_single_line_is_explicit_gap_not_sliced_source():
    projected = project_tool_result(
        "read_file",
        {"file_path": "a.py", "start_line": 5},
        "5: " + "x" * 7000,
        limit=6000,
        anchor_file="a.py",
        anchor_line=5,
    )
    assert "evidence gap" in projected and "no partial source line" in projected
    assert "x" * 100 not in projected


def test_saved_flusher_patch_delivers_shutdown_hunk_instead_of_prefix():
    patch = SAVED["flusher_patch"]
    assert "if remaining_time <= 0:" not in patch[:6000]
    projected = project_tool_result(
        "read_diff",
        {"file_path": SAVED["flusher_file"]},
        patch,
        limit=6000,
        anchor_file=SAVED["flusher_file"],
        anchor_line=SAVED["flusher_line"],
    )
    assert "+                if remaining_time <= 0:" in projected
    assert "+                process.terminate()" in projected
    assert "partial_hunk=false" in projected and len(projected) <= 6000


def test_large_diff_replacement_keeps_added_head_anchor_after_many_deleted_lines():
    patch = "@@ -1,200 +1,1 @@\n" + (("-" + "old value " * 20 + "\n") * 200) + "+new_head_anchor()\n"
    result = project_tool_result(
        "read_diff", {"file_path": "a.py"}, patch, limit=6000, anchor_file="a.py", anchor_line=1
    )
    assert "+new_head_anchor()\n" in result
    assert "partial_hunk=true" in result and len(result) <= 6000


async def test_read_diff_can_select_another_hunk_and_preserves_full_cached_patch():
    patch = SAVED["flusher_patch"]
    s = state(file_diffs={SAVED["flusher_file"]: patch})
    gateway = ToolGateway(build_registry(), SnapshotGitHub({}), pipeline_mode="legacy")
    tool = next(t for t in build_reviewer_tools(gateway, s, "escalation_reviewer") if t.name == "read_diff")
    result = await tool.ainvoke({"file_path": SAVED["flusher_file"], "focus_line": 339})
    assert "if remaining_time <= 0:" in result and "omitted_hunks=" in result
    assert s.file_diffs[SAVED["flusher_file"]] == patch
    missing = await tool.ainvoke({"file_path": SAVED["flusher_file"], "focus_line": 100000})
    assert "No matching diff hunk" in missing and "completeness is not established" in missing
    with pytest.raises(ValueError, match="focus_line"):
        await tool.ainvoke({"file_path": SAVED["flusher_file"], "focus_line": 0})


async def test_verification_cache_never_replaces_full_result_with_prefix():
    gate = PublicationGateReviewer(MockChatLLM(), ToolGateway(build_registry(), SnapshotGitHub({})))
    gate._ensure_tools(state())
    text = "x" * 7000 + "\n339: important evidence\n"
    tool = SimpleNamespace(ainvoke=AsyncMock(return_value=text))
    result = await gate._invoke_verification_tool("read_file", {"file_path": "a.py"}, tool)
    assert result == text and "important evidence" in result
    assert not gate._tool_result_cache  # bounded memory, no truncated-success cache entry


@pytest.mark.parametrize("proposed", [False, True])
def test_saved_pagination_files_are_routed_even_after_llm_task_normalization(proposed):
    planner = Planner(MockChatLLM(), build_registry())
    tasks = [ReviewTask(reviewer="correctness_reviewer", files=[SAVED["pagination_target"]], rationale="pagination")]
    merged = planner._merge_tasks(set(), tasks if proposed else [], SAVED["pagination_files"])
    reviewed = {f for t in merged if t.reviewer == "correctness_reviewer" for f in t.files}
    assert SAVED["pagination_target"] in reviewed and SAVED["pagination_template"] in reviewed
    assert detect_language(SAVED["pagination_target"]) == "javascript"


@pytest.mark.parametrize("proposed", [False, True])
def test_large_pr_partitions_correctness_work_instead_of_losing_files_after_32(proposed):
    planner = Planner(MockChatLLM(), build_registry())
    files = [f"src/{i}.ts" for i in range(65)]
    tasks = [ReviewTask(reviewer="correctness_reviewer", files=files[:1], rationale="keep this rationale")]
    tasks = planner._merge_tasks(set(), tasks if proposed else [], files)
    correctness = [t for t in tasks if t.reviewer == "correctness_reviewer"]
    assert [len(t.files) for t in correctness] == [32, 32, 1]
    assert [f for t in correctness for f in t.files] == files
    if proposed:
        assert all(t.rationale == "keep this rationale" for t in correctness)


class DependencyGateLLM:
    """Candidate read -> symbol search -> declaration read -> raw verdict."""

    def __init__(self, *, inconclusive=False):
        self.inconclusive = inconclusive
        self.tool_calls = 0
        self.final_calls = 0

    def bind_tools(self, _tools):
        return SimpleNamespace(ainvoke=self.with_tools)

    async def with_tools(self, messages):
        self.tool_calls += 1
        if self.tool_calls == 1:
            name, args = "read_file", {"file_path": "src/caller.ts", "start_line": 1, "end_line": 20}
        elif self.tool_calls == 2:
            name, args = "search_code", {"pattern": "function refreshOAuthTokens"}
        else:
            assert any("src/helper.ts:1" in str(m.content) for m in messages if isinstance(m, ToolMessage))
            name, args = "read_file", {"file_path": "src/helper.ts", "start_line": 1, "end_line": 20}
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"call-{self.tool_calls}"}])

    async def ainvoke(self, messages):
        self.final_calls += 1
        if self.inconclusive:
            return AIMessage(content=json.dumps({"verdict": "inconclusive", "reason": "Missing caller contract"}))
        assert any(
            "function refreshOAuthTokens(fn, app, userId)" in str(m.content)
            for m in messages
            if isinstance(m, ToolMessage) and m.tool_call_id == "call-3"
        )
        return AIMessage(
            content=json.dumps(
                {
                    "verdict": "confirmed",
                    "confidence": 0.9,
                    "reason": "wrong argument",
                    "evidence_quote": "function refreshOAuthTokens(fn, app, userId) {}",
                }
            )
        )


async def test_default_gate_can_read_discovered_dependency_before_final_verdict(monkeypatch):
    monkeypatch.delenv("REVIEWFORGE_PUBLICATION_GATE_MAX_STEPS", raising=False)
    config = ReviewForgeConfig.load(Path(__file__).resolve().parents[2] / "reviewforge.yaml")
    assert config.publication_gate_max_steps == 4
    github = SnapshotGitHub(
        {
            "src/caller.ts": "refreshOAuthTokens(fn, 'app', credentialId);\n",
            "src/helper.ts": "function refreshOAuthTokens(fn, app, userId) {}\n",
        }
    )
    gateway = ToolGateway(build_registry(), github, pipeline_mode="legacy")
    model = DependencyGateLLM()
    gate = PublicationGateReviewer(model, gateway, max_steps=config.publication_gate_max_steps)
    s = state()
    try:
        result = await gate.escalate(
            Finding(
                file="src/caller.ts",
                line=1,
                severity="warning",
                category="logic-error",
                message="Wrong user argument",
                confidence=0.8,
                status="confirmed",
            ),
            s,
        )
        assert result.status == "confirmed" and result.verified_by == "publication-gate"
        assert model.tool_calls == 3 and model.final_calls == 1
    finally:
        await gateway.cleanup_workspace(s)


async def test_missing_evidence_stays_candidate_without_false_positive_or_approval():
    gateway = ToolGateway(build_registry(), SnapshotGitHub({}), pipeline_mode="legacy")
    model = DependencyGateLLM(inconclusive=True)
    gate = PublicationGateReviewer(model, gateway, max_steps=1)
    finding = Finding(
        file="a.ts",
        line=1,
        severity="warning",
        category="logic-error",
        message="needs context",
        confidence=0.85,
        status="confirmed",
    )
    result = await gate.escalate(finding, state())
    assert result.status == "candidate" and result.verified_by == "publication-gate-inconclusive"
    assert result.confidence == 0.85 and result.verify_reason == "Missing caller contract"


@pytest.mark.parametrize("error", [None, RuntimeError("failed"), asyncio.CancelledError()])
async def test_legacy_releases_search_workspace_on_success_failure_and_cancellation(error):
    driver = object.__new__(Orchestrator)
    driver._pipeline_v4_config = SimpleNamespace(mode="legacy")
    driver._gateway = SimpleNamespace(cleanup_workspace=AsyncMock())
    driver._run_legacy = AsyncMock(side_effect=error, return_value={"status": "completed"})
    s = state()
    if error is None:
        assert await driver.run(s) == {"status": "completed"}
    else:
        with pytest.raises(type(error)):
            await driver.run(s)
    driver._gateway.cleanup_workspace.assert_awaited_once_with(s)
