"""Regressions for the actual weak-six failure modes, without golden prompts."""

import asyncio
import copy
import json
import threading
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage, messages_from_dict
from test_v51_discovery import Gateway, Model, candidate_call, db, final, reviewer, state_and_task  # noqa: F401

from reviewforge.core.config import DiscoveryConfig
from reviewforge.engine import discovery_context, symbol_extractor
from reviewforge.engine.contract_discovery import ContractDiscovery
from reviewforge.engine.discovery_context import DiscoveryContextBuilder


def assessment(*, finished=False, candidates=None, hypotheses=None, unresolved=None):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": "assessment",
                "name": "record_assessment",
                "args": {
                    "summary": "Compared changed arithmetic with its positive-input contract",
                    "candidates": candidates or [],
                    "hypotheses": hypotheses or [],
                    "unresolved": unresolved or [],
                    "finished": finished,
                },
            }
        ],
    )


class BoundModel(Model):
    def __init__(self, responses):
        super().__init__(responses)
        self.bindings = []

    def bind_tools(self, tools, **kwargs):
        self.bindings.append(
            {
                "options": copy.deepcopy(kwargs),
                "schemas": {tool.name: tool.args_schema.model_json_schema() for tool in tools},
            }
        )
        return self


async def test_gap_fanout_does_not_escape_full_projection_budget_or_lose_scope():
    state, task = state_and_task()
    state.files_changed = task.files = ["settings.ts"]
    raw = "\n".join(f'  setting_{i}: "value_{i}",' for i in range(600))

    class Large(Gateway):
        async def invoke(self, tool, args, state, agent_name=""):
            if tool == "read_diff":
                return "@@ -0,0 +1,600 @@\n" + "\n".join("+" + line for line in raw.splitlines())
            if tool == "search_code":
                return "No matches"
            return raw

    bundle = await DiscoveryContextBuilder(Large(), max_chars=24000).build(task, state)
    assert len(bundle.render()) <= 24000
    assert bundle.scope["changed_ranges"]["settings.ts"]["head"] == list(range(1, 601))
    delivered = json.loads(bundle.render())["sources"]
    assert set(bundle.sources) == set(delivered)
    assert len(bundle.gaps) < 10


async def test_closing_assessment_keeps_real_candidate_inside_existing_step_limit(db):  # noqa: F811
    state, task = state_and_task()

    def last(chat):
        proposal = candidate_call(chat).tool_calls[0]["args"]
        return assessment(finished=True, candidates=[proposal])

    read = AIMessage(
        content="", tool_calls=[{"id": "read", "name": "read_file", "args": {"file_path": "app.py", "side": "base"}}]
    )
    model = BoundModel([assessment(), read, last])
    result = await ContractDiscovery(reviewer(model), DiscoveryConfig(max_steps=3, supplemental=False), db, "run").run(
        task, state
    )
    assert result.completed and len(result.findings) == 1
    assert len(model.requests) == 3
    assert [binding["options"].get("tool_choice") for binding in model.bindings] == [
        "record_observation",
        None,
        "record_assessment",
    ]
    candidate_schema = model.bindings[0]["schemas"]["submit_candidate"]
    fields = candidate_schema["$defs"]["DiscoveryCandidate"]["properties"]
    assert {"file", "line", "message", "severity", "confidence"} <= fields.keys()
    assert fields["severity"]["enum"] == ["info", "warning", "error"]
    restored = BoundModel([AssertionError("completed restart cannot request again")])
    again = await ContractDiscovery(
        reviewer(restored), DiscoveryConfig(max_steps=3, supplemental=False), db, "run"
    ).run(task, state)
    assert again.findings[0].id == result.findings[0].id and not restored.requests


async def test_unfinished_closing_retains_question_and_does_not_repeat_failed_pass(db):  # noqa: F811
    state, task = state_and_task()
    task.files.append("second.py")
    state.files_changed.append("second.py")
    model = BoundModel(
        [
            assessment(
                hypotheses=[
                    {
                        "key": "positive",
                        "question": "Does the caller require positive output?",
                        "next_evidence": "Read the consumer",
                    }
                ],
                unresolved=["Caller contract not checked"],
            )
        ]
    )
    result = await ContractDiscovery(reviewer(model), DiscoveryConfig(max_steps=1), db, "run").run(task, state)
    assert not result.completed and result.passes == 1 and len(model.requests) == 1
    assert "Caller contract" in str(result.gaps) and "positive" in str(result.gaps)
    saved = await db.load_discovery_session("run", task.id, "primary")
    assert saved["hypotheses"]["positive"][0]["next_evidence"] == "Read the consumer"


async def test_current_assessment_required_at_close_cannot_reuse_prior_all_clear():
    state, task = state_and_task()
    model = BoundModel(
        [
            assessment(),
            AIMessage(content="", tool_calls=[{"id": "wrong", "name": "read_file", "args": {"file_path": "app.py"}}]),
        ]
    )
    result = await ContractDiscovery(reviewer(model), DiscoveryConfig(max_steps=2, supplemental=False)).run(task, state)
    assert not result.completed and "not accepted" in str(result.gaps)


async def test_restart_before_closing_request_still_obtains_final_assessment(db):  # noqa: F811
    state, task = state_and_task()
    config = DiscoveryConfig(max_steps=1, supplemental=False)
    model = BoundModel([assessment(finished=True)])
    discovery = ContractDiscovery(reviewer(model), config, db, "run")
    binding = discovery._binding(task, state)
    bundle = await DiscoveryContextBuilder(Gateway()).build(task, state)
    session = discovery._new_session(binding, bundle, "primary")
    session.update(closing_requested=True, pending_phase="closing")
    await discovery._save(task.id, "primary", session)
    result = await discovery.run(task, state)
    assert result.completed and len(model.requests) == 1


async def test_duplicate_reads_reuse_original_receipt_without_expanding_history_body():
    state, task = state_and_task()
    gateway = Gateway()

    def read(ident):
        return AIMessage(
            content="",
            tool_calls=[{"id": ident, "name": "read_file", "args": {"file_path": "app.py", "side": "base"}}],
        )

    model = BoundModel([assessment(), read("one"), read("two"), final()])
    result = await ContractDiscovery(reviewer(model, gateway), DiscoveryConfig(supplemental=False)).run(task, state)
    assert result.completed
    assert sum(tool == "read_file" and args.get("side") == "base" for tool, args in gateway.reads) == 2
    assert any("Already delivered" in str(message.content) for message in model.requests[-1])


async def test_symbol_parsing_yields_shared_event_loop(monkeypatch):
    state, task = state_and_task()
    entered, release = threading.Event(), threading.Event()
    original = discovery_context._definitions

    def held(raw, path):
        entered.set()
        assert release.wait(2), "parser blocked the asyncio main thread"
        return original(raw, path)

    monkeypatch.setattr(discovery_context, "_definitions", held)
    work = asyncio.create_task(DiscoveryContextBuilder(Gateway()).build(task, state))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        release.set()
        await work
    finally:
        release.set()


def test_body_braces_do_not_reparse_ever_growing_typescript_signature(monkeypatch):
    original = symbol_extractor._typescript_type_literal_brace
    calls = []

    def tracked(prefix):
        calls.append(len(prefix))
        return original(prefix)

    monkeypatch.setattr(symbol_extractor, "_typescript_type_literal_brace", tracked)
    raw = "function scan(): number {\n" + "\n".join("if (flag) { consume(); }" for _ in range(1000)) + "\n}"
    symbols = symbol_extractor.extract_definitions(raw, "scan.ts")
    scan = next(s for s in symbols if s.name == "scan")
    assert scan.end_line == 1002
    assert calls == [len(": number ")]


@pytest.mark.parametrize("case", [0, 1])
async def test_saved_real_length_responses_recover_without_executing_fragments(db, case):  # noqa: F811
    state, task = state_and_task()
    rows = json.loads((Path(__file__).parent / "fixtures/v51_truncated_assessments.json").read_bytes())
    truncated = messages_from_dict([rows[case]["message"]])[0]
    model = BoundModel([truncated, assessment(finished=True)])
    config = DiscoveryConfig(max_steps=3, supplemental=False)
    result = await ContractDiscovery(reviewer(model), config, db, "run").run(task, state)
    assert result.completed and result.requests == 2
    assert not result.findings
    assert model.bindings[1]["options"]["tool_choice"] == "record_assessment"
    for call in truncated.invalid_tool_calls:
        receipts = [m for m in model.requests[1] if isinstance(m, ToolMessage) and m.tool_call_id == call["id"]]
        assert len(receipts) == 1 and "not executed" in receipts[0].content
    restored = BoundModel([AssertionError("terminal restart must not request again")])
    again = await ContractDiscovery(reviewer(restored), config, db, "run").run(task, state)
    assert again.completed and not restored.requests


async def test_truncation_at_step_limit_remains_partial_without_extending_budget():
    state, task = state_and_task()
    truncated = AIMessage(content="", response_metadata={"finish_reason": "length"})
    model = BoundModel([truncated])
    result = await ContractDiscovery(reviewer(model), DiscoveryConfig(max_steps=1, supplemental=False)).run(task, state)
    assert not result.completed and len(model.requests) == 1
    assert "budget" in str(result.gaps)


async def test_initial_finished_with_answerable_question_keeps_read_phase_available():
    state, task = state_and_task()
    read = AIMessage(
        content="", tool_calls=[{"id": "read", "name": "read_file", "args": {"file_path": "app.py", "side": "base"}}]
    )
    model = BoundModel(
        [assessment(finished=True, unresolved=["Check the base arithmetic"]), read, assessment(finished=True)]
    )
    result = await ContractDiscovery(reviewer(model), DiscoveryConfig(max_steps=3, supplemental=False)).run(task, state)
    assert result.completed and len(model.requests) == 3
    assert model.bindings[1]["options"].get("tool_choice") is None
    assert any("All read tools" in str(m.content) for m in model.requests[1])


@pytest.mark.parametrize("kind", ["truncated", "unfinished"])
async def test_restart_before_recovery_request_does_not_duplicate_receipts_or_instruction(db, kind):  # noqa: F811
    state, task = state_and_task()
    config = DiscoveryConfig(max_steps=3, supplemental=False)
    if kind == "truncated":
        rows = json.loads((Path(__file__).parent / "fixtures/v51_truncated_assessments.json").read_bytes())
        first = messages_from_dict([rows[1]["message"]])[0]
    else:
        first = assessment(finished=True, unresolved=["Read the arithmetic consumer"])
    model = BoundModel([first, asyncio.CancelledError()])
    with pytest.raises(asyncio.CancelledError):
        await ContractDiscovery(reviewer(model), config, db, "run").run(task, state)
    restored = BoundModel([assessment(finished=True)])
    result = await ContractDiscovery(reviewer(restored), config, db, "run").run(task, state)
    assert result.completed and len(restored.requests) == 1
    history = restored.requests[0]
    if kind == "truncated":
        ident = first.invalid_tool_calls[0]["id"]
        assert sum(isinstance(m, ToolMessage) and m.tool_call_id == ident for m in history) == 1
        assert sum("Your response hit the output limit" in str(m.content) for m in history) == 1
    else:
        assert sum("All read tools" in str(m.content) for m in history) == 1


async def test_truncation_recovery_uses_closing_budget_instead_of_256_token_residual(monkeypatch):
    state, task = state_and_task()
    rows = json.loads((Path(__file__).parent / "fixtures/v51_truncated_assessments.json").read_bytes())
    truncated = messages_from_dict([rows[0]["message"]])[0]
    monkeypatch.setattr(
        "reviewforge.engine.contract_discovery.forecast_input",
        lambda chat, tools, session: 2000 if session["steps"] == 0 else 17000,
    )
    model = BoundModel([truncated, assessment(finished=True)])
    result = await ContractDiscovery(
        reviewer(model), DiscoveryConfig(max_steps=3, max_tokens=40000, supplemental=False)
    ).run(task, state)
    assert result.completed and len(model.requests) == 2
    assert model.bindings[1]["options"]["max_tokens"] == 40000 - 16451 - 17000


def test_native_reasoning_history_counts_toward_next_input_admission():
    from reviewforge.engine.discovery_protocol import forecast_input, request_phase

    config = DiscoveryConfig(max_tokens=40000)
    session = {"steps": 1, "tokens": 16451, "input_tokens_per_char": 0.25}
    visible = [HumanMessage(content="a" * 27000), AIMessage(content="")]
    native = [
        HumanMessage(content="a" * 27000),
        AIMessage(content="", additional_kwargs={"reasoning_content": "b" * 36500}),
    ]
    assert forecast_input(native, [], session) > forecast_input(visible, [], session) + 9000
    assert request_phase(session, config, forecast_input(visible, [], session)) == "investigation"
    assert request_phase(session, config, forecast_input(native, [], session)) == "closing"
    assert config.max_tokens - session["tokens"] - forecast_input(native, [], session) > 2000
