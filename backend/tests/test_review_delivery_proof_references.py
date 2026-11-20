import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from reviewforge.review_delivery.contracts import (
    BODY_ALIGNMENT_PUBLIC_TEXT_CONTRACT,
    DECISION_REASON_PUBLIC_TEXT_CONTRACT,
    PUBLIC_TEXT_ENV,
    SHARED_INFERENCE_PUBLIC_TEXT_CONTRACT,
    Binding,
)
from reviewforge.review_delivery.editorial import EditorialCheckRequiredError
from reviewforge.review_delivery.publication import FindingPublisher
from reviewforge.review_delivery.shared_inferences import (
    CORRECT_INFERENCES,
    SHARED_INFERENCE_CHECK,
    SHARED_INFERENCE_PARAGRAPH,
    inference_text,
    validate_inferences,
)
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_amendment_runtime import propose_update
from tests.test_review_delivery_amendment_store import approve, verify
from tests.test_review_delivery_editorial import CODE, NARROW, OVERSTATEMENT, TRIGGER
from tests.test_review_delivery_entry import BASE, HEAD, NativeModel, Workspace, call, product, source_id, state
from tests.test_review_delivery_public_text import last_result, public_text
from tests.test_review_delivery_publication import Github

CORRECTED = "Passing integer 5 raises AttributeError at the single call to strip."
DISPUTED = "Passing integer 5 raises AttributeError after the second call to strip."
STRING_CASE = "Passing the string '5' reaches strip and returns '5'."


def inference(identity, text, source):
    return {"inference_id": identity, "text": text, "source_ids": [source]}


def support_inferences(task):
    return {
        "verdict": "supported",
        "inference_checks": [
            {"inference_id": row["inference_id"], "source_ids": row["source_ids"]} for row in task["inferences"]
        ],
        "supported_use_ids": [row["use_id"] for row in task["uses"]],
    }


def support_paragraph(task):
    return {"unit_reviews": [{"unit_id": unit["unit_id"], "verdict": "supported"} for unit in task["units"]]}


def record_check(store, check, result):
    check.validate(result)
    store.create_session("editorial", session_id=check.session_id)
    store.record_editorial_delivery(check, check.evidence_ids)
    store.append_turn(check.session_id, {"type": "complete", "result": result}, check.session_id + ":complete")


def approval_proposal(context, source, trigger):
    return {
        "source_ids": [source],
        "absence_claims": [],
        "reason": "integer-input",
        "approval_basis": {
            "reachable_trigger": "integer-input",
            "trigger_source_ids": [source],
            "limiting_case": "string-input",
            "limiting_source_ids": [source],
            "compatibility": "integer-input",
        },
        "inferences": [inference("integer-input", trigger, source), inference("string-input", STRING_CASE, source)],
        "change_reviews": [
            {"change_id": change["id"], "reason": "integer-input", "source_ids": [source]}
            for change in context["changes"]
        ],
        "body_inferences": [
            {"unit_id": unit["unit_id"], "inference_ids": ["integer-input"]} for unit in context["candidate_units"]
        ],
    }


def test_same_wording_keeps_distinct_evidence_and_obligation_scopes():
    wording = "The conversion understates this input by a factor of ten."
    proofs = [inference("milliseconds", wording, "ms-code"), inference("microseconds", wording, "us-code")]
    uses = [
        {"use_id": "change_reviews.0.reason", "inference_id": "milliseconds", "source_ids": ["ms-code"]},
        {"use_id": "change_reviews.1.reason", "inference_id": "microseconds", "source_ids": ["us-code"]},
    ]
    sources = {"ms-code", "us-code"}
    validate_inferences(proofs, [], uses, [], sources, sources)

    merged_uses = [uses[0], {**uses[1], "inference_id": "milliseconds"}]
    with pytest.raises(ValueError, match="outside the obligation scope"):
        validate_inferences(proofs[:1], [], merged_uses, [], sources, sources)


async def test_shared_inference_repair_and_applied_uses_are_required_before_publication(tmp_path, monkeypatch):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, SHARED_INFERENCE_PUBLIC_TEXT_CONTRACT)
    monkeypatch.setattr(Workspace, "read_bytes", lambda *_: CODE.encode())
    monkeypatch.setattr(
        "reviewforge.review_delivery.integration.conversation_protocols",
        lambda _: {"verifier": {"provider": "opencode-go", "native_history": True}},
    )
    original = {**NARROW, "body": OVERSTATEMENT}
    revised = NARROW
    proposals = []
    primary_steps = {}
    checks = []
    paragraphs = []

    def reviewer(messages, turn):
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            sid = source_id(messages)
            return call("submit_finding", {"claim": original, "source_ids": [sid]}, turn)
        if turn == 3:
            previous = last_result(messages)
            assert previous["verification"]["verdict"] == "reject"
            return propose_update(
                previous, revised, previous["verification"]["source_ids"][0], "Limit the claim to integer input.", turn
            )
        return call("finish_review", {"summary": "Checked the decoder", "gaps": []}, turn)

    def verifier(messages, turn):
        task = json.loads(messages[1].content)
        if task.get("phase") == SHARED_INFERENCE_PARAGRAPH:
            assert remote["posts"] == 0
            paragraphs.append(task["paragraph_id"])
            unit_ids = {unit["unit_id"] for unit in task["units"]}
            assert task["body_inferences"] == [
                row for row in proposals[0]["body_inferences"] if row["unit_id"] in unit_ids
            ]
            assert "".join(unit["text"] for unit in task["units"]).strip() in public_text(revised)
            return call("submit_inference_paragraph", support_paragraph(task), turn)
        if task.get("phase") == SHARED_INFERENCE_CHECK:
            assert remote["posts"] == 0
            assert [row["content"] for row in task["originals"]] == [CODE]
            result = support_inferences(task)
            if task["finding_revision"] == 1:
                return call("submit_inference_check", result, turn)
            checks.append(task)
            trigger = next(row for row in task["inferences"] if row["inference_id"] == "integer-input")
            assert {"reason", "approval_basis.reachable_trigger", "approval_basis.compatibility"} <= {
                row["use_id"] for row in task["uses"] if row["inference_id"] == "integer-input"
            }
            if trigger["text"] == DISPUTED:
                return call(
                    "submit_inference_check",
                    {
                        "verdict": "revise",
                        "objections": [
                            {
                                "inference_id": "integer-input",
                                "affected_text": "after the second call",
                                "reason": "The cited function contains one strip call.",
                                "source_ids": trigger["source_ids"],
                                "recovery_condition": "Describe the single call for the stated integer input.",
                            }
                        ],
                    },
                    turn,
                )
            assert trigger["text"] == CORRECTED
            if len(checks) == 2:
                result["supported_use_ids"].remove("approval_basis.compatibility")
            else:
                assert "every exact formal use" in last_result(messages)["error"]
            return call("submit_inference_check", result, turn)

        revision, sid = task["revision"], task["lead_source_ids"][0]
        primary_steps[revision] = primary_steps.get(revision, 0) + 1
        step = primary_steps[revision]
        if step == 1:
            return call("read_saved_source", {"source_id": sid}, turn)
        if revision == 1:
            return call(
                "submit_verdict",
                {
                    "verdict": "reject",
                    "reason": "previous-string-example",
                    "source_ids": [sid],
                    "inferences": [inference("previous-string-example", STRING_CASE, sid)],
                },
                turn,
            )
        if step in {2, 3}:
            args = approval_proposal(task["amendment"], sid, DISPUTED)
            if step == 2:
                args["approval_basis"]["limiting_case"] = "previous-string-example"
            else:
                assert "unknown inference 'previous-string-example'" in last_result(messages)["error"]
                proposals.append(args)
            return call("approve_public_text", args, turn)
        assert step == 4
        assert CORRECT_INFERENCES in last_result(messages)["error"]
        return call(CORRECT_INFERENCES, {"edits": [{"inference_id": "integer-input", "text": CORRECTED}]}, turn)

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        result = await entry.run(state())
        assert [row["verdict"] for row in result["verdicts"]] == ["reject", "accept"], result["runtime"]
        approval = result["verdicts"][-1]
        (proposal,) = proposals
        assert approval["approved_text"] == public_text(revised)
        assert len(checks) == 3
        assert paragraphs == ["body:1", "title"]
        assert approval["inferences"] == [
            {**proposal["inferences"][0], "text": CORRECTED},
            proposal["inferences"][1],
        ]
        assert approval["reason"] == proposal["reason"]
        assert approval["approval_basis"] == proposal["approval_basis"]
        assert approval["body_inferences"] == proposal["body_inferences"]
        assert approval["change_reviews"] == proposal["change_reviews"]
        references = [
            approval["reason"],
            approval["approval_basis"]["reachable_trigger"],
            approval["approval_basis"]["compatibility"],
            *(row["reason"] for row in approval["change_reviews"]),
            *(ref for row in approval["body_inferences"] for ref in row["inference_ids"]),
        ]
        assert [inference_text(approval, ref) for ref in references] == [CORRECTED] * len(references)
        assert remote["posts"] == 1 and remote["patches"] == 0
        assert TRIGGER in remote["comments"][0]["body"]
        with closing(DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))) as ledger:
            (repair,) = (
                turn["payload"]
                for session in ledger.list_sessions()
                if session["role"] == "verifier"
                for turn in ledger.list_turns(session["id"])
                if turn["payload"]["type"] == "reason_repair"
            )
            assert repair["proposal"]["inferences"] == proposal["inferences"]
        lead._forbidden = independent._forbidden = True
        assert (await entry.run(state()))["verdicts"] == result["verdicts"]
        assert remote["posts"] == 1 and remote["patches"] == 0
    finally:
        await github.close()


@pytest.fixture
def checked_proposal(tmp_path, request):
    path = tmp_path / "shared-proof.sqlite"
    contract = getattr(request, "param", SHARED_INFERENCE_PUBLIC_TEXT_CONTRACT)
    binding = Binding("run", "owner/repo", 3, BASE, HEAD, {}, {"verdict_text_contract": contract})
    with closing(DeliveryStore(path, binding)) as store:
        store.create_session("lead", "lead")
        source_id = store.put_source(
            "original", "head", CODE.encode(), {"kind": "source", "path": "logic.py", "revision": HEAD}
        )["id"]
        finding = store.create_finding({"body": TRIGGER}, [source_id], "lead")
        task_id = verify(store, finding, source_id)
        proposal = approval_proposal(store.verification_amendment(task_id), source_id, CORRECTED)
        proposal["approved_text"] = store.verification_public_text(task_id)
        store.db.execute(
            "CREATE TRIGGER fail_outbox BEFORE INSERT ON outbox "
            "BEGIN SELECT RAISE(ABORT, 'test veto at outbox insert'); END"
        )
        # Complete independent checks while preventing the first writer from committing.
        with pytest.raises(sqlite3.IntegrityError, match="test veto at outbox insert"):
            for _ in range(3):
                try:
                    store.record_verdict(task_id, "accept", **proposal)
                except EditorialCheckRequiredError as exc:
                    check = exc.check
                    if check.task["phase"] == SHARED_INFERENCE_CHECK:
                        result = support_inferences(check.task)
                    else:
                        assert check.task["phase"] == SHARED_INFERENCE_PARAGRAPH
                        result = support_paragraph(check.task)
                    record_check(store, check, result)
        assert store.list_verdicts() == [] and store.list_outbox() == []
        store.db.execute("DROP TRIGGER fail_outbox")
    return path, task_id, proposal


def test_concurrent_recording_of_reviewed_inferences_is_idempotent(checked_proposal):
    path, task_id, proposal = checked_proposal
    writers_ready = Barrier(2, timeout=10)

    def record():
        with closing(DeliveryStore.reopen(path)) as writer:
            writers_ready.wait()
            return writer.record_verdict(task_id, "accept", **proposal)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.submit(record), executor.submit(record)
        decision = first.result()
        assert second.result() == decision

    with closing(DeliveryStore.reopen(path)) as reopened:
        assert reopened.list_verdicts() == [decision]
        assert reopened.verdict_for_task(task_id)["inferences"] == proposal["inferences"]
        (intent,) = reopened.list_outbox()
        assert intent["verdict_id"] == decision["id"]
        assert [row[0] for row in reopened.db.execute("SELECT verdict_id FROM verdict_inferences")] == [decision["id"]]
        changed = {
            **proposal,
            "inferences": [{**proposal["inferences"][0], "text": DISPUTED}, proposal["inferences"][1]],
        }
        with pytest.raises(ValueError, match="already decided with a different shared inference graph"):
            reopened.record_verdict(task_id, "accept", **changed)


async def test_shared_inference_ledger_requires_its_schema_and_frozen_graph(checked_proposal):
    path, task_id, proposal = checked_proposal
    with closing(DeliveryStore.reopen(path)) as store:
        verdict = store.record_verdict(task_id, "accept", **proposal)
        store.db.execute("DELETE FROM verdict_inferences WHERE verdict_id=?", (verdict["id"],))
        with pytest.raises(ValueError, match="no frozen shared inference graph"):
            store.verdict_for_task(task_id)
        github = Github()
        with pytest.raises(ValueError, match="no frozen shared inference graph"):
            await FindingPublisher(store, github, 123).publish(verdict["finding_id"])
        assert github.calls == []
        assert store.get_outbox(verdict["finding_id"])["status"] == "intended"
        store.db.execute("DROP TABLE verdict_inferences")

    with pytest.raises(ValueError, match="shared-inference schema is incomplete"):
        DeliveryStore.reopen(path)


@pytest.mark.parametrize(
    "checked_proposal", [SHARED_INFERENCE_PUBLIC_TEXT_CONTRACT, BODY_ALIGNMENT_PUBLIC_TEXT_CONTRACT], indirect=True
)
async def test_public_correction_renders_the_shared_reason_in_the_original_comment(checked_proposal):
    path, task_id, proposal = checked_proposal
    github = Github()
    github.head = HEAD
    reason = "The exported decoder converts integer inputs to strings before calling the implementation."
    reference = "public-api-converts-input"
    with closing(DeliveryStore.reopen(path)) as store:
        approval = store.record_verdict(task_id, "accept", **proposal)
        finding_id = approval["finding_id"]
        publisher = FindingPublisher(store, github, 123)
        first = await publisher.publish(finding_id)
        source_id = store.put_source(
            "original",
            "head",
            b"from logic import decode as _decode\n\ndef decode(token):\n    return _decode(str(token))\n",
            {"kind": "source", "path": "api.py", "revision": HEAD},
        )["id"]
        challenged = store.challenge_finding(finding_id, reason, [source_id], challenge_id="exported-api")
        correction_task = verify(store, challenged, source_id)
        correction = {
            "source_ids": [source_id],
            "reason": reference,
            "inferences": [inference(reference, reason, source_id)],
            "prior_approval_review": {
                "verdict_id": approval["id"],
                "disposition": "invalidate",
                "reason": reference,
                "affected_text": TRIGGER,
                "source_ids": [source_id],
            },
        }
        with pytest.raises(EditorialCheckRequiredError) as pending:
            store.record_verdict(correction_task, "reject", **correction)
        check = pending.value.check
        assert check.task["phase"] == SHARED_INFERENCE_CHECK
        assert {row["use_id"] for row in check.task["uses"]} == {"reason", "prior_approval_review.reason"}
        record_check(store, check, support_inferences(check.task))
        store.record_verdict(correction_task, "reject", **correction)
        corrected = await publisher.publish(finding_id)
        assert corrected["remote_id"] == first["remote_id"]
        assert corrected["body"].count(reason) == 1
        assert reference not in corrected["body"]
        assert corrected["body"].endswith(first["body"])

    with closing(DeliveryStore.reopen(path)) as reopened:
        assert await FindingPublisher(reopened, github, 123).publish(finding_id) == corrected
    assert [remote_id for remote_id, _ in github.calls] == [None, first["remote_id"]]
    assert len(github.comments) == 1


def test_reopen_preserves_an_approval_from_the_explanation_field_contract(tmp_path):
    path = tmp_path / "field-reasons.sqlite"
    binding = Binding(
        "run", "owner/repo", 3, "base", "head", {}, {"verdict_text_contract": DECISION_REASON_PUBLIC_TEXT_CONTRACT}
    )
    store = DeliveryStore(path, binding)
    try:
        store.create_session("lead", "lead")
        source_id = store.put_source(
            "original",
            "head",
            b"def ms(seconds):\n    return seconds * 100\n",
            {"kind": "source", "path": "unit.py", "revision": "head"},
        )["id"]
        finding = store.create_finding({"body": "1 second returns 100 instead of 1000."}, [source_id], "lead")
        task_id = verify(store, finding, source_id)
        approval = approve(store, task_id, source_id)
        outbox = store.get_outbox(finding["id"])
    finally:
        store.close()

    reopened = DeliveryStore.reopen(path)
    try:
        assert reopened.binding == binding
        assert not reopened.db.execute("SELECT 1 FROM sqlite_master WHERE name='verdict_inferences'").fetchone()
        assert reopened.verdict_for_task(task_id) == approval
        assert reopened.get_outbox(finding["id"]) == outbox
        assert approval["approval_basis"]["reachable_trigger"] == "A caller passes 1 second."
    finally:
        reopened.close()
