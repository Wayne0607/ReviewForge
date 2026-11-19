import json

import pytest

from reviewforge.review_delivery.contracts import PUBLIC_TEXT_ENV
from reviewforge.review_delivery.decision_reason import DECISION_REASON_CHECK
from reviewforge.review_delivery.editorial import ASSERTION_CHECK, ASSERTION_SELECTION
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_amendment_runtime import approve, propose_update
from tests.test_review_delivery_entry import NativeModel, Workspace, call, product, source_id, state
from tests.test_review_delivery_public_text import last_result, public_text

CODE = "def decode(token: int | str):\n    return token.strip()\n"
TRIGGER = "If a caller passes integer 5, `decode()` raises `AttributeError` when it calls `.strip()`."
GOVERNING_CONDITION = "If a caller passes integer 5 to `decode()`"
PRECEDING_TRIGGER = GOVERNING_CONDITION + ", the function receives an integer."
SCOPED_CONSEQUENCE = "For that input, the call to `.strip()` raises `AttributeError`."
OVERSTATEMENT = "All callers pass integers to `decode()`."
ROLLOUT = "The supported rollout mixes workers that send integer tokens with new readers."
MISSING = "Whether the supported rollout sends integer tokens from old workers to the new readers."
CONDITION = "Provide the applicable mixed-release compatibility contract."
NARROW = {"title": "Integer input fails to decode", "body": TRIGGER}


def editorial_reply(task, turn, verdict, count, remote):
    assert remote["posts"] == (task["target"] == "approved_baseline") and remote["patches"] == 0
    (original,) = task["originals"]
    assert original["content"] == CODE
    sid = original["id"]
    if verdict == "supported":
        args = {
            "verdict": verdict,
            "reason": "The description is limited to integers.",
            "unit_reviews": [
                {
                    "unit_id": unit["unit_id"],
                    "reason": "The annotation allows integer 5, whose type has no strip method.",
                    "source_ids": [sid],
                    **(
                        {"original_excerpts": [{"source_id": sid, "text": "return token.strip()"}]}
                        if task.get("phase") == ASSERTION_CHECK
                        else {}
                    ),
                }
                for unit in task["units"]
            ],
        }
    elif verdict == "revise":
        unit = next(unit for unit in task["units"] if OVERSTATEMENT in unit["text"])
        args = {
            "verdict": verdict,
            "reason": "This sentence claims an observed caller behavior.",
            "unit_id": unit["unit_id"],
            "affected_text": OVERSTATEMENT if count > 1 else "The comment claims all calls use integers.",
            "source_ids": [sid],
            "counterexample": 'A caller can pass the string "5" and decoding returns "5".',
            "revision_direction": "Remove the assertion about all callers and retain the explicit input condition.",
            "narrower_defect": TRIGGER,
            "narrower_source_ids": [sid],
        }
    else:
        unit = next(unit for unit in task["units"] if ROLLOUT in unit["text"])
        args = {
            "verdict": verdict,
            "reason": "The decoder's annotation does not determine what old workers send under the rollout contract.",
            "unit_id": unit["unit_id"],
            "affected_text": ROLLOUT,
            "source_ids": [sid],
            "missing_fact": MISSING,
            "recovery_condition": CONDITION,
        }
    return call("submit_editorial_check", args, turn)


def verify_editorial_audit(tmp_path, check_inputs, finding_id, verdict, *, phase=None):
    ledger = DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))
    try:
        sessions = {}
        for session in ledger.list_sessions():
            if session["role"] == "editorial":
                turns = [turn["payload"] for turn in ledger.list_turns(session["id"])]
                first = next(turn for turn in turns if turn["type"] == "request")
                task = json.loads(first["messages"][1]["data"]["content"])
                sessions[task.get("phase")] = (session, turns)
        session, events = sessions[phase]
        requests = [event for event in events if event["type"] == "request"]
        assert len(requests) == len(check_inputs)
        (result,) = [event["result"] for event in events if event["type"] == "complete"]
        if phase == ASSERTION_SELECTION:
            assert len(result["targets"]) == len(check_inputs[0]["disputes"])
        else:
            assert result["verdict"] == verdict
        assert {req["messages"][1]["data"]["content"] for req in requests} == {
            json.dumps(check_inputs[0], ensure_ascii=False, sort_keys=True)
        }
        assert {tuple(request["source_ids"]) for request in requests} == {
            tuple(source["id"] for source in check_inputs[0].get("originals", []))
        }
        assert ledger.delivered_sources(session["id"]) == [
            source["id"] for source in check_inputs[0].get("originals", [])
        ]
        assert check_inputs[0]["finding_id"] == finding_id
    finally:
        ledger.close()


@pytest.mark.parametrize(
    ("profile", "editorial_verdict", "interrupt_after_selection"),
    [
        (profile, verdict, False)
        for profile in ("public-text-6", "public-text-7")
        for verdict in ("revise", "needs_evidence", "supported")
    ]
    + [("public-text-7", "supported", True)],
)
async def test_editorial_checks_conditional_candidate_before_publication(
    tmp_path, monkeypatch, editorial_verdict, profile, interrupt_after_selection
):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, profile)
    focused = profile == "public-text-7"
    monkeypatch.setattr(Workspace, "read_bytes", lambda *_: CODE.encode())
    monkeypatch.setattr(
        "reviewforge.review_delivery.integration.conversation_protocols",
        lambda _: {"verifier": {"provider": "opencode-go", "native_history": True}},
    )
    initial = {**NARROW, "body": ROLLOUT + " " + TRIGGER}
    candidate = {
        "revise": {**NARROW, "body": OVERSTATEMENT + " " + TRIGGER},
        "needs_evidence": {**NARROW, "body": "Upgrade behavior. " + ROLLOUT},
        "supported": {**NARROW, "body": PRECEDING_TRIGGER + " " + SCOPED_CONSEQUENCE} if focused else NARROW,
    }[editorial_verdict]
    check_inputs = []
    selection_inputs = []
    verifier_steps = {}
    interrupted = False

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
        nonlocal interrupted
        task = json.loads(messages[1].content)
        phase = task.get("phase")
        if phase == ASSERTION_SELECTION:
            assert not {"originals", "approval_basis", "unit_citations", "source_inventory"}.intersection(task)
            assert "".join(unit["text"] for unit in task["units"]) == public_text(candidate)
            selection_inputs.append(task)
            (dispute,) = task["disputes"]
            selected_text = {
                "supported": SCOPED_CONSEQUENCE,
                "revise": OVERSTATEMENT,
                "needs_evidence": ROLLOUT,
            }[editorial_verdict]
            unit = next(unit for unit in task["units"] if selected_text in unit["text"])
            governing = []
            if editorial_verdict == "supported":
                condition = next(unit for unit in task["units"] if PRECEDING_TRIGGER in unit["text"])
                governing.append({"unit_id": condition["unit_id"], "text": GOVERNING_CONDITION})
            elif editorial_verdict == "revise":
                if len(selection_inputs) == 1:
                    later = next(unit for unit in task["units"] if TRIGGER in unit["text"])
                    governing.append({"unit_id": later["unit_id"], "text": TRIGGER})
                else:
                    assert "preceding the selected assertion" in last_result(messages)["error"]
            return call(
                "select_disputed_assertions",
                {
                    "targets": [
                        {
                            "premise_id": dispute["premise_id"],
                            "unit_id": unit["unit_id"],
                            "governing_conditions": governing,
                        }
                    ]
                },
                turn,
            )
        if phase == ASSERTION_CHECK:
            if interrupt_after_selection and not interrupted:
                interrupted = True
                raise RuntimeError("stop after the scope selection was saved")
            assert len(task["units"]) == 1 and "public_text" not in task and "disputes" not in task
            (assertion,) = task["assertions"]
            if editorial_verdict == "revise":
                assert OVERSTATEMENT in task["units"][0]["text"]
                assert TRIGGER not in messages[1].content
                assert not assertion["governing_conditions"]
                if check_inputs:
                    assert "must quote exact wording" in last_result(messages)["error"]
            if editorial_verdict == "supported":
                assert SCOPED_CONSEQUENCE in task["units"][0]["text"]
                assert [row["text"] for row in assertion["governing_conditions"]] == [GOVERNING_CONDITION]
                assert PRECEDING_TRIGGER not in messages[1].content
            check_inputs.append(task)
            return editorial_reply(task, turn, editorial_verdict, len(check_inputs), remote)
        if task.get("target") == "candidate":
            assert "".join(unit["text"] for unit in task["units"]) == public_text(candidate)
            assert task["inherited_premises"][0]["missing_fact"] == MISSING
            assert task["unit_citations"][0]["prior_affected_text"] == ROLLOUT
            if check_inputs:
                assert "must quote exact wording" in last_result(messages)["error"]
            check_inputs.append(task)
            return editorial_reply(task, turn, editorial_verdict, len(check_inputs), remote)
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
                    "reason": "The decoder does not define what the supported rollout sends.",
                    "missing_fact": MISSING,
                    "recovery_condition": CONDITION,
                },
                turn,
            )
        amendment = task["amendment"]
        decision = approve(
            sid,
            TRIGGER,
            'A string "5" is accepted.',
            "The local decoder defect is independent of rollout policy.",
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
        report = await entry.run(state())
        if interrupt_after_selection:
            assert report["runtime"]["error"]["message"] == "stop after the scope selection was saved"
            assert interrupted and len(selection_inputs) == 1 and not check_inputs
            assert remote["posts"] == remote["patches"] == 0
            report = await entry.run(state())
            assert len(selection_inputs) == 1 and len(check_inputs) == 1
            assert list(verifier_steps.values()) == [2, 2]
        verdicts = report["verdicts"]
        accepted = editorial_verdict == "supported"
        assert [v["verdict"] for v in verdicts] == ["needs_evidence", "accept" if accepted else editorial_verdict], (
            report["runtime"]
        )
        assert len(report["findings"]) == 1
        assert report["confirmed"] == remote["posts"] == int(accepted)
        assert remote["patches"] == 0
        if accepted:
            assert remote["comments"][0]["body"].startswith(public_text(candidate) + "\n\n")
        elif editorial_verdict == "revise":
            assert verdicts[1]["revision_request"]["affected_text"] == OVERSTATEMENT
            assert "the string" in verdicts[1]["revision_request"]["counterexample"]
        else:
            assert verdicts[1]["missing_fact"] == MISSING
            assert verdicts[1]["recovery_condition"] == CONDITION
        verifier_sessions, editorial_sessions, selection_sessions = set(), set(), set()
        for inputs, options in independent._inputs:
            provider_session = options["extra_headers"]["x-opencode-session"]
            packet = json.loads(inputs[1].content)
            if packet.get("phase") == ASSERTION_SELECTION:
                selection_sessions.add(provider_session)
                assert [tool["function"]["name"] for tool in options["tools"]] == ["select_disputed_assertions"]
            elif packet.get("target") == "candidate":
                editorial_sessions.add(provider_session)
                assert [tool["function"]["name"] for tool in options["tools"]] == ["submit_editorial_check"]
            else:
                verifier_sessions.add(provider_session)
        assert len(editorial_sessions) == 1 and editorial_sessions.isdisjoint(verifier_sessions)
        finding_id = report["findings"][0]["id"]
        if focused:
            assert len(selection_sessions) == 1
            assert selection_sessions.isdisjoint(verifier_sessions | editorial_sessions)
            verify_editorial_audit(tmp_path, selection_inputs, finding_id, None, phase=ASSERTION_SELECTION)
        verify_editorial_audit(
            tmp_path, check_inputs, finding_id, editorial_verdict, phase=ASSERTION_CHECK if focused else None
        )
        lead._forbidden = independent._forbidden = True
        assert (await entry.run(state()))["verdicts"] == verdicts
        assert remote["posts"] == int(accepted) and remote["patches"] == 0
    finally:
        await github.close()


@pytest.mark.parametrize("old_overstates", [False, True])
@pytest.mark.parametrize("profile", ["public-text-6", "public-text-9"])
async def test_editorial_checks_exact_prior_approval_before_retention(tmp_path, monkeypatch, old_overstates, profile):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, profile)
    monkeypatch.setattr(Workspace, "read_bytes", lambda *_: CODE.encode())
    initial = {**NARROW, "body": OVERSTATEMENT + " " + TRIGGER} if old_overstates else NARROW
    candidate = {**initial, "body": initial["body"] + " " + ROLLOUT}
    editorial_verdict = "revise" if old_overstates else "supported"
    check_inputs = []
    reason_checks = []
    original_id = None

    def reviewer(messages, turn):
        nonlocal original_id
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": initial, "source_ids": [source_id(messages)]}, turn)
        if turn == 3:
            original_id = remote["comments"][0]["id"]
            result = last_result(messages)
            return propose_update(
                result, candidate, result["verification"]["source_ids"][0], "Explain rollout impact.", turn
            )
        return call("finish_review", {"summary": "Checked the decoder", "gaps": []}, turn)

    def verifier(messages, turn):
        task = json.loads(messages[1].content)
        if task.get("phase") == DECISION_REASON_CHECK:
            reason_checks.append(task)
            assert task["verdict"] == "reject" and task["approved_baseline_text"] == public_text(initial)
            expected_fields = {"reason"} if old_overstates else {"reason", "prior_approval_review.reason"}
            assert {field["field_id"] for field in task["fields"]} == expected_fields
            sid = task["originals"][0]["id"]
            return call(
                "submit_decision_reason_check",
                {
                    "verdict": "supported",
                    "field_reviews": [
                        {
                            "field_id": field["field_id"],
                            "reason": "The original contains the decoder implementation and no rollout contract.",
                            "source_ids": [sid],
                        }
                        for field in task["fields"]
                    ],
                },
                turn,
            )
        if task.get("target") == "approved_baseline":
            assert "".join(unit["text"] for unit in task["units"]) == public_text(initial)
            check_inputs.append(task)
            return editorial_reply(task, turn, editorial_verdict, 2, remote)
        sid = task["lead_source_ids"][0]
        if turn in (1, 3):
            return call("read_saved_source", {"source_id": sid}, turn)
        if task["revision"] == 1:
            return call(
                "approve_public_text", approve(sid, TRIGGER, "Strings work.", "The trigger is supported."), turn
            )
        baseline = task["amendment"]["approved_baseline"]
        return call(
            "submit_verdict",
            {
                "verdict": "reject",
                "source_ids": [sid],
                "reason": "The original establishes no rollout contract.",
                "prior_approval_review": {
                    "verdict_id": baseline["verdict_id"],
                    "disposition": "retain",
                    "reason": "The actual decoder can fail on an integer input.",
                    "source_ids": [sid],
                },
            },
            turn,
        )

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        report = await entry.run(state())
        assert len(reason_checks) == int(profile == "public-text-9")
        assert [v["verdict"] for v in report["verdicts"]] == ["accept", "reject"], report["runtime"]
        assert remote["posts"] == 1 and remote["patches"] == int(old_overstates)
        (comment,) = remote["comments"]
        assert comment["id"] == original_id
        prior = report["verdicts"][-1]["prior_approval_review"]
        if old_overstates:
            assert prior["disposition"] == "invalidate" and prior["affected_text"] == OVERSTATEMENT
            assert report["confirmed"] == 0
            assert comment["body"].startswith("**Retracted")
        else:
            assert prior["disposition"] == "retain"
            assert report["confirmed"] == 1
            assert comment["body"].startswith(public_text(initial) + "\n\n")
        verify_editorial_audit(tmp_path, check_inputs, report["findings"][0]["id"], editorial_verdict)
        lead._forbidden = independent._forbidden = True
        assert (await entry.run(state()))["verdicts"] == report["verdicts"]
        assert remote["posts"] == 1 and remote["patches"] == int(old_overstates)
    finally:
        await github.close()
