import json

import pytest

from reviewforge.review_delivery.contracts import PUBLIC_TEXT_ENV
from reviewforge.review_delivery.editorial import PARAGRAPH_CHECK
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_amendment_runtime import approve, propose_update
from tests.test_review_delivery_editorial import (
    CODE,
    CONDITION,
    GOVERNING_CONDITION,
    MISSING,
    NARROW,
    OVERSTATEMENT,
    PRECEDING_TRIGGER,
    ROLLOUT,
    SCOPED_CONSEQUENCE,
    TRIGGER,
)
from tests.test_review_delivery_entry import NativeModel, Workspace, call, product, source_id, state
from tests.test_review_delivery_public_text import last_result, public_text

UNRELATED = "The function calls `.strip()` twice on every input."
MECHANISM = "The decoder uses `.strip()`."
SUGGESTION = "Handle each accepted input type explicitly."


def review_row(unit, task):
    sid = task["originals"][0]["id"]
    text = unit["text"]
    row = {"unit_id": unit["unit_id"], "governing_conditions": []}
    if UNRELATED in text or OVERSTATEMENT in text:
        unrelated = UNRELATED in text
        return {
            **row,
            "verdict": "revise",
            "reason": "There is one strip call." if unrelated else "The definition also permits strings.",
            "premise_ids": [] if unrelated else [item["premise_id"] for item in task["disputes"]],
            "affected_text": UNRELATED if unrelated else OVERSTATEMENT,
            "source_ids": [sid],
            "counterexample": 'The string "5" is accepted and reaches just one call.',
            "revision_direction": "State only the consequence for the specified integer input.",
            "narrower_defect": TRIGGER,
            "narrower_source_ids": [sid],
        }
    if SUGGESTION in text:
        return {**row, "verdict": "non_assertive", "reason": "This sentence recommends a change."}
    if SCOPED_CONSEQUENCE in text:
        condition = next(other for other in task["units"] if PRECEDING_TRIGGER in other["text"])
        row["governing_conditions"] = [{"unit_id": condition["unit_id"], "text": GOVERNING_CONDITION}]
    return {
        **row,
        "verdict": "supported",
        "reason": "The annotated inputs and the strip call establish the stated conditional behavior.",
        "source_ids": [sid],
        "original_excerpts": [{"source_id": sid, "text": "return token.strip()"}],
    }


@pytest.mark.parametrize(
    ("profile", "unconditional_assertion"),
    [("public-text-8", False), ("public-text-8", True), ("public-text-9", True)],
)
async def test_paragraph_editorial_covers_all_body_units_before_disposition(
    tmp_path, monkeypatch, profile, unconditional_assertion
):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, profile)
    monkeypatch.setattr(Workspace, "read_bytes", lambda *_: CODE.encode())
    monkeypatch.setattr(
        "reviewforge.review_delivery.integration.conversation_protocols",
        lambda _: {"verifier": {"provider": "opencode-go", "native_history": True}},
    )
    initial = {**NARROW, "body": ROLLOUT + " " + TRIGGER}
    body = [
        MECHANISM + " " + UNRELATED if unconditional_assertion else MECHANISM,
        MECHANISM + " " + OVERSTATEMENT,
        PRECEDING_TRIGGER + " " + SCOPED_CONSEQUENCE,
        SUGGESTION,
    ]
    if not unconditional_assertion:
        del body[1]
    candidate = {**NARROW, "body": "\n\n".join(body)}
    packets = {}
    verifier_steps = {}

    def reviewer(messages, turn):
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": initial, "source_ids": [source_id(messages)]}, turn)
        if turn == 3:
            result = last_result(messages)
            return propose_update(result, candidate, result["verification"]["source_ids"][0], "Refine scope.", turn)
        return call("finish_review", {"summary": "Checked the decoder", "gaps": []}, turn)

    def verifier(messages, turn):
        task = json.loads(messages[1].content)
        if task.get("phase") == PARAGRAPH_CHECK:
            name = task["paragraph_id"]
            prior = packets.setdefault(name, [])
            prior.append(task)
            assert remote["posts"] == remote["patches"] == 0
            assert len(task["originals"]) == 1 and task["originals"][0]["content"] == CODE
            exact = "".join(unit["text"] for unit in task["units"])
            if name != "title":
                index = int(name.removeprefix("body:")) - 1
                assert exact.strip() == body[index]
                assert OVERSTATEMENT not in messages[1].content or OVERSTATEMENT in body[index]
                assert PRECEDING_TRIGGER not in messages[1].content or PRECEDING_TRIGGER in body[index]
            rows = [review_row(unit, task) for unit in task["units"]]
            if name == "body:1" and unconditional_assertion:
                if len(prior) == 1:
                    rows.pop()
                else:
                    assert "exactly one decision" in last_result(messages)["error"]
            if name == "body:1" and not unconditional_assertion:
                # The saved provider exchange first omitted source_ids, then supplied
                # them while retaining the same redundant empty premise_ids on support.
                for row in rows:
                    row["premise_ids"] = []
                if len(prior) == 1:
                    rows[0].pop("source_ids")
                else:
                    feedback = last_result(messages)["error"]
                    assert "Missing fields source_ids." in feedback
                    assert "Unexpected fields premise_ids." not in feedback
                    assert "Allowed fields for supported" in feedback and '"original_excerpts"' in feedback
            if not unconditional_assertion and name == "body:3":
                if len(prior) == 1:
                    rows[0]["premise_ids"] = [task["disputes"][0]["premise_id"]]
                else:
                    feedback = last_result(messages)["error"]
                    assert "Unexpected fields premise_ids." in feedback
                    assert "Allowed fields for non_assertive" in feedback
                    assert f'"unit_id": "{rows[0]["unit_id"]}"' in feedback
            if name == "title":
                if len(prior) == 1:
                    rows[0]["unused_annotation"] = "extra"
                else:
                    feedback = last_result(messages)["error"]
                    assert "unused_annotation" in feedback
                    assert "Allowed fields for supported" in feedback and "Example row" in feedback
            if SCOPED_CONSEQUENCE in exact:
                if len(prior) == 1:
                    rows[0]["governing_conditions"] = [{"unit_id": rows[1]["unit_id"], "text": SCOPED_CONSEQUENCE}]
                elif len(prior) == 2:
                    assert "same unit or earlier" in last_result(messages)["error"]
                    rows[1]["original_excerpts"][0]["text"] = "Text absent from the supplied original"
                else:
                    assert "exact excerpts of cited originals" in last_result(messages)["error"]
            return call("submit_paragraph_check", {"unit_reviews": rows}, turn)

        revision, sid = task["revision"], task["lead_source_ids"][0]
        verifier_steps[revision] = verifier_steps.get(revision, 0) + 1
        if verifier_steps[revision] == 1:
            return call("read_saved_source", {"source_id": sid}, turn)
        if revision == 1:
            return call(
                "submit_verdict",
                {
                    "verdict": "needs_evidence",
                    "source_ids": [sid],
                    "reason": "The decoder does not establish the rollout policy.",
                    "missing_fact": MISSING,
                    "recovery_condition": CONDITION,
                },
                turn,
            )
        amendment = task["amendment"]
        decision = approve(
            sid,
            TRIGGER,
            'A string "5" works.',
            "The defect can be stated without the rollout policy.",
            change_reviews=[
                {"change_id": change["id"], "reason": "Check the stated input and consequence.", "source_ids": [sid]}
                for change in amendment["changes"]
            ],
            premise_reviews=[
                {
                    "premise_id": amendment["inherited_premises"][0]["premise_id"],
                    "disposition": "dependency_removed",
                    "affected_text": ROLLOUT,
                    "reason": "The dependency was removed.",
                    "unit_reviews": [
                        {
                            "unit_id": unit["unit_id"],
                            "disposition": "conditional",
                            "reason": "Check the annotated input and its consequence.",
                            "source_ids": [sid],
                        }
                        for unit in amendment["candidate_units"]
                    ],
                }
            ],
        )
        return call("approve_public_text", decision, turn)

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        result = await entry.run(state())
        verdicts = result["verdicts"]
        assert [verdict["verdict"] for verdict in verdicts] == [
            "needs_evidence",
            "revise" if unconditional_assertion else "accept",
        ], result["runtime"]
        assert remote["posts"] == int(not unconditional_assertion) and remote["patches"] == 0
        assert list(packets) == ["body:1", "body:2", "body:3", "body:4" if unconditional_assertion else "title"]
        if unconditional_assertion:
            assert verdicts[-1]["revision_request"]["affected_text"] == OVERSTATEMENT
        else:
            assert remote["comments"][0]["body"].startswith(public_text(candidate) + "\n\n")

        ledger = DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))
        try:
            objections = []
            expected_unit_ids = set()
            checked_unit_ids = set()
            for session in ledger.list_sessions():
                if session["role"] != "editorial":
                    continue
                turns = [turn["payload"] for turn in ledger.list_turns(session["id"])]
                first = next(turn for turn in turns if turn["type"] == "request")
                input_task = json.loads(first["messages"][1]["data"]["content"])
                (complete,) = [turn["result"] for turn in turns if turn["type"] == "complete"]
                if not unconditional_assertion and input_task["paragraph_id"] == "body:1":
                    assert all(row["premise_ids"] == [] for row in complete["unit_reviews"])
                expected_unit_ids.update(unit["unit_id"] for unit in input_task["units"])
                assert checked_unit_ids.isdisjoint(row["unit_id"] for row in complete["unit_reviews"])
                checked_unit_ids.update(row["unit_id"] for row in complete["unit_reviews"])
                objections.extend(
                    row["affected_text"] for row in complete["unit_reviews"] if row["verdict"] == "revise"
                )
                assert ledger.delivered_sources(session["id"]) == first["source_ids"]
            assert checked_unit_ids == expected_unit_ids
            assert objections == ([UNRELATED, OVERSTATEMENT] if unconditional_assertion else [])
        finally:
            ledger.close()

        native_groups = {}
        for messages, options in independent._inputs:
            task = json.loads(messages[1].content)
            if task.get("phase") == PARAGRAPH_CHECK:
                assert [tool["function"]["name"] for tool in options["tools"]] == ["submit_paragraph_check"]
                native_groups.setdefault(task["paragraph_id"], set()).add(
                    options["extra_headers"]["x-opencode-session"]
                )
        assert list(native_groups) == list(packets)
        assert len(set.union(*native_groups.values())) == 4 and all(len(ids) == 1 for ids in native_groups.values())
        lead._forbidden = independent._forbidden = True
        assert (await entry.run(state()))["verdicts"] == verdicts
        assert remote["posts"] == int(not unconditional_assertion) and remote["patches"] == 0
    finally:
        await github.close()
