import json
from contextlib import closing

import pytest

from reviewforge.review_delivery.contracts import (
    CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT,
    DECISIVE_PREMISE_PUBLIC_TEXT_CONTRACT,
    PUBLIC_TEXT_ENV,
    Binding,
)
from reviewforge.review_delivery.editorial import EditorialCheck, EditorialCheckRequiredError
from reviewforge.review_delivery.shared_inferences import SHARED_INFERENCE_CHECK, SHARED_INFERENCE_PARAGRAPH
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_amendment_runtime import propose_update
from tests.test_review_delivery_amendment_store import verify
from tests.test_review_delivery_entry import BASE, HEAD, NativeModel, Workspace, call, product, source_id, state
from tests.test_review_delivery_proof_references import inference, record_check, support_inferences
from tests.test_review_delivery_public_text import last_result, public_text

CODE = "def parse(value):\n    return value.strip()\n"
BROAD = {
    "title": "Check parser inputs",
    "body": "The deployed web adapter passes integer 5 to parse, so it raises AttributeError.",
}
NARROW = {
    "title": "Check parser inputs",
    "body": "If a caller passes the integer 5, parse receives that integer.\n\n"
    "For that input, calling strip on the argument raises AttributeError.",
}
CONDITION = "If a caller passes the integer 5"
FEATURE_CONDITION = "When the parser feature is enabled"
DEPLOYED_ASSERTION = "the deployed web adapter passes integer 5 to parse"


def source_witness(premise, source_id, text):
    return {"premise": premise, "original_excerpt": {"source_id": source_id, "text": text}}


def support(unit, reason, checks):
    return {"unit_reviews": [{"unit_id": unit, "verdict": "supported", "reason": reason, "premise_checks": checks}]}


def approve(task, trigger, turn, *, non_assertive, limit="A string provides the strip method.", unbound=False):
    sid = task["lead_source_ids"][0]
    amendment = task["amendment"]
    return call(
        "approve_public_text",
        {
            "absence_claims": [],
            "reason": "reachable",
            "approval_basis": {
                "reachable_trigger": "reachable",
                "limiting_case": "limit",
                "compatibility": "reachable",
            },
            "inferences": [inference("reachable", trigger, sid), inference("limit", limit, sid)],
            "body_inferences": [
                {
                    "unit_id": unit["unit_id"],
                    "inference_ids": [] if unbound or unit["text"].strip() == non_assertive else ["reachable"],
                }
                for unit in amendment["candidate_units"]
            ],
        },
        turn,
    )


@pytest.fixture
def profile(monkeypatch):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, DECISIVE_PREMISE_PUBLIC_TEXT_CONTRACT)
    monkeypatch.setattr(
        "reviewforge.review_delivery.integration.conversation_protocols",
        lambda _: {"verifier": {"provider": "opencode-go", "native_history": True}},
    )


def test_counterexample_requires_the_frozen_condition_and_concrete_application():
    early = {"unit_id": "candidate:2", "text": NARROW["body"].split("\n\n")[0]}
    unit = {"unit_id": "candidate:3", "text": "For that input, parse raises ValueError."}
    condition = {"unit_id": early["unit_id"], "text": CONDITION}
    check = EditorialCheck(
        {
            "phase": SHARED_INFERENCE_PARAGRAPH,
            "units": [unit],
            "public_units": [early, unit],
            "condition_bindings": [{"unit_id": unit["unit_id"], "conditions": [condition]}],
            "disputes": [],
            "inferences": [inference("parse", "Parse invokes strip.", "code")],
            "body_inferences": [{"unit_id": unit["unit_id"], "inference_ids": ["parse"]}],
            "originals": [{"id": "code", "content": CODE, "snapshot_side": "head", "metadata": {"path": "logic.py"}}],
        }
    )
    objection = {
        "unit_id": unit["unit_id"],
        "verdict": "revise",
        "reason": "An absent attribute raises AttributeError.",
        "premise_ids": [],
        "source_ids": ["code"],
        "affected_text": "raises ValueError",
        "counterexample": "Passing integer 5 invokes an absent strip attribute and raises AttributeError.",
        "revision_direction": "Name AttributeError.",
        "narrower_defect": "Integer input raises AttributeError at the strip call.",
        "narrower_source_ids": ["code"],
    }
    original = source_witness("The code invokes strip", "code", "value.strip()")
    conditional = {"premise": "The caller passes the integer 5", "public_condition": condition}
    with pytest.raises(ValueError, match="omitted exact bound public conditions"):
        check.validate({"unit_reviews": [{**objection, "premise_checks": [original]}]})
    with pytest.raises(ValueError, match="concrete counterexample satisfies"):
        check.validate({"unit_reviews": [{**objection, "premise_checks": [original, conditional]}]})
    conditional["application"] = "The scenario passes 5 as an integer to parse."
    wrong_location = {**conditional, "public_condition": {**condition, "unit_id": unit["unit_id"]}}
    with pytest.raises(ValueError, match="must quote exact wording"):
        check.validate({"unit_reviews": [{**objection, "premise_checks": [original, wrong_location]}]})
    check.validate({"unit_reviews": [{**objection, "premise_checks": [original, conditional]}]})

    mistaken_condition = {"unit_id": unit["unit_id"], "text": "parse raises ValueError"}
    disputed = {**mistaken_condition, "reason": "This is the consequence under test."}
    signed = [condition, mistaken_condition]
    task = {**check.task, "condition_bindings": [{"unit_id": unit["unit_id"], "conditions": signed}]}
    revised = {**objection, "premise_checks": [original, conditional], "condition_objections": [disputed]}
    with pytest.raises(ValueError, match="only accepted.*under this contract"):
        EditorialCheck(task).effective_result({"unit_reviews": [revised]})
    upgraded = EditorialCheck({**task, "allow_condition_objections": True})
    assert upgraded.effective_result({"unit_reviews": [revised]}) == {"unit_reviews": [revised]}
    legacy = {key: value for key, value in revised.items() if key != "premise_ids"}
    legacy["original_excerpts"] = [original["original_excerpt"]]
    with pytest.raises(ValueError, match="Missing fields premise_ids.*Unexpected fields original_excerpts") as receipt:
        upgraded.validate({"unit_reviews": [legacy]})
    assert "Keep premise_checks" in str(receipt.value)
    assert "Use condition_objections" in str(receipt.value)
    with pytest.raises(ValueError, match="omitted exact bound public conditions"):
        upgraded.validate({"unit_reviews": [{**revised, "premise_checks": [original]}]})
    with pytest.raises(ValueError, match="distinct signed condition"):
        upgraded.validate(
            {"unit_reviews": [{**revised, "condition_objections": [{**disputed, "unit_id": early["unit_id"]}]}]}
        )
    with pytest.raises(ValueError, match="reason for each disputed binding"):
        upgraded.validate({"unit_reviews": [{**revised, "condition_objections": [{**disputed, "reason": " "}]}]})
    with pytest.raises(ValueError, match="only accepted in a revise or needs_evidence"):
        upgraded.validate({"unit_reviews": [{**revised, "verdict": "supported"}]})
    assigned = {
        "premise": "False type of error",
        "public_condition": mistaken_condition,
        "application": "Claimed in the scenario.",
    }
    with pytest.raises(ValueError, match="cannot both apply and object"):
        upgraded.validate({"unit_reviews": [{**revised, "premise_checks": [*revised["premise_checks"], assigned]}]})
    missing_evidence = {
        **{
            key: revised[key]
            for key in ("unit_id", "reason", "affected_text", "source_ids", "premise_ids", "condition_objections")
        },
        "verdict": "needs_evidence",
        "missing_fact": "Which exception is raised by this deployment's adapter.",
        "recovery_condition": "Supply an original adapter trace for integer inputs.",
        "premise_checks": [original, {key: value for key, value in conditional.items() if key != "application"}],
    }
    assert upgraded.effective_result({"unit_reviews": [missing_evidence]}) == {"unit_reviews": [missing_evidence]}


def test_retaining_an_earlier_approval_requires_at_least_one_exact_assertion(tmp_path):
    binding = Binding(
        "run", "example/repo", 7, BASE, HEAD, {}, {"verdict_text_contract": DECISIVE_PREMISE_PUBLIC_TEXT_CONTRACT}
    )
    with closing(DeliveryStore(tmp_path / "retain.sqlite", binding)) as ledger:
        ledger.create_session("lead", "lead")
        sid = ledger.put_source("original", "head", CODE.encode(), {"path": "logic.py", "revision": HEAD})["id"]
        statement = "The parser calls strip on its argument."
        finding = ledger.create_finding({"body": statement}, [sid], "lead")
        task_id = verify(ledger, finding, sid)
        (unit,) = ledger.verification_amendment(task_id)["candidate_units"]
        proposal = {
            "source_ids": [sid],
            "reason": "strip",
            "approval_basis": {"reachable_trigger": "strip", "limiting_case": "strip", "compatibility": "strip"},
            "approved_text": ledger.verification_public_text(task_id),
            "inferences": [inference("strip", statement, sid)],
            "body_inferences": [{"unit_id": unit["unit_id"], "inference_ids": ["strip"]}],
        }
        with pytest.raises(EditorialCheckRequiredError) as graph:
            ledger.record_verdict(task_id, "accept", **proposal)
        record_check(
            ledger, graph.value.check, {**support_inferences(graph.value.check.task), "condition_bindings": []}
        )
        with pytest.raises(EditorialCheckRequiredError) as paragraph:
            ledger.record_verdict(task_id, "accept", **proposal)
        proof = support(unit["unit_id"], statement, [source_witness(statement, sid, "value.strip()")])
        legacy_fields = {"unit_reviews": [{**proof["unit_reviews"][0], "source_ids": [sid]}]}
        with pytest.raises(ValueError, match="submit only unit_id, verdict, reason and premise_checks"):
            paragraph.value.check.validate(legacy_fields)
        record_check(ledger, paragraph.value.check, proof)
        approved = ledger.record_verdict(task_id, "accept", **proposal)

        changed = ledger.update_finding(finding["id"], {"body": "Every parser input fails."}, [sid], "Proposed rewrite")
        retained_task = verify(ledger, changed, sid)
        (baseline,) = ledger.verification_amendment(retained_task)["baseline_units"]
        assert baseline["text"] == statement
        retention = {
            **{key: proposal[key] for key in ("source_ids", "reason", "inferences")},
            "prior_approval_review": {"verdict_id": approved["id"], "disposition": "retain", "reason": "strip"},
            "body_inferences": [{"unit_id": baseline["unit_id"], "inference_ids": []}],
        }
        previous_outbox = ledger.list_outbox()
        with pytest.raises(ValueError, match="at least one exact assertion"):
            ledger.record_verdict(retained_task, "reject", **retention)
        assert ledger.list_verdicts() == [approved]
        assert ledger.list_outbox() == previous_outbox
        retention["body_inferences"][0]["inference_ids"] = ["strip"]
        with pytest.raises(EditorialCheckRequiredError) as retained_graph:
            ledger.record_verdict(retained_task, "reject", **retention)
        assert retained_graph.value.check.task["units"] == [baseline]
        assert retained_graph.value.check.task["check_decisive_premises"]


@pytest.mark.parametrize("assertion_field", ["body", "title"])
async def test_first_draft_requires_an_original_for_a_direct_code_fact(tmp_path, monkeypatch, profile, assertion_field):
    assertion = "The head assigns zero to result."
    suggestion = "Check exported values"
    claim = (
        {"title": suggestion, "body": assertion}
        if assertion_field == "body"
        else {"title": assertion, "body": suggestion}
    )
    non_assertive = f"**{suggestion}**" if assertion_field == "body" else suggestion
    proofs = []

    def reviewer(messages, turn):
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": claim, "source_ids": [source_id(messages)]}, turn)
        return call("finish_review", {"summary": "Checked the exported value", "gaps": []}, turn)

    def verifier(messages, turn):
        task = json.loads(messages[1].content)
        if task.get("phase") == SHARED_INFERENCE_CHECK:
            assert not task["obligations"]["inherited_premises"]
            assert task["check_decisive_premises"]
            return call("submit_inference_check", {**support_inferences(task), "condition_bindings": []}, turn)
        if task.get("phase") == SHARED_INFERENCE_PARAGRAPH:
            assert remote["posts"] == 0
            with closing(DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))) as ledger:
                assert ledger.get_outbox(task["finding_id"]) is None
            (unit,) = task["units"]
            if unit["text"].strip() == non_assertive:
                return call(
                    "submit_inference_paragraph",
                    {"unit_reviews": [{"unit_id": unit["unit_id"], "verdict": "non_assertive"}]},
                    turn,
                )
            (head,) = task["originals"]
            proofs.append(task)
            if len(proofs) == 1:
                checks = []
            elif len(proofs) == 2:
                assert "premise_checks" in last_result(messages)["error"]
                checks = [source_witness("Result is zero", head["id"], assertion)]
            else:
                assert "independently supplied original" in last_result(messages)["error"]
                checks = [source_witness("The head assignment is zero", head["id"], "result = 0")]
            return call(
                "submit_inference_paragraph",
                support(unit["unit_id"], "The assignment sets result to zero.", checks),
                turn,
            )
        if turn == 1:
            return call("read_saved_source", {"source_id": task["lead_source_ids"][0]}, turn)
        if turn == 3:
            assert "at least one exact assertion" in last_result(messages)["error"]
        return approve(
            task,
            assertion,
            turn,
            non_assertive=non_assertive,
            limit="The separate assignment to other is outside this claim.",
            unbound=turn == 2,
        )

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        result = await entry.run(state())
        (verdict,) = result["verdicts"]
        assert verdict["approved_text"] == public_text(claim)
        assert len(proofs) == 3 and remote["posts"] == 1
        with closing(DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))) as ledger:
            check = EditorialCheck(proofs[-1])
            assert ledger.delivered_sources(check.session_id) == check.original_ids
            (signed,) = (
                event["payload"]["result"]
                for event in ledger.list_turns(check.session_id)
                if event["payload"]["type"] == "complete"
            )
            assert signed["unit_reviews"][0]["premise_checks"][0]["original_excerpt"]["text"] == "result = 0"
    finally:
        await github.close()


@pytest.mark.parametrize("object_false_condition", [False, True], ids=["v13", "v14"])
async def test_undeclared_runtime_assumption_returns_to_same_finding_and_narrows(
    tmp_path, monkeypatch, profile, object_false_condition
):
    monkeypatch.setattr(Workspace, "read_bytes", lambda *_: CODE.encode())
    broad = BROAD
    if object_false_condition:
        monkeypatch.setenv(PUBLIC_TEXT_ENV, CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT)
        broad = {**BROAD, "body": f"{FEATURE_CONDITION}, {DEPLOYED_ASSERTION}, so it raises AttributeError."}
    primary_steps = {}
    paragraph_packets = []

    def reviewer(messages, turn):
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": broad, "source_ids": [source_id(messages)]}, turn)
        if turn == 3:
            assert remote["posts"] == 0
            previous = last_result(messages)
            assert previous["verification"]["verdict"] == "revise"
            assert "deployed web adapter" in previous["verification"]["revision_request"]["affected_text"]
            return propose_update(
                previous,
                NARROW,
                previous["verification"]["source_ids"][0],
                "Limit the claim to callers passing an integer.",
                turn,
            )
        return call("finish_review", {"summary": "Checked the parser", "gaps": []}, turn)

    def verifier(messages, turn):
        task = json.loads(messages[1].content)
        phase = task.get("phase")
        if phase == SHARED_INFERENCE_CHECK:
            assert not task["obligations"]["inherited_premises"]
            assert task.get("allow_condition_objections", False) == object_false_condition
            conditions = []
            if task["finding_revision"] == 2:
                _, early, consequence = task["units"]
                conditions = [
                    {"unit_id": unit["unit_id"], "conditions": [{"unit_id": early["unit_id"], "text": CONDITION}]}
                    for unit in (early, consequence)
                ]
            elif object_false_condition:
                _, affected = task["units"]
                identity = affected["unit_id"]
                conditions = [
                    {
                        "unit_id": identity,
                        "conditions": [
                            {"unit_id": identity, "text": phrase} for phrase in (FEATURE_CONDITION, DEPLOYED_ASSERTION)
                        ],
                    }
                ]
            return call("submit_inference_check", {**support_inferences(task), "condition_bindings": conditions}, turn)
        if phase == SHARED_INFERENCE_PARAGRAPH:
            assert remote["posts"] == 0
            assert task.get("allow_condition_objections", False) == object_false_condition
            with closing(DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))) as ledger:
                assert ledger.get_outbox(task["finding_id"]) is None
            paragraph_packets.append(task)
            (unit,) = task["units"]
            if task["paragraph_id"] == "title":
                return call(
                    "submit_inference_paragraph",
                    {"unit_reviews": [{"unit_id": unit["unit_id"], "verdict": "non_assertive"}]},
                    turn,
                )
            sid = task["originals"][0]["id"]
            if task["finding_revision"] == 1:
                row = {
                    "unit_id": unit["unit_id"],
                    "verdict": "revise",
                    "reason": "The parser implementation cannot establish the web adapter's inputs.",
                    "premise_ids": [],
                    "affected_text": "deployed web adapter passes integer 5 to parse",
                    "source_ids": [sid],
                    "counterexample": "The deployed adapter could pass a string.",
                    "revision_direction": "Describe the failure only for an explicitly conditional integer input.",
                    "narrower_defect": "An integer argument raises AttributeError when parse calls strip.",
                    "narrower_source_ids": [sid],
                    "premise_checks": [{"premise": "The deployed adapter supplies integer 5", "missing": True}],
                }
                if object_false_condition:
                    (binding,) = task["condition_bindings"]
                    true_condition, false_condition = binding["conditions"]
                    row["condition_objections"] = [
                        {
                            **false_condition,
                            "reason": "The adapter's behavior is asserted while the feature is enabled.",
                        }
                    ]
                    row["counterexample"] = "With the parser feature enabled, the deployed adapter could pass a string."
                    row["premise_checks"].append(
                        {
                            "premise": "The parser feature is enabled.",
                            "public_condition": true_condition,
                            "application": "The feature stays enabled in the proposed counterexample.",
                        }
                    )
                return call("submit_inference_paragraph", {"unit_reviews": [row]}, turn)
            (binding,) = task["condition_bindings"]
            (condition,) = binding["conditions"]
            checks = [{"premise": "The supplied value is the integer 5", "public_condition": condition}]
            if task["paragraph_id"] == "body:2":
                assert condition["unit_id"] != unit["unit_id"]
                later_passes = sum(packet["paragraph_id"] == "body:2" for packet in paragraph_packets)
                if later_passes > 1:
                    assert "linked original_excerpt" in last_result(messages)["error"]
                    checks.append(
                        source_witness("The function calls the argument's strip method", sid, "value.strip()")
                    )
                reason = "Under the stated input, the return expression calls strip on an integer."
            else:
                checks.append(source_witness("The function binds the argument to value", sid, "def parse(value):"))
                reason = "The function's value parameter receives the supplied integer."
            return call(
                "submit_inference_paragraph",
                support(unit["unit_id"], reason, checks),
                turn,
            )
        revision = task["revision"]
        primary_steps[revision] = primary_steps.get(revision, 0) + 1
        if primary_steps[revision] == 1:
            return call("read_saved_source", {"source_id": task["lead_source_ids"][0]}, turn)
        return approve(
            task,
            "An integer input raises AttributeError at the strip call.",
            turn,
            non_assertive="**Check parser inputs**",
        )

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        result = await entry.run(state())
        first, final = result["verdicts"]
        assert (first["verdict"], final["verdict"]) == ("revise", "accept")
        assert first["finding_id"] == final["finding_id"]
        assert (first["finding_revision"], final["finding_revision"]) == (1, 2)
        assert final["approved_text"] == public_text(NARROW)
        assert [task["paragraph_id"] for task in paragraph_packets] == ["body:1", "body:1", "body:2", "body:2", "title"]
        assert remote["posts"] == 1 and remote["patches"] == 0
        assert remote["comments"][0]["body"].startswith(public_text(NARROW))
        if object_false_condition:
            check = EditorialCheck(paragraph_packets[0])
            with closing(DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))) as ledger:
                (decision,) = (
                    event["payload"]["result"]
                    for event in ledger.list_turns(check.session_id)
                    if event["payload"]["type"] == "complete"
                )
                assert decision["unit_reviews"][0]["condition_objections"][0]["text"] == DEPLOYED_ASSERTION
        lead._forbidden = independent._forbidden = True
        assert (await entry.run(state()))["verdicts"] == result["verdicts"]
        assert remote["posts"] == 1
    finally:
        await github.close()
