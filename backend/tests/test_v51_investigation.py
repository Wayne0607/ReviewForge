import copy
import json

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from test_v51_discovery import Gateway, Model, candidate_call, db, final, reviewer, state_and_task  # noqa: F401
from test_v51_discovery_recovery import BoundModel, assessment

from reviewforge.core.config import DiscoveryConfig
from reviewforge.core.state import ReviewTask
from reviewforge.engine.contract_discovery import ContractDiscovery
from reviewforge.engine.discovery_context import DiscoveryContextBuilder
from reviewforge.engine.orchestrator import _split_oversized_correctness_tasks


def tool_call(name, args, identity="call"):
    return AIMessage(content="", tool_calls=[{"id": identity, "name": name, "args": args}])


@pytest.mark.parametrize("bad_first", [True, False])
async def test_bad_candidate_does_not_discard_other_candidates_or_hypotheses(db, bad_first):  # noqa: F811
    state, task = state_and_task()

    def batch(chat):
        good = candidate_call(chat).tool_calls[0]["args"]
        bad = copy.deepcopy(good)
        bad["key"] = "unseen"
        bad["evidence_ids"] = ["source_not_delivered"]
        malformed = {"key": "malformed", "candidate": {"file": "app.py", "line": "invalid"}}
        return assessment(
            finished=True,
            candidates=[bad, malformed, good, None] if bad_first else [good, malformed, bad, None],
            hypotheses=[{"key": "caller", "question": "Check consumer", "next_evidence": "consumer.py"}],
        )

    model = BoundModel([batch])
    result = await ContractDiscovery(reviewer(model), DiscoveryConfig(max_steps=1, supplemental=False), db, "run").run(
        task, state
    )
    assert len(result.findings) == 1 and not result.completed
    saved = await db.load_discovery_session("run", task.id, "primary")
    assert saved["summary"] and saved["hypotheses"]["caller"]
    assert set(saved["item_errors"]) == {"candidate:unseen", "candidate:malformed", "candidate:item-3"}
    receipt = next(m for m in saved["chat"] if m["type"] == "tool")
    assert sum(r["accepted"] for r in json.loads(receipt["data"]["content"])["candidates"]) == 1
    restored = Model([AssertionError("terminal restart spent tokens")])
    again = await ContractDiscovery(
        reviewer(restored), DiscoveryConfig(max_steps=1, supplemental=False), db, "run"
    ).run(task, state)
    assert not restored.requests and again.findings == result.findings


async def test_rejected_candidate_can_be_corrected_without_repeating_saved_summary(db):  # noqa: F811
    state, task = state_and_task()

    def broken(chat):
        proposal = candidate_call(chat).tool_calls[0]["args"]
        proposal["evidence_ids"] = ["missing"]
        return assessment(candidates=[proposal])

    result = await ContractDiscovery(
        reviewer(Model([broken, candidate_call, final()])), DiscoveryConfig(supplemental=False), db, "run"
    ).run(task, state)
    assert result.completed and len(result.findings) == 1
    saved = await db.load_discovery_session("run", task.id, "primary")
    assert saved["item_errors"] == {}


async def test_light_checkpoint_then_linked_read_delivers_real_original_and_tracks_question(db):  # noqa: F811
    state, task = state_and_task()
    checkpoint = tool_call(
        "record_observation",
        {
            "summary": "Arithmetic changed; caller contract needs checking",
            "hypotheses": [{"key": "caller", "question": "Is subtraction allowed?", "next_evidence": "app.py base"}],
        },
    )
    linked = tool_call(
        "read_for_hypothesis",
        {
            "key": "caller",
            "tool": "read_file",
            "arguments": {"file_path": "app.py", "side": "base"},
        },
        "linked",
    )
    model = BoundModel([checkpoint, linked, final(resolved_hypotheses={"caller": "Compared the original contract"})])
    result = await ContractDiscovery(reviewer(model), DiscoveryConfig(supplemental=False), db, "run").run(task, state)
    assert result.completed
    assert model.bindings[0]["options"]["tool_choice"] == "record_observation"
    receipt = next(m for m in model.requests[2] if isinstance(m, ToolMessage) and m.tool_call_id == "linked")
    delivered = json.loads(receipt.content)
    assert delivered["complete"] and "value + 1" in delivered["text"]
    saved = await db.load_discovery_session("run", task.id, "primary")
    assert delivered["source_id"] in saved["sources"]
    assert saved["hypothesis_reads"]["caller"][0]["arguments"]["side"] == "base"


async def test_linked_read_cannot_run_for_unknown_question():
    state, task = state_and_task()
    model = Model(
        [
            tool_call(
                "read_for_hypothesis",
                {
                    "key": "unknown",
                    "tool": "read_file",
                    "arguments": {"file_path": "app.py"},
                },
            ),
            final(),
        ]
    )
    gateway = Gateway()
    result = await ContractDiscovery(reviewer(model, gateway), DiscoveryConfig(supplemental=False)).run(task, state)
    assert result.completed
    assert any("saved private hypothesis" in str(m.content) for m in model.requests[1])
    assert len([r for r in gateway.reads if r[0] == "read_file"]) == 2  # Initial base/head only.


def test_related_grouping_pairs_changed_interface_and_consumer_without_losing_tail():
    files = ["interface.py", "unrelated.py", "consumer.py", "tail.py", "huge.py"]
    patches = {
        "interface.py": "+def refresh_credentials(value):\n+    return value",
        "consumer.py": "+token = refresh_credentials(value)",
        "huge.py": "+x\n" * 9000,
    }
    task = ReviewTask(reviewer="correctness_reviewer", files=files)
    groups = _split_oversized_correctness_tasks([task], patches, max_files=2, relation_aware=True)
    assert {"interface.py", "consumer.py"} == set(groups[0].files)
    flattened = [p for group in groups for p in group.files]
    assert sorted(flattened) == sorted(files) and len(flattened) == len(set(flattened))
    assert any(group.files == ["huge.py"] for group in groups)
    baseline = _split_oversized_correctness_tasks([task], patches, max_files=2)
    assert baseline[0].files == files[:2]


async def test_source_budget_does_not_let_large_first_file_starve_small_changed_tail():
    state, task = state_and_task()
    state.files_changed = task.files = ["large.py", "small.py"]

    class Sources(Gateway):
        async def invoke(self, tool, args, state, agent_name=""):
            if tool == "read_diff":
                return "@@ -1,2 +1,2 @@\n def change():\n-    return 1\n+    return 2"
            if tool == "search_code":
                return "No matches"
            if args["file_path"] == "large.py":
                return "def change():\n" + "    value = '" + "x" * 4000 + "'\n    return value\n"
            return "def change():\n    return 2\n"

    bundle = await DiscoveryContextBuilder(Sources(), max_chars=2000).build(task, state)
    assert len(bundle.render()) <= 2000
    assert {s["side"] for s in bundle.sources.values() if s["path"] == "small.py"} == {"base", "head"}
    assert any("large.py" in gap for gap in bundle.gaps)
