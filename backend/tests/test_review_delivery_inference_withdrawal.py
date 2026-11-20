import json

import pytest

from reviewforge.review_delivery.contracts import PUBLIC_TEXT_ENV, SHARED_INFERENCE_PUBLIC_TEXT_CONTRACT
from reviewforge.review_delivery.shared_inferences import (
    CORRECT_LITERAL_INSTRUCTION,
    SHARED_INFERENCE_CHECK,
    SHARED_INFERENCE_PARAGRAPH,
    inference_uses,
    materialize_inference_citations,
)
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_amendment_runtime import propose_update
from tests.test_review_delivery_editorial import CODE, NARROW, OVERSTATEMENT
from tests.test_review_delivery_entry import NativeModel, Workspace, call, product, source_id, state
from tests.test_review_delivery_proof_references import (
    CORRECTED,
    STRING_CASE,
    approval_proposal,
    inference,
    support_inferences,
    support_paragraph,
)
from tests.test_review_delivery_public_text import last_result, public_text

MISSING = "Whether the deployment actually supplies integer tokens."
RECOVERY = "Supply the applicable deployment contract."
UNSUPPORTED = "Old workers are guaranteed to send integer tokens."


def gap(sid, recovery=RECOVERY):
    return {
        "verdict": "needs_evidence",
        "source_ids": [sid],
        "inferences": [],
        "missing_fact": MISSING,
        "recovery_condition": recovery,
    }


def revision(sid):
    return {
        "source_ids": [sid],
        "absence_claims": [],
        "inferences": [inference("integer-input", CORRECTED, sid), inference("string-input", STRING_CASE, sid)],
        "affected_text": OVERSTATEMENT,
        "counterexample": "string-input",
        "narrower_defect": "integer-input",
        "narrower_source_ids": [sid],
        "revision_direction": "Limit the claim to the demonstrated integer input.",
    }


def configure(monkeypatch):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, SHARED_INFERENCE_PUBLIC_TEXT_CONTRACT)
    monkeypatch.setattr(Workspace, "read_bytes", lambda *_: CODE.encode())
    monkeypatch.setattr(
        "reviewforge.review_delivery.integration.conversation_protocols",
        lambda _: {"verifier": {"provider": "opencode-go", "native_history": True}},
    )


def omit_derived_citations(proposal):
    proposal.pop("source_ids", None)
    proposal.pop("narrower_source_ids", None)
    if basis := proposal.get("approval_basis"):
        basis.pop("trigger_source_ids", None)
        basis.pop("limiting_source_ids", None)
    for change in proposal.get("change_reviews", []):
        change.pop("source_ids", None)
    if prior := proposal.get("prior_approval_review"):
        prior.pop("source_ids", None)
    return proposal


def test_explicit_citation_scope_cannot_disagree_with_linked_inference():
    nodes = [inference("code", CORRECTED, "original-code")]
    basis = {"reachable_trigger": "code", "limiting_case": "code", "compatibility": "code"}
    with pytest.raises(ValueError, match=r"approval_basis.trigger_source_ids conflicts with inference code"):
        materialize_inference_citations(nodes, {**basis, "trigger_source_ids": ["other-source"]}, None, None, None)
    with pytest.raises(ValueError, match=r"change current.source_ids conflicts with inference code"):
        materialize_inference_citations(
            nodes,
            basis,
            [{"change_id": "current", "reason": "code", "source_ids": ["other-source"]}],
            None,
            None,
        )
    nodes.append(inference("compatibility", STRING_CASE, "original-base"))
    derived, _, _, _ = materialize_inference_citations(
        nodes, {**basis, "compatibility": "compatibility"}, None, None, None
    )
    uses = inference_uses({"source_ids": ["original-code", "original-base"], "approval_basis": derived}, nodes)
    assert {use["use_id"]: use["source_ids"] for use in uses} == {
        "approval_basis.reachable_trigger": ["original-code"],
        "approval_basis.limiting_case": ["original-code"],
        "approval_basis.compatibility": ["original-base"],
    }


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("revise", "revise"),
        ("invalid_mixed", "revise"),
        ("needs_evidence", "needs_evidence"),
        ("literal", "needs_evidence"),
        ("literal_switch", "revise"),
        ("other_sources", None),
        ("repeat_literal", None),
    ],
)
async def test_inference_objection_can_settle_safely_using_the_frozen_evidence(tmp_path, monkeypatch, action, expected):
    configure(monkeypatch)
    initial = {**NARROW, "body": OVERSTATEMENT}
    literal = action in {"literal", "literal_switch", "repeat_literal"}
    proposed = "needs_evidence" if literal else "accept"
    original_condition = UNSUPPORTED + " " + RECOVERY
    primary_calls = 0
    graphs = []
    ordered_results = []

    def reviewer(messages, turn):
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": initial, "source_ids": [source_id(messages)]}, turn)
        ordered_results.append(last_result(messages))
        return call("finish_review", {"summary": "Checked the claim", "gaps": []}, turn)

    def verifier(messages, turn):
        nonlocal primary_calls
        task = json.loads(messages[1].content)
        if task.get("phase") == SHARED_INFERENCE_CHECK:
            graphs.append(task)
            assert task["public_text"] == public_text(initial) and remote["posts"] == 0
            sid = task["originals"][0]["id"]
            if literal and task["verdict"] == "needs_evidence":
                instruction = next(
                    row["literal_instruction"] for row in task["uses"] if row["use_id"] == "recovery_condition"
                )
                if UNSUPPORTED in instruction:
                    return call(
                        "submit_inference_check",
                        {
                            "verdict": "revise",
                            "objections": [
                                {
                                    "use_id": "recovery_condition",
                                    "affected_text": UNSUPPORTED,
                                    "reason": "The decoder does not establish what old workers send.",
                                    "source_ids": [sid],
                                    "recovery_condition": "Request the contract without stating its contents.",
                                }
                            ],
                        },
                        turn,
                    )
            if task["verdict"] == "accept":
                objection = {
                    "inference_id": "integer-input",
                    "use_id": "approval_basis.compatibility",
                    "affected_text": CORRECTED,
                    "reason": "The inference is true for 5, but an allowed string input refutes the universal wording.",
                    "source_ids": [sid],
                    "recovery_condition": "Limit the claim to the demonstrated condition.",
                }
                output = {"verdict": "revise", "objections": [objection]}
                if action in {"revise", "invalid_mixed"}:
                    output = {**support_inferences(task), **output}
                    if action == "invalid_mixed":
                        if len(graphs) == 1:
                            objection["affected_text"] = "A quote absent from the inference"
                        else:
                            error = last_result(messages)["error"]
                            assert "quote exact wording" in error
                            assert "Positive fields inference_checks, supported_use_ids cannot certify" in error
                return call("submit_inference_check", output, turn)
            return call("submit_inference_check", support_inferences(task), turn)

        primary_calls += 1
        sid = task["lead_source_ids"][0]
        if primary_calls == 1:
            return call("read_saved_source", {"source_id": sid}, turn)
        if primary_calls == 2:
            if literal:
                return call("submit_verdict", gap(sid, original_condition), turn)
            return call(
                "approve_public_text",
                omit_derived_citations(approval_proposal(task["amendment"], sid, CORRECTED)),
                turn,
            )
        assert primary_calls == 3
        receipt = last_result(messages)
        if literal:
            assert receipt["editable_literal_use_id"] == "recovery_condition"
            if action != "literal_switch":
                text = RECOVERY if action == "literal" else original_condition + " Include its revision."
                return call(CORRECT_LITERAL_INSTRUCTION, {"use_id": "recovery_condition", "text": text}, turn)
        if action in {"revise", "invalid_mixed", "literal_switch"}:
            assert "request_finding_revision" in receipt["allowed_actions"]
            return call("request_finding_revision", omit_derived_citations(revision(sid)), turn)
        assert "submit_verdict" in receipt["allowed_actions"]
        alternative = {**gap(sid), "source_ids": []} if action == "other_sources" else omit_derived_citations(gap(sid))
        return call("submit_verdict", alternative, turn)

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        report = await entry.run(state())
        assert [row["verdict"] for row in report["verdicts"]] == ([expected] if expected else []), report["runtime"]
        assert len(report["findings"]) == 1 and report["findings"][0]["revision"] == 1
        assert len(ordered_results) == 1 and primary_calls == 3
        assert remote["posts"] == remote["patches"] == 0
        ledger = DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))
        try:
            (verification,) = ledger.list_verifications()
            events = [row["payload"] for row in ledger.list_turns(verification["session_id"])]
            (saved,) = [event for event in events if event["type"] == "reason_repair"]
            assert saved["verdict"] == proposed and saved["objections"]
            if action in {"revise", "invalid_mixed"}:
                assert len(graphs) == (2 if action == "revise" else 3)
                editor = [row["payload"] for row in ledger.list_turns(saved["editorial_session_id"])]
                (rejection,) = [event["result"] for event in editor if event["type"] == "complete"]
                assert set(rejection) == {"verdict", "objections"} and rejection["verdict"] == "revise"
                raw = [
                    call["args"]
                    for event in editor
                    if event["type"] == "response"
                    for message in event["message"]
                    for call in message["data"]["tool_calls"]
                ]
                assert raw[-1]["inference_checks"] and raw[-1]["supported_use_ids"]
            if expected:
                (verdict,) = report["verdicts"]
                assert verdict["source_ids"] == saved["proposal"]["source_ids"]
                assert verdict["finding_id"] == verification["finding_id"]
                assert ledger.verification_public_text(verification["id"]) == public_text(initial)
                if expected == "revise":
                    request = ledger.revision_request(verification["finding_id"], 1)
                    assert request["affected_text"] == OVERSTATEMENT
                    assert request["counterexample"] == STRING_CASE
                    assert request["narrower_source_ids"] == verdict["source_ids"]
                else:
                    assert verdict["recovery_condition"] == RECOVERY
            else:
                assert verification["status"] == "paused"
                if action == "other_sources":
                    assert len(graphs) == 1
                    assert any(
                        "keep the frozen source_ids" in event.get("result", {}).get("error", "") for event in events
                    )
                else:
                    assert len(graphs) == 2
        finally:
            ledger.close()
        lead._forbidden = independent._forbidden = True
        restart = await entry.run(state())
        assert restart["verdicts"] == report["verdicts"]
        assert restart["metrics"]["usage"] == report["metrics"]["usage"]
        assert remote["posts"] == remote["patches"] == 0
    finally:
        await github.close()


@pytest.mark.parametrize("retain", [False, True])
async def test_withdrawal_cannot_skip_independent_treatment_of_published_comment(tmp_path, monkeypatch, retain):
    configure(monkeypatch)
    candidate = {**NARROW, "body": OVERSTATEMENT}
    primary_calls = {}
    baseline_paragraphs = []
    prior_comment = []

    def reviewer(messages, turn):
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": NARROW, "source_ids": [source_id(messages)]}, turn)
        if turn == 3:
            result = last_result(messages)
            prior_comment.append(dict(remote["comments"][0]))
            return propose_update(result, candidate, result["verification"]["source_ids"][0], "Check scope.", turn)
        return call("finish_review", {"summary": "Checked the claim", "gaps": []}, turn)

    def verifier(messages, turn):
        task = json.loads(messages[1].content)
        if task.get("phase") == SHARED_INFERENCE_PARAGRAPH:
            if task["finding_revision"] == 2:
                assert task["target"] == "approved_baseline"
                baseline_paragraphs.append(task["paragraph_id"])
            return call("submit_inference_paragraph", support_paragraph(task), turn)
        if task.get("phase") == SHARED_INFERENCE_CHECK:
            if task["finding_revision"] == 2 and task["verdict"] == "reject":
                sid = task["originals"][0]["id"]
                return call(
                    "submit_inference_check",
                    {
                        "verdict": "revise",
                        "objections": [
                            {
                                "inference_id": "integer-input",
                                "use_id": "reason",
                                "affected_text": CORRECTED,
                                "reason": "This true conditional cannot settle the proposed universal claim.",
                                "source_ids": [sid],
                                "recovery_condition": "Use the available string counterexample.",
                            }
                        ],
                    },
                    turn,
                )
            return call("submit_inference_check", support_inferences(task), turn)
        rev = task["revision"]
        sid = task["lead_source_ids"][0]
        primary_calls[rev] = primary_calls.get(rev, 0) + 1
        step = primary_calls[rev]
        if step == 1:
            return call("read_saved_source", {"source_id": sid}, turn)
        amendment = task["amendment"]
        if rev == 1:
            return call(
                "approve_public_text", omit_derived_citations(approval_proposal(amendment, sid, CORRECTED)), turn
            )
        terms = {
            "prior_approval_review": {
                "verdict_id": amendment["approved_baseline"]["verdict_id"],
                "disposition": "retain",
                "reason": "integer-input",
                "source_ids": [sid],
            },
            "body_inferences": [
                {"unit_id": unit["unit_id"], "inference_ids": ["integer-input"]} for unit in amendment["baseline_units"]
            ],
        }
        if step == 2:
            return call(
                "submit_verdict",
                omit_derived_citations(
                    {
                        "verdict": "reject",
                        "inferences": [inference("integer-input", CORRECTED, sid)],
                        "reason": "integer-input",
                        **terms,
                    }
                ),
                turn,
            )
        assert step == 3 and "request_finding_revision" in last_result(messages)["allowed_actions"]
        return call(
            "request_finding_revision",
            omit_derived_citations({**revision(sid), **(terms if retain else {})}),
            turn,
        )

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        result = await entry.run(state())
        assert [item["verdict"] for item in result["verdicts"]] == (["accept", "revise"] if retain else ["accept"])
        assert (remote["posts"], remote["patches"]) == (1, 0)
        assert remote["comments"] == prior_comment
        assert baseline_paragraphs == (["body:1", "title"] if retain else [])
        if not retain:
            assert result["runtime"]["unresolved_verifications"][0]["status"] == "paused"
        lead._forbidden = independent._forbidden = True
        restarted = await entry.run(state())
        assert restarted["verdicts"] == result["verdicts"] and remote["comments"] == prior_comment
    finally:
        await github.close()
