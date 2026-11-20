import hashlib
import json
from contextlib import closing

import pytest

from reviewforge.review_delivery.contracts import PUBLIC_TEXT_ENV, RECOVERY_PROOF_PUBLIC_TEXT_CONTRACT
from reviewforge.review_delivery.editorial import EditorialCheck
from reviewforge.review_delivery.recovery import supply_recovery_evidence
from reviewforge.review_delivery.shared_inferences import (
    RECOVERY_REVIEW_USE,
    SHARED_INFERENCE_CHECK,
    SHARED_INFERENCE_PARAGRAPH,
    validate_inference_decision,
)
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_amendment_runtime import propose_update
from tests.test_review_delivery_entry import NativeModel, call, product, source_id, state
from tests.test_review_delivery_proof_references import inference, support_inferences, support_paragraph
from tests.test_review_delivery_public_text import last_result, public_text

MISSING = "Whether the release contract requires a nonzero result for this supported caller."
DISPUTED = "Does the reviewed release require a nonzero result for this caller?"
RECOVERY = "Supply the release's authoritative contract for the caller's required result."
CLAIM = {
    "title": "Supported caller returns zero",
    "body": "The supported caller gets zero despite the nonzero requirement.",
}
POLICY = "Release contract v2\nThe supported caller must receive a nonzero result.\n"
OTHER = "Release contract v2\nThe settings page uses the updated layout.\n"


def needs_evidence(source):
    return {
        "verdict": "needs_evidence",
        "source_ids": [source],
        "inferences": [],
        "missing_fact": MISSING,
        "recovery_condition": RECOVERY,
    }


def test_recovery_signature_reports_all_invalid_ids_and_source_scopes():
    task = {
        "inferences": [
            {
                "inference_id": "policy",
                "text": "The contract applies.",
                "source_ids": ["policy-original", "policy-context"],
            },
            inference("trigger", "The implementation returns zero.", "code-original"),
            inference("limit", "The scenario is conditional.", "limit-original"),
        ],
        "uses": [
            {"use_id": "historical-premise", "inference_id": "policy"},
            {"use_id": "approval-trigger", "inference_id": "trigger"},
            {"use_id": RECOVERY_REVIEW_USE, "inference_id": "policy"},
        ],
        "obligations": {"recovery_review": {"inference_id": "policy", "source_id": "policy-original"}},
    }
    rejected = {
        "verdict": "supported",
        "inference_checks": [
            {"inference_id": "policy", "source_ids": ["policy-orignal", "code-original"]},
            {"inference_id": "trigger", "source_ids": []},
            {"inference_id": "policy", "source_ids": ["policy-context"]},
            {"inference_id": "invented", "source_ids": ["code-original"]},
        ],
        "supported_use_ids": ["historical-premise", "historical-premise", "invented-use"],
    }
    evidence = ["policy-original", "policy-context", "code-original", "limit-original"]
    before = json.dumps(rejected)
    with pytest.raises(ValueError) as error:
        validate_inference_decision(task, rejected, evidence)
    for expected in (
        "missing IDs ['limit'], duplicate IDs ['policy'], unknown IDs ['invented']",
        "missing IDs ['approval-trigger', 'recovery_review.inference_id'], duplicate IDs ['historical-premise'], "
        "unknown IDs ['invented-use']",
        "inference_checks[0].source_ids. Outside IDs ['code-original', 'policy-orignal']. "
        "Allowed IDs ['policy-context', 'policy-original']",
        "inference_checks[1].source_ids. Outside IDs []. Allowed IDs ['code-original']",
        "the independent recovery_review.inference_id check must cite policy-original "
        "in inference_checks[2].source_ids",
    ):
        assert expected in str(error.value)
    assert json.dumps(rejected) == before

    legacy_task = {**task, "obligations": {}}
    with pytest.raises(ValueError) as legacy:
        validate_inference_decision(legacy_task, rejected, evidence)
    assert str(legacy.value) == "support requires exactly one cited check for every frozen inference ID"

    corrected = {
        "verdict": "supported",
        "inference_checks": [
            {"inference_id": "policy", "source_ids": ["policy-original"]},
            {"inference_id": "trigger", "source_ids": ["code-original"]},
            {"inference_id": "limit", "source_ids": ["limit-original"]},
        ],
        "supported_use_ids": ["historical-premise", "approval-trigger", RECOVERY_REVIEW_USE],
    }
    validate_inference_decision(task, corrected, evidence)
    with pytest.raises(ValueError, match="must cite policy-original"):
        validate_inference_decision(
            task,
            {**corrected, "inference_checks": corrected["inference_checks"][1:] + [rejected["inference_checks"][2]]},
            evidence,
        )


@pytest.mark.parametrize("route", ["direct", "encoded", "reuse", "unrelated", "active-missing"])
async def test_active_recovery_uses_an_independently_signed_proof(tmp_path, monkeypatch, route):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, RECOVERY_PROOF_PUBLIC_TEXT_CONTRACT)
    monkeypatch.setattr(
        "reviewforge.review_delivery.integration.conversation_protocols",
        lambda _: {"verifier": {"provider": "opencode-go", "native_history": True}},
    )
    historical = {"title": "Supported result", "body": "A supported caller receives zero."}
    before_revision = route == "active-missing"
    reuse = route in {"reuse", "active-missing"}
    first_steps = {}
    other_session_ids = []

    def reviewer(messages, turn):
        if turn == 1:
            response = call("read_source", {"path": "logic.py"}, turn)
            if route == "encoded":
                response.tool_calls[:0] = [
                    {
                        "name": "read_source",
                        "args": {"side": side, "path": "logic.py", "start_line": 1, "end_line": 1},
                        "id": f"historical-{side}",
                    }
                    for side in ("base", "head")
                ]
            return response
        if turn == 2:
            if route == "encoded":
                other_session_ids.extend(
                    json.loads(message.content)["source_id"]
                    for message in messages
                    if getattr(message, "tool_call_id", "") in {"historical-base", "historical-head"}
                )
                assert len(set(other_session_ids)) == 2
            return call("submit_finding", {"claim": historical, "source_ids": [source_id(messages)]}, turn)
        if turn == 3 and not before_revision:
            previous = last_result(messages)
            return propose_update(
                previous, CLAIM, previous["verification"]["source_ids"][0], "Clarify the return requirement", turn
            )
        return call("finish_review", {"summary": "Checked the result", "gaps": []}, turn)

    def initial_verifier(messages, turn):
        task = json.loads(messages[1].content)
        if task.get("phase") == SHARED_INFERENCE_CHECK:
            assert RECOVERY_REVIEW_USE not in {row["use_id"] for row in task["uses"]}
            return call("submit_inference_check", support_inferences(task), turn)
        assert "recovery" not in task
        revision, code = task["revision"], task["lead_source_ids"][0]
        step = first_steps[revision] = first_steps.get(revision, 0) + 1
        if step == 1:
            return call("read_saved_source", {"source_id": code}, turn)
        if revision == 1:
            return call("submit_verdict", needs_evidence(code), turn)
        return call(
            "request_finding_revision",
            {
                "absence_claims": [],
                "affected_text": "despite the nonzero requirement",
                "counterexample": "could-allow-zero",
                "narrower_defect": "code",
                "revision_direction": "Supply the contract or drop the requirement claim.",
                "inferences": [
                    inference("could-allow-zero", "The code alone does not establish a required result.", code),
                    inference("code", "The exported value is zero.", code),
                ],
            },
            turn,
        )

    lead, initial = NativeModel(reviewer), NativeModel(initial_verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, initial)
    try:
        initial_result = await entry.run(state())
        history, gap = initial_result["verdicts"][0], initial_result["verdicts"][-1]
        expected_history = ["needs_evidence"] if before_revision else ["needs_evidence", "revise"]
        assert [verdict["verdict"] for verdict in initial_result["verdicts"]] == expected_history
        assert (history["id"] == gap["id"]) == before_revision and remote["posts"] == 0
        text = OTHER if route == "unrelated" else POLICY
        document = tmp_path / "release-contract.txt"
        document.write_bytes(text.encode())
        material = supply_recovery_evidence(
            tmp_path,
            initial_result["run_id"],
            gap["finding_id"],
            finding_revision=gap["finding_revision"],
            gap_verdict_id=gap["id"],
            document_path=document,
            source_url="https://example.test/releases/v2/contract",
            source_revision="v2",
            sha256=hashlib.sha256(text.encode()).hexdigest(),
            disputed_premise=None if before_revision else DISPUTED,
        )
        supplement = material["source_id"]
        excerpt = text.splitlines()[-1]
        graph = []
        primary_step = 0
        direct_review = {"inference_id": "policy", "source_excerpt": excerpt}
        encoded_review = json.dumps(direct_review)
        type_error = "is not of type 'object'"
        bad_encodings = (
            (encoded_review[:-1] + ', "inference_id": "policy"}', type_error),
            (encoded_review + " {}", type_error),
            ("[]", type_error),
            (json.dumps(encoded_review), type_error),
            (json.dumps({**direct_review, "extra": True}), "Additional properties are not allowed"),
            (
                json.dumps({**direct_review, "source_excerpt": "The policy never says this."}),
                "must quote the exact supplied original",
            ),
        )

        def recovered_verifier(messages, turn):
            nonlocal primary_step
            task = json.loads(messages[1].content)
            if task.get("phase") == SHARED_INFERENCE_PARAGRAPH:
                return call("submit_inference_paragraph", support_paragraph(task), turn)
            if task.get("phase") == SHARED_INFERENCE_CHECK:
                answer = support_inferences(task)
                if task["verdict"] != "accept":
                    assert RECOVERY_REVIEW_USE not in answer["supported_use_ids"]
                    return call("submit_inference_check", answer, turn)
                graph.append(task)
                active = task["obligations"]["recovery_review"]
                assert (active["gap_verdict_id"], active["source_id"], active["source_excerpt"]) == (
                    gap["id"],
                    supplement,
                    excerpt,
                )
                if before_revision:
                    assert active["missing_fact"] == MISSING and active["recovery_condition"] == RECOVERY
                else:
                    assert active["disputed_premise"] == DISPUTED and active["revision_request"]["affected_text"]
                assert task["obligations"]["approval_basis"]["trigger_source_ids"] == [code_id]
                assert {row["id"] for row in task["originals"]} == {code_id, supplement}
                assert {row["use_id"] for row in task["uses"] if row.get("inference_id") == "policy"} >= {
                    RECOVERY_REVIEW_USE,
                    "premise_reviews.0.reason",
                }
                if route == "unrelated":
                    return call(
                        "submit_inference_check",
                        {
                            "verdict": "revise",
                            "objections": [
                                {
                                    "use_id": RECOVERY_REVIEW_USE,
                                    "affected_text": "requires a nonzero result for this caller",
                                    "reason": "The quoted layout update does not establish a result requirement.",
                                    "source_ids": [supplement],
                                    "recovery_condition": RECOVERY,
                                }
                            ],
                        },
                        turn,
                    )
                if len(graph) == 1:
                    answer["supported_use_ids"].remove(RECOVERY_REVIEW_USE)
                elif len(graph) == 2:
                    assert "every exact formal use" in last_result(messages)["error"]
                    if route in {"direct", "encoded"}:
                        policy_check = next(
                            row for row in answer["inference_checks"] if row["inference_id"] == "policy"
                        )
                        policy_check["source_ids"] = [code_id]
                else:
                    assert (
                        f"the independent {RECOVERY_REVIEW_USE} check must cite {supplement}"
                        in last_result(messages)["error"]
                    )
                return call("submit_inference_check", answer, turn)

            assert task["recovery"]["gap_verdict_id"] == gap["id"]
            if before_revision:
                assert task["recovery"]["missing_fact"] == MISSING
            else:
                assert task["recovery"]["disputed_premise"] == DISPUTED
            primary_step += 1
            if primary_step == 1:
                return call("read_saved_source", {"source_id": code_id}, turn)
            if primary_step == 3 and route in {"direct", "encoded"}:
                error = last_result(messages)["error"]
                assert "source not delivered to verifier" in error
                if route == "encoded":
                    undelivered, delivered = error.split("Submitted originals delivered to this verifier:")
                    assert all(source_id in undelivered for source_id in [supplement, *other_session_ids])
                    assert code_id in delivered and '"path":"logic.py"' in delivered
            if primary_step == (3 if route in {"direct", "encoded"} else 2):
                return call("read_saved_source", {"source_id": supplement}, turn)

            proposal = {
                "absence_claims": [],
                "reason": "combined",
                "approval_basis": {"reachable_trigger": "code", "limiting_case": "code", "compatibility": "combined"},
                "inferences": [
                    inference("code", "The exported value is zero.", code_id),
                    inference("policy", "The release contract requires a nonzero result for this caller.", supplement),
                    {
                        "inference_id": "combined",
                        "text": "The exported zero conflicts with the contract's required result.",
                        "source_ids": [code_id, supplement],
                    },
                ],
                "premise_reviews": [
                    {
                        "premise_id": history["id"],
                        "disposition": "supported",
                        "reason": "policy",
                        "source_id": supplement,
                        "source_excerpt": excerpt,
                    }
                ],
                "body_inferences": [
                    {"unit_id": unit["unit_id"], "inference_ids": ["combined"]}
                    for unit in task["amendment"]["candidate_units"]
                ],
                "change_reviews": [
                    {"change_id": row["id"], "reason": "combined"} for row in task["amendment"]["changes"]
                ],
            }
            if route in {"direct", "encoded"}:
                proposal["inferences"][1]["source_ids"].append(code_id)
            direct = {"inference_id": "policy", "source_excerpt": excerpt}
            if route == "direct":
                if primary_step == 4:
                    return call("approve_public_text", proposal, turn)
                if primary_step == 5:
                    assert f"approve active gap {gap['id']} with recovery_review" in last_result(messages)["error"]
                    direct["gap_verdict_id"] = history["id"]
                if primary_step == 6:
                    assert f"must match the active gap {gap['id']}" in last_result(messages)["error"]
                    direct["inference_id"] = "code"
                if primary_step == 7:
                    assert "requires a local inference citing" in last_result(messages)["error"]
                    direct["source_excerpt"] = "Quote not in the supplied file."
                if primary_step == 8:
                    assert "must quote the exact supplied original" in last_result(messages)["error"]
            if route == "unrelated" and primary_step == 4:
                receipt = last_result(messages)
                assert receipt["objections"][0]["use_id"] == RECOVERY_REVIEW_USE
                args = {**needs_evidence(supplement), "source_ids": receipt["frozen_source_ids"]}
                return call("submit_verdict", args, turn)
            if route == "encoded":
                index = primary_step - 4
                if primary_step == 2:
                    proposal["inferences"][1]["source_ids"].extend(other_session_ids)
                if index > 0:
                    assert bad_encodings[index - 1][1] in last_result(messages)["error"]
                proposal["recovery_review"] = (
                    bad_encodings[index][0] if 0 <= index < len(bad_encodings) else encoded_review
                )
            else:
                proposal["recovery_review"] = {"reuse_premise_id": history["id"]} if reuse else direct
            return call("approve_public_text", proposal, turn)

        code_id = gap["source_ids"][0]
        lead._forbidden = True
        recovered = NativeModel(recovered_verifier)
        entry._model_router.get_llm = lambda role: lead if role == "v42_reviewer" else recovered
        result = await entry.run(state())
        current = result["verdicts"][-1]
        assert result["verdicts"][:-1] == initial_result["verdicts"]
        assert (
            current["task_id"] == material["verification_id"] and current["finding_revision"] == gap["finding_revision"]
        )
        assert result["comments_sent"] == remote["posts"] == int(route != "unrelated")
        database = next(tmp_path.rglob("review.sqlite"))
        with closing(DeliveryStore.reopen(database)) as store:
            assert set(graph[0]["obligations"]["recovery_review"]) >= {
                "gap_verdict_id",
                "source_id",
                "inference_id",
                "source_excerpt",
            }
            assert supplement in store.delivered_sources(material["session_id"])
            assert supplement in store.delivered_sources(EditorialCheck(graph[0]).session_id)
            if route == "encoded":
                proposals = [
                    call["args"]["recovery_review"]
                    for turn in store.list_turns(material["session_id"])
                    if turn["payload"]["type"] == "response"
                    for call in turn["payload"]["raw_message"][0]["data"]["tool_calls"]
                    if call["name"] == "approve_public_text"
                ]
                assert proposals == [encoded_review, *(text for text, _ in bad_encodings), encoded_review]
        if route == "unrelated":
            assert current["verdict"] == "needs_evidence" and "recovery_review" not in current
        else:
            assert current["verdict"] == "accept" and current["approved_text"] == public_text(
                historical if before_revision else CLAIM
            )
            assert current["approval_basis"]["trigger_source_ids"] == [code_id]
            review = current["recovery_review"]
            assert review == {
                "gap_verdict_id": gap["id"],
                "inference_id": "policy",
                "source_id": supplement,
                "source_excerpt": excerpt,
                **({"reuse_premise_id": history["id"]} if reuse else {}),
            }
        recovered._forbidden = True
        assert (await entry.run(state()))["verdicts"] == result["verdicts"]
        assert remote["posts"] == int(route != "unrelated") and remote["patches"] == 0
    finally:
        await github.close()
