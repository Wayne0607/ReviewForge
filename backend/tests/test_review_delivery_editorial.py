import json

import pytest

from reviewforge.review_delivery.contracts import PUBLIC_TEXT_ENV
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_amendment_runtime import approve, propose_update
from tests.test_review_delivery_entry import NativeModel, Workspace, call, product, source_id, state
from tests.test_review_delivery_public_text import last_result, public_text

CODE = "def decode(token: int | str):\n    return token.strip()\n"
TRIGGER = "If a caller passes integer 5, `decode()` raises `AttributeError` when it calls `.strip()`."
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


def verify_editorial_audit(tmp_path, check_inputs, finding_id, verdict):
    ledger = DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))
    try:
        (session,) = [session for session in ledger.list_sessions() if session["role"] == "editorial"]
        events = [turn["payload"] for turn in ledger.list_turns(session["id"])]
        requests = [event for event in events if event["type"] == "request"]
        assert len(requests) == len(check_inputs)
        assert [event["result"]["verdict"] for event in events if event["type"] == "complete"] == [verdict]
        assert {req["messages"][1]["data"]["content"] for req in requests} == {
            json.dumps(check_inputs[0], ensure_ascii=False, sort_keys=True)
        }
        assert {tuple(request["source_ids"]) for request in requests} == {
            tuple(source["id"] for source in check_inputs[0]["originals"])
        }
        assert ledger.delivered_sources(session["id"]) == [source["id"] for source in check_inputs[0]["originals"]]
        assert check_inputs[0]["finding_id"] == finding_id
    finally:
        ledger.close()


@pytest.mark.parametrize("editorial_verdict", ["revise", "needs_evidence", "supported"])
async def test_editorial_checks_conditional_candidate_before_publication(tmp_path, monkeypatch, editorial_verdict):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, "public-text-6")
    monkeypatch.setattr(Workspace, "read_bytes", lambda *_: CODE.encode())
    monkeypatch.setattr(
        "reviewforge.review_delivery.integration.conversation_protocols",
        lambda _: {"verifier": {"provider": "opencode-go", "native_history": True}},
    )
    initial = {**NARROW, "body": ROLLOUT + " " + TRIGGER}
    candidate = {
        "revise": {**NARROW, "body": OVERSTATEMENT + " " + TRIGGER},
        "needs_evidence": {**NARROW, "body": "Upgrade behavior. " + ROLLOUT},
        "supported": NARROW,
    }[editorial_verdict]
    check_inputs = []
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
        verifier_sessions, editorial_sessions = set(), set()
        for inputs, options in independent._inputs:
            provider_session = options["extra_headers"]["x-opencode-session"]
            if json.loads(inputs[1].content).get("target") == "candidate":
                editorial_sessions.add(provider_session)
                assert [tool["function"]["name"] for tool in options["tools"]] == ["submit_editorial_check"]
            else:
                verifier_sessions.add(provider_session)
        assert len(editorial_sessions) == 1 and editorial_sessions.isdisjoint(verifier_sessions)
        verify_editorial_audit(tmp_path, check_inputs, report["findings"][0]["id"], editorial_verdict)
        lead._forbidden = independent._forbidden = True
        assert (await entry.run(state()))["verdicts"] == verdicts
        assert remote["posts"] == int(accepted) and remote["patches"] == 0
    finally:
        await github.close()


@pytest.mark.parametrize("old_overstates", [False, True])
async def test_editorial_checks_exact_prior_approval_before_retention(tmp_path, monkeypatch, old_overstates):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, "public-text-6")
    monkeypatch.setattr(Workspace, "read_bytes", lambda *_: CODE.encode())
    initial = {**NARROW, "body": OVERSTATEMENT + " " + TRIGGER} if old_overstates else NARROW
    candidate = {**initial, "body": initial["body"] + " " + ROLLOUT}
    editorial_verdict = "revise" if old_overstates else "supported"
    check_inputs = []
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
