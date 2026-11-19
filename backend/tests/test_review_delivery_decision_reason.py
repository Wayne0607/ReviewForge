import json

import pytest

from reviewforge.review_delivery.contracts import PUBLIC_TEXT_ENV
from reviewforge.review_delivery.decision_reason import CORRECT_DECISION_REASON, DECISION_REASON_CHECK
from reviewforge.review_delivery.editorial import PARAGRAPH_CHECK
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_amendment_runtime import approve, propose_update
from tests.test_review_delivery_editorial import CODE, CONDITION, MISSING, NARROW, ROLLOUT, TRIGGER
from tests.test_review_delivery_entry import NativeModel, Workspace, call, product, source_id, state
from tests.test_review_delivery_paragraph_editorial import review_row
from tests.test_review_delivery_public_text import last_result, public_text

WRONG = "The decoder invokes the operation twice on every input."
CORRECT = "For integer input 5, the single strip call raises AttributeError."
MATERIAL = "The caller contract permits passing an integer token."


def proposed_approval(task, sid, reason, new_source=None):
    amendment = task["amendment"]
    approval = approve(
        sid,
        reason,
        '"5" is a string and has a strip method.',
        reason,
        change_reviews=[
            {"change_id": change["id"], "reason": reason, "source_ids": [sid]} for change in amendment["changes"]
        ],
        premise_reviews=[
            {
                "premise_id": amendment["inherited_premises"][0]["premise_id"],
                "disposition": "dependency_removed",
                "affected_text": ROLLOUT,
                "reason": reason,
                "unit_reviews": [
                    {
                        "unit_id": unit["unit_id"],
                        "disposition": "conditional",
                        "reason": reason,
                        "source_ids": [sid],
                    }
                    for unit in amendment["candidate_units"]
                ],
            }
        ],
    )
    if new_source:
        approval["source_ids"].append(new_source)
        approval["approval_basis"]["trigger_source_ids"].append(new_source)
    return approval


def initial_gap(sid, turn):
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


def configure(monkeypatch, profile):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, profile)
    monkeypatch.setattr(
        "reviewforge.review_delivery.integration.conversation_protocols",
        lambda _: {"verifier": {"provider": "opencode-go", "native_history": True}},
    )


@pytest.mark.parametrize("correction", ["accurate", "still_wrong", "repeat_approval", "change_citation"])
async def test_primary_corrects_only_saved_reason_fields_or_pauses_at_product_entry(tmp_path, monkeypatch, correction):
    configure(monkeypatch, "public-text-9")
    monkeypatch.setattr(Workspace, "read_bytes", lambda *_: CODE.encode())
    prior = {**NARROW, "body": ROLLOUT + " " + TRIGGER}
    reasons, paragraphs, approvals = [], [], []
    primary_steps = {}

    def reviewer(messages, turn):
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": prior, "source_ids": [source_id(messages)]}, turn)
        if turn == 3:
            result = last_result(messages)
            return propose_update(result, NARROW, result["verification"]["source_ids"][0], "Clarify boundaries.", turn)
        return call("finish_review", {"summary": "Checked the decoder", "gaps": []}, turn)

    def verifier(messages, turn):
        task = json.loads(messages[1].content)
        if task.get("phase") == PARAGRAPH_CHECK:
            paragraphs.append(task["paragraph_id"])
            assert remote["posts"] == 0
            return call("submit_paragraph_check", {"unit_reviews": [review_row(u, task) for u in task["units"]]}, turn)
        if task.get("phase") == DECISION_REASON_CHECK:
            reasons.append(task)
            assert task["public_text"] == public_text(NARROW)
            assert paragraphs == ["body:1", "title"] and remote["posts"] == 0
            source = task["originals"][0]
            assert source["content"] == CODE
            sid = source["id"]
            if len(reasons) == 1:
                assert {"reason", "approval_basis.reachable_trigger", "premise_reviews.0.reason"}.issubset(
                    field["field_id"] for field in task["fields"] if field["text"] == WRONG
                )
            if len(reasons) > 1 and correction == "accurate":
                assert all(WRONG not in field["text"] for field in task["fields"])
                return call(
                    "submit_decision_reason_check",
                    {
                        "verdict": "supported",
                        "objections": [],
                        "field_reviews": [
                            {
                                "field_id": field["field_id"],
                                "reason": "The source contains one strip call and integer 5 has no strip method.",
                                "source_ids": [sid],
                            }
                            for field in task["fields"]
                        ],
                    },
                    turn,
                )
            return call(
                "submit_decision_reason_check",
                {
                    "verdict": "revise",
                    "field_reviews": [],
                    "objections": [
                        {
                            "field_id": field["field_id"],
                            "affected_text": WRONG,
                            "reason": "The original implements only one call.",
                            "source_ids": [sid],
                            "recovery_condition": "Describe the single call for the stated integer input.",
                        }
                        for field in task["fields"]
                        if WRONG in field["text"]
                    ],
                },
                turn,
            )
        revision, sid = task["revision"], task["lead_source_ids"][0]
        primary_steps[revision] = primary_steps.get(revision, 0) + 1
        step = primary_steps[revision]
        if step == 1:
            return call("read_saved_source", {"source_id": sid}, turn)
        if revision == 1:
            return initial_gap(sid, turn)
        if step == 2:
            approval = proposed_approval(task, sid, WRONG)
            approvals.append(approval)
            return call("approve_public_text", approval, turn)
        assert step == 3
        response = last_result(messages)
        assert "correct_decision_reason" in response["error"]
        if correction == "repeat_approval":
            return call("approve_public_text", proposed_approval(task, sid, WRONG + " Also inaccurate."), turn)
        if correction == "change_citation":
            return call(CORRECT_DECISION_REASON, {"edits": [{"field_id": "source_ids.0", "text": sid}]}, turn)
        new = CORRECT if correction == "accurate" else WRONG + " The stipulated count therefore matters."
        return call(
            CORRECT_DECISION_REASON,
            {"edits": [{"field_id": row["field_id"], "text": new} for row in response["objections"]]},
            turn,
        )

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        result = await entry.run(state())
        expected = ["needs_evidence", "accept"] if correction == "accurate" else ["needs_evidence"]
        assert [row["verdict"] for row in result["verdicts"]] == expected, result["runtime"]
        assert paragraphs == ["body:1", "title"]
        assert len(reasons) == (2 if correction in {"accurate", "still_wrong"} else 1)
        assert remote["posts"] == int(correction == "accurate")
        assert primary_steps == {1: 2, 2: 3}
        if correction == "accurate":
            decision = result["verdicts"][-1]
            assert decision["reason"] == decision["approval_basis"]["reachable_trigger"] == CORRECT
            assert decision["source_ids"] == approvals[0]["source_ids"]
            assert decision["approved_text"] == public_text(NARROW)
        else:
            (paused,) = result["runtime"]["unresolved_verifications"]
            assert paused["status"] == "paused"
            assert paused["pause"]["verification_id"] == paused["id"]
            assert paused["pause"]["objections"][0]["affected_text"] == WRONG
            assert "challenge_finding" in paused["pause"]["recovery"]

        ledger = DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))
        try:
            repairs = [
                turn["payload"]
                for session in ledger.list_sessions()
                if session["role"] == "verifier"
                for turn in ledger.list_turns(session["id"])
                if turn["payload"]["type"] == "reason_repair"
            ]
            assert len(repairs) == 1 and repairs[0]["proposal"]["reason"] == WRONG
        finally:
            ledger.close()
        lead._forbidden = independent._forbidden = True
        restart = await entry.run(state())
        assert restart["verdicts"] == result["verdicts"] and restart["runtime"] == result["runtime"]
        assert restart["metrics"]["usage"] == result["metrics"]["usage"]
    finally:
        await github.close()


async def test_halted_editor_stops_same_verifier_and_new_original_can_recover(tmp_path, monkeypatch):
    configure(monkeypatch, "public-text-8")
    monkeypatch.setattr(Workspace, "list_paths", lambda _: ["logic.py", "contract.md"])
    monkeypatch.setattr(
        Workspace, "read_bytes", lambda _, path: {"logic.py": CODE, "contract.md": MATERIAL}[path].encode()
    )
    prior = {**NARROW, "body": ROLLOUT + " " + TRIGGER}
    first_original = None
    pause = None
    primary_steps, editorial_steps = {}, {}

    def reviewer(messages, turn):
        nonlocal first_original, pause
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            first_original = source_id(messages)
            return call("submit_finding", {"claim": prior, "source_ids": [first_original]}, turn)
        if turn == 3:
            result = last_result(messages)
            return propose_update(result, NARROW, first_original, "Clarify boundaries.", turn)
        if turn == 4:
            result = last_result(messages)
            pause = result["verification"]
            assert pause["status"] == "partial" and pause["editorial_session_id"]
            return call(
                "challenge_finding",
                {"finding_id": pause["finding_id"], "reason": "Try again.", "source_ids": [first_original]},
                turn,
            )
        if turn == 5:
            assert "genuinely new original material" in last_result(messages)["error"]
            return call("read_source", {"path": "contract.md"}, turn)
        if turn == 6:
            return call(
                "challenge_finding",
                {
                    "finding_id": pause["finding_id"],
                    "reason": "Check original contract.",
                    "source_ids": [source_id(messages)],
                },
                turn,
            )
        return call("finish_review", {"summary": "Checked original contract", "gaps": []}, turn)

    def verifier(messages, turn):
        task = json.loads(messages[1].content)
        if task.get("phase") == PARAGRAPH_CHECK:
            key = (task["finding_revision"], task["paragraph_id"])
            editorial_steps[key] = editorial_steps.get(key, 0) + 1
            cited_code = [source for source in task["originals"] if source["content"] == CODE]
            rows = (
                []
                if task["finding_revision"] == 2
                else [review_row(unit, {**task, "originals": cited_code}) for unit in task["units"]]
            )
            return call("submit_paragraph_check", {"unit_reviews": rows}, turn)
        revision = task["revision"]
        primary_steps[revision] = primary_steps.get(revision, 0) + 1
        step = primary_steps[revision]
        if step == 1:
            return call("read_saved_source", {"source_id": first_original}, turn)
        if revision == 1:
            return initial_gap(first_original, turn)
        if revision == 2:
            assert step == 2
            return call("approve_public_text", proposed_approval(task, first_original, CORRECT), turn)
        contract = next(sid for sid in task["lead_source_ids"] if sid != first_original)
        if step == 2:
            return call("read_saved_source", {"source_id": contract}, turn)
        return call("approve_public_text", proposed_approval(task, first_original, CORRECT, contract), turn)

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        result = await entry.run(state())
        assert [(row["finding_revision"], row["verdict"]) for row in result["verdicts"]] == [
            (1, "needs_evidence"),
            (3, "accept"),
        ], result["runtime"]
        assert primary_steps == {1: 2, 2: 2, 3: 3}
        assert editorial_steps == {(2, "body:1"): 3, (3, "body:1"): 1, (3, "title"): 1}
        assert remote["posts"] == 1 and remote["patches"] == 0
        ledger = DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))
        try:
            assert ledger.get_verification(pause["verification_id"])["status"] == "paused"
        finally:
            ledger.close()
        lead._forbidden = independent._forbidden = True
        assert (await entry.run(state()))["metrics"]["usage"] == result["metrics"]["usage"]
    finally:
        await github.close()
