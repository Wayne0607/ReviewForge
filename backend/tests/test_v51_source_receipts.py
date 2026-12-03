"""Intact source ranges are evidence even when the surrounding read is bounded."""

import json

import pytest
from langchain_core.messages import ToolMessage
from test_v51_discovery import Gateway, Model, final, reviewer, state_and_task
from test_v51_discovery_worklist import action

from reviewforge.core.candidate_evidence import Citation, SourceExcerpt, resolve_citation
from reviewforge.core.config import DiscoveryConfig
from reviewforge.engine.contract_discovery import ContractDiscovery
from reviewforge.engine.discovery_context import original_read_receipt, source_record


@pytest.mark.parametrize("start", [1, 41])
def test_projection_binds_exact_intact_range_and_rejects_omitted_rows(start):
    state, _ = state_and_task()
    lines = [f"value_{n} = consume(payload_{n}, expected_contract)\n" for n in range(start, start + 300)]
    args = {"file_path": "callee.py", "side": "base"}
    raw = "".join(lines)
    if start != 1:
        args.update(start_line=start, end_line=start + len(lines) - 1)
        raw = "".join(f"{n}: {row}" for n, row in enumerate(lines, start))
    identity, original, display = original_read_receipt(state, args, raw, limit=1500)
    assert original["complete"] and original["end"] < start + len(lines) - 1
    first, last = original["start"], original["end"]
    assert original["text"] == "".join(lines[first - start : last - start + 1])
    assert source_record(state, "callee.py", "base", first, last, original["text"]) == (identity, original)
    assert json.loads(display)["read_scope"]["request_complete"] is False
    source = SourceExcerpt.model_validate(original)
    assert resolve_citation(Citation(source_id=identity, start_line=first, end_line=last), source).quote
    with pytest.raises(ValueError, match="within delivered lines"):
        resolve_citation(Citation(source_id=identity, start_line=last + 1, end_line=last + 1), source)


@pytest.mark.parametrize("raw", ["Error: denied", "Read failed: missing", "File not found", "", "\n"])
def test_failure_and_empty_results_never_become_source_evidence(raw):
    state, _ = state_and_task()
    identity, original, _ = original_read_receipt(state, {"file_path": "callee.py"}, raw)
    assert not identity and original is None


def test_an_overlong_line_never_becomes_a_sliced_original():
    state, _ = state_and_task()
    identity, original, display = original_read_receipt(
        state, {"file_path": "callee.py", "start_line": 9}, "9: " + "x" * 3000, limit=1500
    )
    assert not identity and original is None
    assert "no partial source line" in display and "x" * 100 not in display


def test_discontinuous_numbering_cannot_establish_a_contiguous_original():
    state, _ = state_and_task()
    identity, original, _ = original_read_receipt(
        state, {"file_path": "callee.py", "start_line": 10}, "10: first\n12: third"
    )
    assert not identity and original is None


async def test_discovery_uses_the_same_intact_range_receipt_as_verification():
    state, task = state_and_task()

    class LargeGateway(Gateway):
        async def invoke(self, name, args, state, agent_name=""):
            if name == "read_file" and args["file_path"] == "callee.py":
                return "".join(f"def operation_{n}(payload): return payload.value\n" for n in range(900))
            return await super().invoke(name, args, state, agent_name)

    def propose(chat):
        receipt = json.loads(next(message.content for message in chat if isinstance(message, ToolMessage)))
        return action(
            "submit_candidate",
            {
                "key": "consumer-contract",
                "candidate": {"file": "app.py", "line": 2, "message": "Consumer violates the declared contract"},
                "evidence_ids": [receipt["source_id"]],
            },
            "submit",
        )

    model = Model([action("read_file", {"file_path": "callee.py"}, "read"), propose, final()])
    result = await ContractDiscovery(
        reviewer(model, LargeGateway()), DiscoveryConfig(supplemental=False, max_tokens=200000)
    ).run(task, state)
    assert len(result.findings) == 1
    original = next(iter(result.findings[0].evidence["sources"].values()))
    assert original["complete"] and original["end"] < 900
    assert len(original["text"].splitlines()) == original["end"] - original["start"] + 1
