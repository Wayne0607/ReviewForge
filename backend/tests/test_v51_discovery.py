import asyncio
import copy
import json
import re
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from test_martian_runner import runner  # noqa: F401

from reviewforge.core.config import DiscoveryConfig, ModelProfile, ReviewForgeConfig
from reviewforge.core.database import Database
from reviewforge.core.runtime import LLMRuntimeManager
from reviewforge.core.specs import build_registry
from reviewforge.core.state import ReviewTask, StateStore
from reviewforge.engine.contract_discovery import ContractDiscovery
from reviewforge.engine.discovery_context import DiscoveryContextBuilder
from reviewforge.engine.orchestrator import _split_oversized_correctness_tasks
from reviewforge.engine.reviewers import BaseReviewer
from reviewforge.tools.gateway import ToolGateway

OLD = "def calculate(value):\n    return value + 1\n"
NEW = "def calculate(value):\n    return value - 1\n"
PATCH = "@@ -1,2 +1,2 @@\n def calculate(value):\n-    return value + 1\n+    return value - 1"


class Gateway:
    def __init__(self):
        self.reads = []

    async def invoke(self, tool, args, state, agent_name=""):
        self.reads.append((tool, copy.deepcopy(args)))
        if tool == "read_diff":
            return PATCH
        if tool == "search_code":
            return "[search scope: snapshot_complete=false; matches_limited=true]\nNo matches"
        return OLD if args.get("side") == "base" else NEW


class Model:
    model_name = "deepseek-v4.1-flash"
    openai_api_base = "https://example.test/v1"
    temperature = 0

    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def bind_tools(self, tools, **kwargs):
        return self

    async def ainvoke(self, chat):
        self.requests.append(copy.deepcopy(chat))
        answer = next(self.responses)
        if isinstance(answer, BaseException):
            raise answer
        return answer(chat) if callable(answer) else answer


def state_and_task():
    state = StateStore(
        repo="owner/repo",
        pr_number=7,
        head_sha="a" * 40,
        base_sha="b" * 40,
        head_repo="fork/repo",
        files_changed=["app.py"],
    )
    return state, ReviewTask(id="scope-1", reviewer="correctness_reviewer", files=["app.py"])


def reviewer(model, gateway=None):
    return BaseReviewer("correctness_reviewer", "correctness", model, build_registry(), gateway or Gateway())


def final(**extra):
    return AIMessage(
        content=json.dumps({"findings": [], "unresolved": [], "summary": "Compared arithmetic contract", **extra})
    )


def candidate_call(chat):
    source = re.search(r"source_[a-f0-9]{24}", chat[0].content)[0]
    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": "submit-1",
                "name": "submit_candidate",
                "args": {
                    "key": "arithmetic",
                    "candidate": {
                        "file": "app.py",
                        "line": 2,
                        "severity": "error",
                        "category": "correctness",
                        "message": "FIRST_PASS_ONLY: positive inputs produce a smaller result",
                        "confidence": 0.8,
                    },
                    "evidence_ids": [source],
                },
            }
        ],
    )


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "review.db")
    await database.connect()
    await database.create_run("run", "owner/repo", 7, "a" * 40, "b" * 40)
    yield database
    await database.close()


async def test_dual_side_originals_reach_model_and_empty_finish_is_explicit():
    state, task = state_and_task()
    gateway = Gateway()
    model = Model([final()])
    result = await ContractDiscovery(reviewer(model, gateway), DiscoveryConfig(supplemental=False)).run(task, state)
    assert result.completed
    prompt = model.requests[0][0].content
    assert "value + 1" in prompt and "value - 1" in prompt
    assert '"repo": "fork/repo"' in prompt and '"repo": "owner/repo"' in prompt
    assert '"side": "base"' in prompt and '"side": "head"' in prompt
    assert [args["side"] for name, args in gateway.reads if name == "read_file"] == ["base", "head"]


async def test_saved_candidate_survives_later_provider_failure_and_zero_call_restart(db):
    state, task = state_and_task()
    config = DiscoveryConfig(supplemental=False)
    model = Model([candidate_call, RuntimeError("provider unavailable")])
    result = await ContractDiscovery(reviewer(model), config, db, "run").run(task, state)
    assert not result.completed and len(result.findings) == 1
    restarted = Model([AssertionError("restart must not spend another request")])
    restored = await ContractDiscovery(reviewer(restarted), config, db, "run").run(task, state)
    assert restored.findings[0].id == result.findings[0].id
    assert not restarted.requests
    assert not restored.completed


async def test_budget_limit_is_partial_and_does_not_force_an_extra_model_call(db):
    state, task = state_and_task()
    model = Model([candidate_call, AssertionError("must stop at budget")])
    result = await ContractDiscovery(reviewer(model), DiscoveryConfig(max_steps=1, supplemental=False), db, "run").run(
        task, state
    )
    assert not result.completed and len(result.findings) == 1
    assert len(model.requests) == 1


async def test_crash_after_saved_response_replays_pending_tool_without_repeating_request(db, monkeypatch):
    state, task = state_and_task()
    original = db.save_discovery_session
    cancelled = False

    async def interrupt(run_id, task_id, pass_name, session):
        nonlocal cancelled
        await original(run_id, task_id, pass_name, session)
        if session["steps"] == 1 and not cancelled:
            cancelled = True
            raise asyncio.CancelledError

    monkeypatch.setattr(db, "save_discovery_session", interrupt)
    first = Model([candidate_call])
    config = DiscoveryConfig(supplemental=False)
    with pytest.raises(asyncio.CancelledError):
        await ContractDiscovery(reviewer(first), config, db, "run").run(task, state)
    second = Model([final()])
    result = await ContractDiscovery(reviewer(second), config, db, "run").run(task, state)
    assert result.completed and len(result.findings) == 1
    assert len(first.requests) == len(second.requests) == 1
    session = await db.load_discovery_session("run", task.id, "primary")
    assert len(session["hypotheses"]["arithmetic"]) == 1
    assert [item["type"] for item in session["chat"] if item["type"] != "human"] == ["system", "ai", "tool", "ai"]


async def test_changed_snapshot_cannot_reuse_saved_candidates(db):
    state, task = state_and_task()
    config = DiscoveryConfig(supplemental=False)
    await ContractDiscovery(reviewer(Model([final()])), config, db, "run").run(task, state)
    state.base_sha = "c" * 40
    with pytest.raises(ValueError, match="binding mismatch"):
        await ContractDiscovery(reviewer(Model([AssertionError()])), config, db, "run").run(task, state)


async def test_independent_pass_does_not_receive_primary_findings_or_history(db):
    state, task = state_and_task()
    task.files.append("second.py")
    state.files_changed.append("second.py")
    model = Model([candidate_call, final(), final()])
    result = await ContractDiscovery(reviewer(model), DiscoveryConfig(), db, "run").run(task, state)
    assert result.completed and result.passes == 2 and len(result.findings) == 1
    assert not any(message.type in {"ai", "tool"} for message in model.requests[-1])
    assert "FIRST_PASS_ONLY" not in str(model.requests[-1])
    assert "Independently inspect" in model.requests[-1][0].content


async def test_private_question_cannot_disappear_in_empty_finish():
    state, task = state_and_task()
    question = AIMessage(
        content="",
        tool_calls=[
            {
                "id": "q",
                "name": "save_hypothesis",
                "args": {
                    "key": "consumer",
                    "question": "Does the consumer require positive output?",
                    "next_evidence": "read caller",
                },
            }
        ],
    )
    result = await ContractDiscovery(reviewer(Model([question, final()])), DiscoveryConfig(supplemental=False)).run(
        task, state
    )
    assert not result.completed and "read caller" in str(result.gaps)


@pytest.mark.parametrize("message", [AIMessage(content="[]"), AIMessage(content='{"findings": []}')])
async def test_incomplete_protocol_does_not_become_successful_empty_review(message):
    state, task = state_and_task()
    result = await ContractDiscovery(reviewer(Model([message])), DiscoveryConfig(supplemental=False)).run(task, state)
    assert not result.completed


async def test_omitted_changed_originals_prevent_all_clear_even_when_model_says_finished():
    state, task = state_and_task()
    result = await ContractDiscovery(
        reviewer(Model([final()])), DiscoveryConfig(context_chars=1, supplemental=False)
    ).run(task, state)
    assert not result.completed and "Undelivered" in str(result.gaps)


async def test_context_builder_keeps_file_tail_and_rename_sides():
    state, task = state_and_task()
    task.files = [f"file{i}.py" for i in range(33)]
    state.files_changed = list(task.files)
    state.file_changes["file0.py"] = SimpleNamespace(status="renamed", previous_path="old0.py")
    gateway = Gateway()
    bundle = await DiscoveryContextBuilder(gateway, max_chars=200000, max_relations=1).build(task, state)
    assert any(row["path"] == "file32.py" for row in bundle.sources.values())
    assert any(row["path"] == "old0.py" and row["side"] == "base" for row in bundle.sources.values())
    assert any(row["path"] == "file0.py" and row["side"] == "head" for row in bundle.sources.values())


def test_discovery_slicing_preserves_all_files_and_existing_baseline_default():
    state, task = state_and_task()
    task.files = [f"file{i}.py" for i in range(37)]
    chunks = _split_oversized_correctness_tasks([task], {}, max_files=4)
    assert [path for chunk in chunks for path in chunk.files] == task.files
    assert max(len(chunk.files) for chunk in chunks) == 4
    assert max(len(chunk.files) for chunk in _split_oversized_correctness_tasks([task], {})) > 4


def test_production_factory_rejects_retired_v4_before_building_runtime():
    cfg = ReviewForgeConfig()
    cfg.pipeline_v4.mode = "review_delivery"
    manager = LLMRuntimeManager(
        config=cfg, github=None, event_bus=None, db=None, custom_agent_store=None, mock_mode=True
    )
    with pytest.raises(ValueError, match="retired"):
        manager.build(cfg.llm)


def test_production_factory_rejects_mixed_models_even_when_global_model_is_fixed():
    cfg = ReviewForgeConfig()
    cfg.discovery = DiscoveryConfig(enabled=True)
    cfg.llm.model = "deepseek-v4.1-flash"
    cfg.llm.profiles["accurate"] = ModelProfile(model="another-model")
    manager = LLMRuntimeManager(
        config=cfg, github=None, event_bus=None, db=None, custom_agent_store=None, mock_mode=False
    )
    with pytest.raises(ValueError, match="fixed DeepSeek"):
        manager.build(cfg.llm)


async def test_gateway_reads_base_from_target_and_head_from_fork():
    state, _task = state_and_task()
    requests = []

    class GitHub:
        async def get_file_content(self, repo, sha, path):
            requests.append((repo, sha, path))
            return OLD if sha == state.base_sha else NEW

    gateway = ToolGateway(build_registry(), GitHub(), pipeline_mode="legacy")
    assert "+ 1" in await gateway.invoke("read_file", {"file_path": "old.py", "side": "base"}, state)
    assert "- 1" in await gateway.invoke("read_file", {"file_path": "app.py"}, state)
    assert requests == [(state.repo, state.base_sha, "old.py"), (state.head_repo, state.head_sha, "app.py")]
    with pytest.raises(ValueError, match="side"):
        await gateway.invoke("read_file", {"file_path": "app.py", "side": "latest"}, state)


async def test_selected_dependency_function_actually_reaches_first_request():
    state, task = state_and_task()

    class Dependencies(Gateway):
        async def invoke(self, tool, args, state, agent_name=""):
            if tool == "search_code":
                return "- dependencies.py:1\n1: def fetch():"
            if tool == "read_file" and args["file_path"] == "dependencies.py":
                return "def fetch():\n    return 'DEPENDENCY_CONTRACT'\n"
            return await super().invoke(tool, args, state, agent_name)

    model = Model([final()])
    result = await ContractDiscovery(reviewer(model, Dependencies()), DiscoveryConfig(supplemental=False)).run(
        task, state
    )
    assert result.completed
    assert "DEPENDENCY_CONTRACT" in model.requests[0][0].content


async def test_orchestrator_keeps_discovery_partial_in_task_health(monkeypatch):
    from unittest.mock import AsyncMock

    from reviewforge.core.events import EventBus
    from reviewforge.engine.mock_llm import MockChatLLM
    from reviewforge.engine.orchestrator import Orchestrator
    from reviewforge.tools.mock_github import MockGitHubClient

    state, task = state_and_task()
    state.file_diffs = {"app.py": PATCH}
    registry = build_registry()
    github = MockGitHubClient()
    monkeypatch.setattr(github, "get_file_content", AsyncMock(return_value=NEW))
    gateway = ToolGateway(registry, github, pipeline_mode="legacy")
    monkeypatch.setattr(gateway, "_search_code", AsyncMock(return_value="No matches in available snapshot"))
    gateway._handlers["search_code"] = gateway._search_code
    model = Model(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "read-1",
                        "name": "read_file",
                        "args": {"file_path": "app.py", "side": "base"},
                    }
                ],
            )
        ]
    )
    orchestrator = Orchestrator(
        registry=registry,
        gateway=gateway,
        event_bus=EventBus(),
        planner_llm=MockChatLLM(),
        reviewer_llm=model,
        calibrator_llm=MockChatLLM(),
        discovery_config=DiscoveryConfig(enabled=True, max_steps=1, supplemental=False),
    )
    monkeypatch.setattr(orchestrator._planner, "plan", AsyncMock(return_value=[task]))
    monkeypatch.setattr(orchestrator._context_engine, "build", AsyncMock(return_value={}))
    result = await orchestrator.run(state)
    assert result["status"] == "partial" and result["tasks_failed"] == 1
    assert state.get_task(task.id).status == "failed"
    assert "discovery partial" in state.get_task(task.id).error
    assert len(model.requests) == 1
    assert result["discovery"]["partial_tasks"] == 1
    assert result["discovery"]["unknown_usage_responses"] == 1


async def test_benchmark_runtime_enables_the_same_discovery_strategy(runner, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setenv("GITHUB_TOKEN", "test-placeholder")
    monkeypatch.setenv("LLM_API_KEY", "test-placeholder")
    monkeypatch.setenv("REVIEWFORGE_SETTINGS_DIR", str(tmp_path))
    orchestrator, database, github = await runner._build_runtime(
        tmp_path, "deepseek-v4.1-flash", pipeline="legacy", llm_min_interval=0
    )
    try:
        assert orchestrator._discovery_config.enabled
        agent = orchestrator._create_reviewer("correctness_reviewer")
        assert agent._contract_discovery is not None
        assert agent._discovery_model["model"] == "deepseek-v4.1-flash"
    finally:
        await database.close()
        await github.close()


@pytest.mark.parametrize("mode", ["shadow", "hypothesis", "review_v42", "review_delivery"])
def test_public_benchmark_cli_rejects_retired_modes_before_running(runner, monkeypatch, capfd, mode):  # noqa: F811
    monkeypatch.setattr(
        "sys.argv", ["benchmark", "--workload", "unused.json", "--output", "unused-out.json", "--pipeline", mode]
    )
    with pytest.raises(SystemExit) as stopped:
        runner.main()
    assert stopped.value.code == 2
    error = capfd.readouterr().err
    assert "retired" in error or ("invalid choice" in error and mode in error)


async def test_later_same_key_proposal_cannot_erase_an_incrementally_saved_candidate(db):
    state, task = state_and_task()

    def overwrite(chat):
        message = candidate_call(chat)
        message.tool_calls[0]["id"] = "submit-2"
        message.tool_calls[0]["args"]["candidate"]["message"] = "A different claim using an already saved key"
        return message

    model = Model([candidate_call, overwrite, RuntimeError("interrupted")])
    result = await ContractDiscovery(reviewer(model), DiscoveryConfig(supplemental=False), db, "run").run(task, state)
    assert len(result.findings) == 1
    assert result.findings[0].message.startswith("FIRST_PASS_ONLY")
    assert not result.completed
    assert any("immutable" in str(message.content) for message in model.requests[-1])
