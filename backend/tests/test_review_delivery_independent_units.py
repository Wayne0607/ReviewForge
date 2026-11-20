from contextlib import closing

import pytest

from reviewforge.review_delivery.contracts import CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT, Binding
from reviewforge.review_delivery.editorial import (
    EditorialCheckRequiredError,
    EditorialTextWithheldError,
    EditorialUnitsUnresolvedError,
)
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_amendment_store import verify
from tests.test_review_delivery_decisive_premises import CODE, source_witness
from tests.test_review_delivery_entry import BASE, HEAD
from tests.test_review_delivery_proof_references import approval_proposal, record_check, support_inferences

BODY = "The parser receives an argument. The parser calls strip on that argument.\n\nThe parser returns the result."


def ledger_for(path):
    return DeliveryStore(
        path,
        Binding(
            "run",
            "example/repo",
            7,
            BASE,
            HEAD,
            {},
            {
                "verdict_text_contract": CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT,
                "workflow_contract": "independent-work-1",
            },
        ),
    )


def proposal_for(ledger, finding, sid):
    task_id = verify(ledger, finding, sid)
    proposal = {
        **approval_proposal(ledger.verification_amendment(task_id), sid, "An integer argument reaches strip."),
        "approved_text": ledger.verification_public_text(task_id),
    }
    with pytest.raises(EditorialCheckRequiredError) as graph:
        ledger.record_verdict(task_id, "accept", **proposal)
    check = graph.value.check
    record_check(ledger, check, {**support_inferences(check.task), "condition_bindings": []})
    return task_id, proposal


def finding_for(ledger):
    ledger.create_session("lead", "lead")
    sid = ledger.put_source("original", "head", CODE.encode(), {"path": "logic.py", "revision": HEAD})["id"]
    return ledger.create_finding({"body": BODY}, [sid], "lead"), sid


def editorial_check(ledger, task_id, proposal):
    with pytest.raises(EditorialCheckRequiredError) as missing:
        ledger.record_verdict(task_id, "accept", **proposal)
    check = missing.value.check
    assert check.independent_units
    ledger.create_session("editorial", session_id=check.session_id)
    return check


def supported(unit, sid):
    return {
        "unit_id": unit["unit_id"],
        "verdict": "supported",
        "reason": "The immutable parser signature and function body show this operation.",
        "premise_checks": [source_witness("Parser reaches strip", sid, "return value.strip()")],
    }


def finish(ledger, check, result):
    assert not result["pending_unit_ids"]
    ledger.append_turn(check.session_id, {"type": "complete", "result": result}, check.session_id + ":complete")


def test_valid_siblings_commit_before_correction_and_resume_exactly(tmp_path):
    path = tmp_path / "independent.sqlite"
    with closing(ledger_for(path)) as ledger:
        finding, sid = finding_for(ledger)
        task_id, proposal = proposal_for(ledger, finding, sid)
        check = editorial_check(ledger, task_id, proposal)
        one, two = [supported(unit, sid) for unit in check.task["units"]]
        submission = {"unit_reviews": [one, {**two, "reason": 1, "original_excerpts": "invalid"}]}
        with pytest.raises(ValueError, match="lacks independent original delivery"):
            ledger.record_editorial_units(check, submission, "first")
        ledger.record_editorial_delivery(check, check.evidence_ids)
        partial = ledger.record_editorial_units(check, submission, "first")
        assert partial["accepted_unit_ids"] == [one["unit_id"]]
        assert partial["pending_unit_ids"] == [two["unit_id"]]
        assert len(partial["rejections"][0]["errors"]) == 2
        assert "error" not in partial
        assert ledger.list_outbox() == []

    with closing(DeliveryStore.reopen(path)) as ledger:
        assert editorial_check(ledger, task_id, proposal) == check
        assert ledger.record_editorial_units(check, submission, "first") == partial
        replaced = {**one, "verdict": "non_assertive", "premise_checks": []}
        wrong_source = {**two, "premise_checks": [source_witness("Missing source", "other", "return")]}
        invalid = ledger.record_editorial_units(check, {"unit_reviews": [replaced, wrong_source]}, "second")
        assert "error" in invalid
        assert invalid["rejections"][0]["errors"] == ["unit_id is already signed"]
        assert "original in scope" in invalid["rejections"][1]["errors"][0]
        assert invalid["accepted_unit_ids"] == [one["unit_id"]]
        duplicate = ledger.record_editorial_units(check, {"unit_reviews": [two, two]}, "third")
        assert duplicate["pending_unit_ids"] == [two["unit_id"]]
        assert "only one decision" in duplicate["rejections"][0]["errors"][0]
        result = ledger.record_editorial_units(check, {"unit_reviews": [two]}, "fourth")
        assert result["unit_reviews"] == [one, two]
        assert editorial_check(ledger, task_id, proposal) == check
        finish(ledger, check, result)
        last = editorial_check(ledger, task_id, proposal)
        ledger.record_editorial_delivery(last, last.evidence_ids)
        finish(
            ledger,
            last,
            ledger.record_editorial_units(last, {"unit_reviews": [supported(last.task["units"][0], sid)]}, "last"),
        )
        assert ledger.record_verdict(task_id, "accept", **proposal)["verdict"] == "accept"
        assert len(ledger.list_outbox()) == 1


def test_halted_paragraph_cannot_publish_and_other_paragraphs_can_finish(tmp_path):
    with closing(ledger_for(tmp_path / "unresolved.sqlite")) as ledger:
        finding, sid = finding_for(ledger)
        task_id, proposal = proposal_for(ledger, finding, sid)
        check = editorial_check(ledger, task_id, proposal)
        ledger.record_editorial_delivery(check, check.evidence_ids)
        one, two = [supported(unit, sid) for unit in check.task["units"]]
        ledger.record_editorial_units(check, {"unit_reviews": [one]}, "first")
        ledger.append_turn(check.session_id, {"type": "editorial_halt"}, check.session_id + ":editorial_halt")

        last = editorial_check(ledger, task_id, proposal)
        assert last.task["paragraph_id"] == "body:2"
        ledger.record_editorial_delivery(last, last.evidence_ids)
        finish(
            ledger,
            last,
            ledger.record_editorial_units(last, {"unit_reviews": [supported(last.task["units"][0], sid)]}, "last"),
        )
        with pytest.raises(EditorialUnitsUnresolvedError) as unresolved:
            ledger.record_verdict(task_id, "accept", **proposal)
        assert unresolved.value.unresolved == [
            {"editorial_session_id": check.session_id, "paragraph_id": "body:1", "pending_unit_ids": [two["unit_id"]]}
        ]
        assert ledger.list_verdicts() == ledger.list_outbox() == []
        with pytest.raises(ValueError, match="genuinely new original material"):
            ledger.challenge_finding(finding["id"], "Repeat with the same input.", [sid])

        changed = ledger.update_finding(finding["id"], {"body": BODY + " New claim."}, [sid], "Clarify return value.")
        revised_id, revised_proposal = proposal_for(ledger, changed, sid)
        revised = editorial_check(ledger, revised_id, revised_proposal)
        assert revised.task["units"] == check.task["units"]
        assert revised.session_id != check.session_id
        ledger.record_editorial_delivery(revised, revised.evidence_ids)
        invalid = ledger.record_editorial_units(revised, {"unit_reviews": []}, "empty")
        assert invalid["accepted_unit_ids"] == []
        assert invalid["pending_unit_ids"] == [one["unit_id"], two["unit_id"]]

        ledger.pause_verification(revised_id)
        assert ledger.update_finding(finding["id"], changed["claim"], [sid]) == changed
        with pytest.raises(ValueError, match="Challenge this paused verification with a relevant new original"):
            ledger.update_finding(finding["id"], {"body": BODY}, [sid], "Restate the same evidence.")
        assert ledger.get_finding(finding["id"]) == changed
        assert ledger.get_verification(revised_id)["status"] == "paused"
        other = ledger.put_source("original", "base", CODE.encode(), {"path": "logic.py", "revision": BASE})["id"]
        challenged = ledger.challenge_finding(finding["id"], "Compare with the base original.", [other])
        assert challenged["revision"] == changed["revision"] + 1
        assert challenged["source_ids"] == [sid, other]


def test_valid_objection_survives_in_an_incomplete_paragraph(tmp_path):
    with closing(ledger_for(tmp_path / "objection.sqlite")) as ledger:
        ledger.create_session("lead", "lead")
        sid = ledger.put_source("original", "head", CODE.encode(), {"path": "logic.py", "revision": HEAD})["id"]
        body = "The parser calls strip twice. The parser returns the result."
        finding = ledger.create_finding({"body": body}, [sid], "lead")
        task_id, proposal = proposal_for(ledger, finding, sid)
        check = editorial_check(ledger, task_id, proposal)
        ledger.record_editorial_delivery(check, check.evidence_ids)
        one, two = check.task["units"]
        objection = {
            "unit_id": one["unit_id"],
            "verdict": "revise",
            "reason": "The parser calls strip only once.",
            "affected_text": one["text"],
            "premise_ids": [],
            "source_ids": [sid],
            "premise_checks": [source_witness("Parser reaches strip", sid, "return value.strip()")],
            "counterexample": "Passing the integer executes the single strip call and raises AttributeError.",
            "revision_direction": "Limit the claim to the single call.",
            "narrower_defect": "The single call raises AttributeError for an integer argument.",
            "narrower_source_ids": [sid],
        }
        result = ledger.record_editorial_units(check, {"unit_reviews": [objection]}, "first")
        assert result["accepted_unit_ids"] == [one["unit_id"]]
        assert result["pending_unit_ids"] == [two["unit_id"]]
        ledger.append_turn(check.session_id, {"type": "editorial_halt"}, check.session_id + ":editorial_halt")
        with pytest.raises(EditorialTextWithheldError) as withheld:
            ledger.record_verdict(task_id, "accept", **proposal)
        assert withheld.value.result["verdict"] == "revise"
        assert withheld.value.result["counterexample"] == objection["counterexample"]
        assert ledger.list_verdicts() == ledger.list_outbox() == []


def test_aggregate_result_cannot_substitute_for_individual_receipts(tmp_path):
    with closing(ledger_for(tmp_path / "unsigned.sqlite")) as ledger:
        finding, sid = finding_for(ledger)
        task_id, proposal = proposal_for(ledger, finding, sid)
        check = editorial_check(ledger, task_id, proposal)
        record_check(ledger, check, {"unit_reviews": [supported(unit, sid) for unit in check.task["units"]]})
        with pytest.raises(ValueError, match="requires all individually signed units"):
            ledger.record_verdict(task_id, "accept", **proposal)
        assert ledger.list_verdicts() == ledger.list_outbox() == []


@pytest.mark.parametrize(("side", "path", "revision"), [("base", "pkg/logic.py", BASE), ("head", "other.py", HEAD)])
def test_challenge_requires_new_original_material_at_a_canonical_location(tmp_path, side, path, revision):
    with closing(ledger_for(tmp_path / "material.sqlite")) as ledger:
        ledger.create_session("lead", "lead")
        location = {"path": "pkg/logic.py", "revision": HEAD, "start_line": 1, "end_line": 2}
        sid = ledger.put_source("original", "head", CODE.encode(), location)["id"]
        finding = ledger.create_finding({"body": BODY}, [sid], "lead")
        alias = ledger.put_source(
            "original",
            "head",
            CODE.encode(),
            {**location, "path": r".\pkg\logic.py", "metadata": {"requested_end_line": 10}},
        )["id"]
        assert alias != sid
        with pytest.raises(ValueError, match="genuinely new original material"):
            ledger.challenge_finding(finding["id"], "Rewrap the existing evidence.", [alias])
        different_location = ledger.put_source(
            "original", side, CODE.encode(), {**location, "path": path, "revision": revision}
        )["id"]
        challenged = ledger.challenge_finding(finding["id"], "Compare another pinned location.", [different_location])
        assert challenged["revision"] == finding["revision"] + 1
        assert challenged["source_ids"] == [sid, different_location]
