"""Incremental investigation closure; reading is distinct from answering."""

import json
import re

from langchain_core.messages import AIMessage
from test_v51_discovery import NEW, Model, final, reviewer, state_and_task

from reviewforge.core.config import DiscoveryConfig
from reviewforge.engine.contract_discovery import ContractDiscovery
from reviewforge.engine.discovery_context import source_record


def action(name, arguments, identity):
    return AIMessage(content="", tool_calls=[{"name": name, "args": arguments, "id": identity}])


def question():
    return action(
        "save_hypothesis",
        {
            "key": "return-contract",
            "question": "Is the result consumed with the same contract?",
            "next_evidence": "Read the consumer's field access",
        },
        "save",
    )


async def test_answered_question_can_close_before_final_assessment_without_repeating_all_notes():
    s, task = state_and_task()

    def close(chat):
        identity = re.search(r"source_[a-f0-9]{24}", chat[0].content)[0]
        return action(
            "resolve_hypothesis",
            {"key": "return-contract", "judgment": "The caller and declaration agree.", "evidence_ids": [identity]},
            "close",
        )

    model = Model([question(), close, final()])
    result = await ContractDiscovery(reviewer(model), DiscoveryConfig(supplemental=False)).run(task, s)
    assert result.completed and not result.findings
    receipt = json.loads(model.requests[2][-1].content)
    assert receipt["resolved"] == "return-contract" and receipt["open_questions"] == []


async def test_missing_read_does_not_close_question_and_failure_reports_exact_recovery_target():
    s, task = state_and_task()
    read = action(
        "read_for_hypothesis",
        {"key": "return-contract", "tool": "search_code", "arguments": {"pattern": "consumer"}},
        "read",
    )
    model = Model([question(), read, RuntimeError("provider unavailable")])
    result = await ContractDiscovery(reviewer(model), DiscoveryConfig(supplemental=False)).run(task, s)
    assert not result.completed and not result.findings
    assert any("return-contract" in gap and "consumer's field access" in gap for gap in result.gaps)


async def test_final_assessment_cannot_hide_open_questions_behind_finished_true():
    s, task = state_and_task()
    assessment = action(
        "record_assessment",
        {
            "summary": "Read the scope",
            "candidates": [],
            "hypotheses": [],
            "unresolved": [],
            "finished": True,
        },
        "finish",
    )
    model = Model([question(), assessment, final()])
    result = await ContractDiscovery(reviewer(model), DiscoveryConfig(supplemental=False)).run(task, s)
    assert not result.completed
    receipt = json.loads(model.requests[2][-1].content)
    assert receipt["finished"] is False and receipt["open_questions"][0]["key"] == "return-contract"


async def test_same_batch_read_cannot_support_a_candidate_before_a_model_receives_it():
    s, task = state_and_task()
    identity, _ = source_record(s, "helper.py", "head", 1, len(NEW.splitlines()), NEW)
    premature = AIMessage(
        content="",
        tool_calls=[
            {"name": "read_file", "args": {"file_path": "helper.py"}, "id": "read-helper"},
            {
                "name": "submit_candidate",
                "args": {
                    "key": "premature",
                    "candidate": {
                        "file": "app.py",
                        "line": 2,
                        "message": "Claim based on an original not yet consumed by the model",
                    },
                    "evidence_ids": [identity],
                },
                "id": "submit-before-receipt",
            },
        ],
    )
    model = Model([premature, final()])
    result = await ContractDiscovery(reviewer(model), DiscoveryConfig(supplemental=False)).run(task, s)
    assert not result.findings
    assert "Tool failed" in model.requests[1][-1].content
