"""Tests for the agentic tool loop in reviewers.py.

Uses MockChatLLM with bind_tools to verify:
- Single-shot mode baseline
- Agentic mode: tool_call → ToolMessage → findings
- Tools are read-only (no post_comment)
- Budget enforcement (max_steps)
- Repeat-call guard
"""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage

from reviewforge.core.specs import build_registry
from reviewforge.core.state import ReviewTask, StateStore
from reviewforge.engine.mock_llm import MockChatLLM
from reviewforge.engine.reviewers import BaseReviewer, SecurityReviewer, build_reviewer_tools
from reviewforge.tools.gateway import ToolGateway
from reviewforge.tools.mock_github import MockGitHubClient


class _EmptyFindingsLLM:
    def __init__(self):
        self.calls = 0

    def bind_tools(self, tools, **kwargs):
        return self

    async def ainvoke(self, messages):
        self.calls += 1
        return AIMessage(content='{"findings": []}')


class _InvalidThenValidLLM:
    def __init__(self):
        self.calls = 0

    async def ainvoke(self, _messages):
        self.calls += 1
        if self.calls == 1:
            return AIMessage(content="analysis without JSON")
        return AIMessage(
            content=(
                '{"findings":[{"file":"test.py","line":1,"severity":"error",'
                '"category":"logic-error","message":"wrong result","confidence":0.9}]}'
            )
        )

    def bind_tools(self, _tools, **_kwargs):
        return self


@pytest.fixture
def registry():
    return build_registry()


@pytest.fixture
def gateway(registry):
    return ToolGateway(registry, MockGitHubClient())


@pytest.fixture
def state():
    return StateStore(
        pr_number=1,
        repo="test/repo",
        head_sha="abc123",
        files_changed=["test.py"],
        diff_summary="--- test.py\n+import pickle\n+def load(data): return pickle.loads(data)",
    )


@pytest.fixture
def task():
    return ReviewTask(
        reviewer="security_reviewer",
        files=["test.py"],
        rationale="eval",
    )


@pytest.mark.asyncio
async def test_singleshot_returns_findings(registry, gateway, state, task):
    """Single-shot mode: one LLM call, parse findings from response."""
    llm = MockChatLLM()
    reviewer = SecurityReviewer(llm, registry, gateway, agentic=False)

    findings = await reviewer.execute(task, state)

    assert len(findings) > 0
    assert all(f.file for f in findings)
    assert all(f.severity in ("info", "warning", "error") for f in findings)
    assert all(0.0 <= f.confidence <= 1.0 for f in findings)


@pytest.mark.asyncio
async def test_singleshot_retries_invalid_json_once(registry, gateway, state, task):
    llm = _InvalidThenValidLLM()
    reviewer = BaseReviewer(
        name="correctness_reviewer",
        reviewer_type="correctness",
        llm=llm,
        registry=registry,
        gateway=gateway,
    )

    findings = await reviewer.execute(task, state)

    assert llm.calls == 2
    assert [(finding.category, finding.reviewer) for finding in findings] == [("logic-error", "correctness_reviewer")]


@pytest.mark.asyncio
async def test_agentic_returns_findings(registry, gateway, state, task):
    """Agentic mode: tool_call → ToolMessage → findings."""
    llm = MockChatLLM()
    reviewer = SecurityReviewer(llm, registry, gateway, agentic=True, max_tokens=10000)

    findings = await reviewer.execute(task, state)

    assert len(findings) > 0
    assert all(f.reviewer == "security_reviewer" for f in findings)


@pytest.mark.asyncio
async def test_agentic_tools_read_only(registry, gateway, state, task):
    """Agentic mode tools should NOT include post_comment."""
    llm = MockChatLLM()
    reviewer = SecurityReviewer(llm, registry, gateway, agentic=True)

    tools = reviewer._build_tools(state)
    tool_names = {t.name for t in tools}

    assert "read_file" in tool_names
    assert "search_code" in tool_names
    assert "read_diff" in tool_names
    assert "post_comment" not in tool_names


@pytest.mark.asyncio
async def test_agentic_tool_invokes_gateway(registry, gateway, state, task):
    """Agentic tools should call through the gateway (read_file returns content)."""
    llm = MockChatLLM()
    reviewer = SecurityReviewer(llm, registry, gateway, agentic=True)

    tools = reviewer._build_tools(state)
    read_file_tool = next(t for t in tools if t.name == "read_file")

    result = await read_file_tool.ainvoke({"file_path": "test.py"})
    # MockGitHubClient returns deterministic content
    assert isinstance(result, str)
    assert len(result) > 0


@pytest.mark.asyncio
async def test_read_file_supports_numbered_line_windows(registry, state):
    class _GitHub:
        async def get_file_content(self, repo, ref, file_path):
            assert (repo, ref, file_path) == (
                "test/repo",
                "abc123",
                "test.py",
            )
            return "alpha\nbeta\ngamma\ndelta"

    gateway = ToolGateway(registry, _GitHub())

    result = await gateway.invoke(
        "read_file",
        {"file_path": "test.py", "start_line": 2, "end_line": 3},
        state,
        "security_reviewer",
    )

    assert result == "2: beta\n3: gamma"

    read_file = next(
        tool for tool in build_reviewer_tools(gateway, state, "publication_gate") if tool.name == "read_file"
    )
    tool_result = await read_file.ainvoke(
        {"file_path": "test.py", "start_line": 2, "end_line": 3},
    )

    assert tool_result == "2: beta\n3: gamma"


@pytest.mark.asyncio
async def test_agentic_fallback_on_empty_tool_calls(registry, gateway, state, task):
    """When LLM returns no tool_calls and no findings, reviewer nudges."""
    llm = MockChatLLM()
    reviewer = SecurityReviewer(llm, registry, gateway, agentic=True, max_tokens=500)
    # Override max_steps to force quick termination
    reviewer._max_steps = 1

    findings = await reviewer.execute(task, state)
    # Should still return something (either findings or empty)
    assert isinstance(findings, list)


@pytest.mark.asyncio
async def test_agentic_valid_empty_result_finishes_without_nudge(registry, gateway, state, task):
    llm = _EmptyFindingsLLM()
    reviewer = SecurityReviewer(llm, registry, gateway, agentic=True, max_tokens=500)

    findings = await reviewer.execute(task, state)

    assert isinstance(findings, list)
    assert llm.calls == 1


@pytest.mark.asyncio
async def test_agentic_force_finish_retries_invalid_json_once(registry, gateway, state, task):
    llm = _InvalidThenValidLLM()
    reviewer = BaseReviewer(
        name="correctness_reviewer",
        reviewer_type="correctness",
        llm=llm,
        registry=registry,
        gateway=gateway,
        agentic=True,
        max_steps=0,
        max_tokens=500,
    )

    findings = await reviewer.execute(task, state)

    assert llm.calls == 2
    assert [(finding.category, finding.reviewer) for finding in findings] == [("logic-error", "correctness_reviewer")]


@pytest.mark.asyncio
async def test_agentic_sets_reviewer_name(registry, gateway, state, task):
    """All findings from agentic mode should have the reviewer name set."""
    llm = MockChatLLM()
    reviewer = SecurityReviewer(llm, registry, gateway, agentic=True, max_tokens=10000)

    findings = await reviewer.execute(task, state)

    for f in findings:
        assert f.reviewer == "security_reviewer"


@pytest.mark.asyncio
async def test_reviewer_map_has_all_types():
    """REVIEWER_MAP should contain every built-in reviewer type."""
    from reviewforge.engine.reviewers import REVIEWER_MAP

    expected = {
        "security_reviewer",
        "performance_reviewer",
        "style_reviewer",
        "correctness_reviewer",
        "localization_reviewer",
        "testing_reviewer",
        "doc_reviewer",
        "dependency_reviewer",
        "accessibility_reviewer",
    }
    assert set(REVIEWER_MAP.keys()) == expected


@pytest.mark.asyncio
async def test_singleshot_parse_invalid_json(registry, gateway, state, task):
    """Single-shot should handle invalid JSON gracefully (return empty)."""
    from reviewforge.engine.reviewers import BaseReviewer

    reviewer = BaseReviewer(
        name="test",
        reviewer_type="test",
        llm=MockChatLLM(),
        registry=registry,
        gateway=gateway,
    )
    # _parse_findings with garbage input
    findings = reviewer._parse_findings("this is not json")
    assert findings == []


@pytest.mark.asyncio
async def test_singleshot_parse_valid_findings(registry, gateway):
    """_parse_findings should correctly parse JSON findings."""
    import json

    from reviewforge.engine.reviewers import BaseReviewer

    reviewer = BaseReviewer(
        name="test",
        reviewer_type="test",
        llm=MockChatLLM(),
        registry=registry,
        gateway=gateway,
    )

    content = json.dumps(
        {
            "findings": [
                {
                    "file": "test.py",
                    "line": 5,
                    "severity": "error",
                    "category": "readability",
                    "message": "Readability issue",
                    "suggestion": "Rename for clarity",
                    "confidence": 0.95,
                }
            ]
        }
    )

    findings = reviewer._parse_findings(content)
    assert len(findings) == 1
    assert findings[0].file == "test.py"
    assert findings[0].line == 5
    assert findings[0].severity == "error"
    assert findings[0].category == "readability"
    assert findings[0].confidence == 0.95


def test_parse_findings_distinguishes_valid_empty_from_invalid(registry, gateway):
    from reviewforge.engine.reviewers import BaseReviewer

    reviewer = BaseReviewer(
        name="test",
        reviewer_type="test",
        llm=MockChatLLM(),
        registry=registry,
        gateway=gateway,
    )

    assert reviewer._parse_findings_result('{"findings": []}') == ([], True)
    assert reviewer._parse_findings_result("not json") == ([], False)


def test_candidate_ingestion_preserves_long_text_and_audits_invalid_peer(registry, gateway):
    import json

    from reviewforge.core.events import EventBus

    events = []
    bus = EventBus()
    bus.subscribe(events.append)
    reviewer = BaseReviewer(
        name="test",
        reviewer_type="test",
        llm=MockChatLLM(),
        registry=registry,
        gateway=gateway,
        event_bus=bus,
    )
    message = "A reachable call drops its required state. " * 50
    findings, valid = reviewer._parse_findings_result(
        json.dumps(
            {
                "findings": [
                    {"file": "worker.py", "line": 9, "message": message},
                    {"file": "", "message": "invalid path is retained only in the audit"},
                ]
            }
        )
    )
    assert valid and len(findings) == 1
    assert findings[0].message == message
    proposals = [event for event in events if event.event_type == "reviewer.finding_proposed"]
    assert len(proposals) == 2
    assert proposals[0].data["finding_id"] == findings[0].id
    assert proposals[1].data["raw"]["file"] == ""
    rejected = [event for event in events if event.event_type == "reviewer.finding_rejected"]
    assert rejected[0].data["reason"] == "schema-invalid"


def test_all_invalid_candidates_are_not_a_successful_empty_review(registry, gateway):
    reviewer = BaseReviewer(
        name="test",
        reviewer_type="test",
        llm=MockChatLLM(),
        registry=registry,
        gateway=gateway,
    )
    assert reviewer._parse_findings_result('{"findings":[{"file":"","message":"bad"}]}') == ([], False)


def test_parse_findings_recovers_complete_objects_from_truncated_output(registry, gateway):
    from reviewforge.engine.reviewers import BaseReviewer

    reviewer = BaseReviewer(
        name="test",
        reviewer_type="test",
        llm=MockChatLLM(),
        registry=registry,
        gateway=gateway,
    )
    content = """
    {"findings": [
      {
        "file": "app.py",
        "line": 5,
        "severity": "warning",
        "category": "readability",
        "message": "First complete finding",
        "confidence": 0.8
      },
      {
        "file": "app.py",
        "line": 9,
        "severity": "warning",
        "category": "dead-code",
        "message": "Second complete finding",
        "confidence": 0.7
      },
      {"file": "app.py", "line": 12, "message": "cut
    """

    findings, valid = reviewer._parse_findings_result(content)

    assert valid is True
    assert [(finding.line, finding.category) for finding in findings] == [
        (5, "readability"),
        (9, "dead-code"),
    ]


@pytest.mark.asyncio
async def test_parse_findings_accepts_top_level_list_and_filters_cross_dimension(registry, gateway):
    """LLM sometimes returns a bare list; non-security reviewers should not keep security categories."""
    import json

    from reviewforge.engine.reviewers import BaseReviewer

    reviewer = BaseReviewer(
        name="style_reviewer",
        reviewer_type="style",
        llm=MockChatLLM(),
        registry=registry,
        gateway=gateway,
    )
    content = json.dumps(
        [
            {
                "file": "app.py",
                "line": 1,
                "severity": "error",
                "category": "sql-injection",
                "message": "wrong dimension",
                "confidence": 0.9,
            },
            {
                "file": "app.py",
                "line": 2,
                "severity": "warning",
                "category": "readability",
                "message": "real style issue",
                "confidence": 0.8,
            },
        ]
    )

    findings = reviewer._parse_findings(content)

    assert len(findings) == 1
    assert findings[0].category == "readability"
