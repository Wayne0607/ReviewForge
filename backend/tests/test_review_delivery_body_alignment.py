import json
from contextlib import closing

import pytest

from reviewforge.review_delivery.contracts import BODY_ALIGNMENT_PUBLIC_TEXT_CONTRACT, PUBLIC_TEXT_ENV
from reviewforge.review_delivery.editorial import EditorialCheck
from reviewforge.review_delivery.shared_inferences import (
    ALIGN_BODY_USES,
    BINDING_GAP,
    CONFIRM_BODY_LINKS,
    SHARED_INFERENCE_CHECK,
    SHARED_INFERENCE_PARAGRAPH,
)
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_entry import NativeModel, call, product, source_id, state
from tests.test_review_delivery_proof_references import inference, support_inferences, support_paragraph
from tests.test_review_delivery_public_text import last_result, public_text


@pytest.mark.parametrize(
    "route",
    [
        "confirm",
        "wrong-confirmation",
        "signed-gap",
        "ready",
        "non-assertive-linked",
        "non-assertive-unlinked",
        "unsupported-original",
    ],
)
async def test_public_body_alignment_through_normal_entry(tmp_path, monkeypatch, route):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, BODY_ALIGNMENT_PUBLIC_TEXT_CONTRACT)
    monkeypatch.setattr(
        "reviewforge.review_delivery.integration.conversation_protocols",
        lambda _: {"verifier": {"provider": "opencode-go", "native_history": True}},
    )
    title = "Check the exported result" if route.startswith("non-assertive") else "Exported result"
    claim = {"title": title, "body": "The exported result changes from one to zero."}
    graph_packets, paragraphs = [], []
    author_turns = 0

    def reviewer(messages, turn):
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": claim, "source_ids": [source_id(messages)]}, turn)
        return call("finish_review", {"summary": "Checked the result", "gaps": []}, turn)

    def reviewer_edit(unit, identity="base"):
        return {
            "unit_id": unit["unit_id"],
            "affected_text": "changes from one",
            "inference_ids": [identity],
            "reason": "The change claim needs the already cited base assignment.",
        }

    def verifier(messages, turn):
        nonlocal author_turns
        task = json.loads(messages[1].content)
        if task.get("phase") == SHARED_INFERENCE_CHECK:
            graph_packets.append(task)
            assert remote["posts"] == 0
            assert {original["snapshot_side"] for original in task["originals"]} == {"base", "head"}
            if route in {"confirm", "wrong-confirmation"} and task["allow_body_alignment"]:
                unit = next(row for row in task["units"] if "changes from one" in row["text"])
                if route == "confirm" and len(graph_packets) <= 2:
                    identity = "unknown" if len(graph_packets) == 1 else "foreign-verdict-proof"
                    if len(graph_packets) == 2:
                        assert "additional inference IDs from this proposal" in last_result(messages)["error"]
                    return call(
                        "submit_inference_check",
                        {"verdict": ALIGN_BODY_USES, "edits": [reviewer_edit(unit, identity)]},
                        turn,
                    )
                if route == "confirm":
                    assert "additional inference IDs from this proposal" in last_result(messages)["error"]
                return call(
                    "submit_inference_check", {"verdict": ALIGN_BODY_USES, "edits": [reviewer_edit(unit)]}, turn
                )
            if route == "confirm" and len(graph_packets) == 4:
                title = task["units"][0]
                edit = {**reviewer_edit(title), "affected_text": "Exported result"}
                return call("submit_inference_check", {"verdict": ALIGN_BODY_USES, "edits": [edit]}, turn)
            if route == "confirm":
                assert "available once before signature" in last_result(messages)["error"]
            return call("submit_inference_check", support_inferences(task), turn)
        if task.get("phase") == SHARED_INFERENCE_PARAGRAPH:
            paragraphs.append(task)
            assert remote["posts"] == 0
            assert {original["snapshot_side"] for original in task["originals"]} == {"base", "head"}
            (binding,) = task["body_inferences"]
            if route == "signed-gap":
                assert binding["inference_ids"] == ["head"]
                assert [item["inference_id"] for item in task["other_inferences"]] == ["base"]
                if len(paragraphs) == 1:
                    borrowed = {"verdict": "supported", "unit_id": binding["unit_id"], "inference_ids": ["base"]}
                    return call("submit_inference_paragraph", {"unit_reviews": [borrowed]}, turn)
                assert "unexpected fields ['inference_ids']" in last_result(messages)["error"]
                return call(
                    "submit_inference_paragraph",
                    {"unit_reviews": [{"verdict": BINDING_GAP, **reviewer_edit(task["units"][0])}]},
                    turn,
                )
            if task["paragraph_id"] == "title" and route.startswith("non-assertive"):
                return call(
                    "submit_inference_paragraph",
                    {"unit_reviews": [{"verdict": "non_assertive", "unit_id": binding["unit_id"]}]},
                    turn,
                )
            if route == "unsupported-original":
                if len(paragraphs) > 1:
                    assert "must cite supplied originals" in last_result(messages)["error"]
                return call(
                    "submit_inference_paragraph",
                    {
                        "unit_reviews": [
                            {
                                "verdict": "needs_evidence",
                                "unit_id": binding["unit_id"],
                                "reason": "The external contract needs support.",
                                "affected_text": "changes from one",
                                "governing_conditions": [],
                                "premise_ids": [],
                                "source_ids": ["outside-frozen-batch"],
                                "missing_fact": "Whether callers rely on the old assignment.",
                                "recovery_condition": "Supply the public compatibility policy.",
                            }
                        ]
                    },
                    turn,
                )
            assert binding["inference_ids"] == (["head", "base"] if task["paragraph_id"] == "body:1" else ["head"])
            return call("submit_inference_paragraph", support_paragraph(task), turn)
        author_turns += 1
        head = task["lead_source_ids"][0]
        if author_turns == 1:
            return call("read_saved_source", {"source_id": head}, turn)
        if author_turns == 2:
            return call("read_source", {"path": "logic.py", "side": "base"}, turn)
        if author_turns == 3:
            base = source_id(messages)
            links = []
            for unit in task["amendment"]["candidate_units"]:
                is_body = "changes from one" in unit["text"]
                refs = ["head"]
                if is_body and route in {"ready", "non-assertive-linked", "non-assertive-unlinked"}:
                    refs.append("base")
                if not is_body and route == "non-assertive-unlinked":
                    refs = []
                links.append({"unit_id": unit["unit_id"], "inference_ids": refs})
            return call(
                "approve_public_text",
                {
                    "absence_claims": [],
                    "reason": "head",
                    "approval_basis": {"reachable_trigger": "head", "limiting_case": "base", "compatibility": "head"},
                    "inferences": [
                        inference("head", "The head assigns zero.", head),
                        inference("base", "The base assigns one.", base),
                    ],
                    "body_inferences": links,
                },
                turn,
            )
        assert author_turns == 4
        notice = last_result(messages)
        assert notice["allowed_actions"] == [CONFIRM_BODY_LINKS]
        assert "inference_checks" not in notice
        assert remote["posts"] == 0
        identity = notice["editorial_session_id"] if route == "confirm" else "unrelated-session"
        return call(CONFIRM_BODY_LINKS, {"editorial_session_id": identity}, turn)

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        result = await entry.run(state())
        approved = route in {"confirm", "ready", "non-assertive-unlinked"}
        assert remote["posts"] == int(approved), result["runtime"]
        assert remote["patches"] == 0
        assert bool(paragraphs) == (route != "wrong-confirmation")
        with closing(DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))) as ledger:
            (verification,) = ledger.list_verifications()
            assert ledger.has_body_graph_signature(verification["id"]) == (route != "wrong-confirmation")
            alignments = [
                row["payload"]
                for row in ledger.list_turns(verification["session_id"])
                if row["payload"]["type"] == "body_alignment"
            ]
            assert len(alignments) == int(route in {"confirm", "wrong-confirmation"})
            if route == "confirm":
                original, corrected = graph_packets[0], graph_packets[-1]
                assert original["body_inferences"][-1]["inference_ids"] == ["head"]
                assert corrected["body_inferences"][-1]["inference_ids"] == ["head", "base"]
                assert not corrected["allow_body_alignment"]
                assert {k: v for k, v in original.items() if k not in {"body_inferences", "allow_body_alignment"}} == {
                    k: v for k, v in corrected.items() if k not in {"body_inferences", "allow_body_alignment"}
                }
                assert set(ledger.delivered_sources(EditorialCheck(corrected).session_id)) == set(
                    EditorialCheck(original).evidence_ids
                )
            if route == "non-assertive-linked":
                assert len(paragraphs) == 2
                check = EditorialCheck(paragraphs[-1])
                (unit,) = check.task["units"]
                (completion,) = (
                    row["payload"]["result"]
                    for row in ledger.list_turns(verification["session_id"])
                    if row["payload"]["type"] == "complete"
                )
                assert completion["editorial_session_id"] == check.session_id
                (conflict,) = completion["objections"]
                assert conflict == {
                    "unit_id": unit["unit_id"],
                    "affected_text": unit["text"],
                    "bound_inference_ids": ["head"],
                    "source_ids": check.task["inferences"][0]["source_ids"],
                    "observed_review": {"unit_id": unit["unit_id"], "verdict": "non_assertive"},
                }
                assert set(ledger.delivered_sources(check.session_id)) == set(check.evidence_ids)
                assert (
                    len([row for row in ledger.list_turns(check.session_id) if row["payload"]["type"] == "response"])
                    == 1
                )
        if approved:
            (verdict,) = result["verdicts"]
            assert verdict["approved_text"] == public_text(claim)
        else:
            assert result["verdicts"] == []
            assert verification["status"] == "paused"
        if route == "ready":
            assert len(graph_packets) == 1 and len(paragraphs) == 2
        if route == "unsupported-original":
            assert len(paragraphs) == 3
        lead._forbidden = independent._forbidden = True
        assert (await entry.run(state()))["verdicts"] == result["verdicts"]
        assert remote["posts"] == int(approved)
    finally:
        await github.close()
