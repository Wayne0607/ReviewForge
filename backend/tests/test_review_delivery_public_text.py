import json

import pytest
from langchain_core.messages import ToolMessage

from reviewforge.review_delivery.contracts import (
    GROUNDED_PUBLIC_TEXT_CONTRACT,
    PUBLIC_TEXT_CONTRACT,
    PUBLIC_TEXT_ENV,
    Binding,
)
from reviewforge.review_delivery.publication import FindingPublisher
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_entry import NativeModel, call, product, source_id, state
from tests.test_review_delivery_publication import BASE, HEAD, Github

BROAD = {"title": "Existing providers crash", "body": "Upgrading any existing provider causes a comparison error."}
NARROW = {
    "title": "An older provider can fail in mixed discovery",
    "body": "When discovery compares an older provider with a second provider, it can call the missing method. "
    "A sole provider does not exercise the comparator.",
}
FIPS_BROAD = {"title": "Shipping both providers bypasses FIPS", "body": "Bundling both jars causes a FIPS bypass."}
FIPS_NARROW = {
    "title": "Mixed externally loaded providers can change selection",
    "body": "When external discovery loads both providers, equal priority preserves discovery order. "
    "The built-in selection filters to one provider and is outside this claim.",
}


def public_text(claim):
    return f"**{claim['title']}**\n\n{claim['body']}"


def revision_fields(claim):
    return {
        "affected_text": claim["body"],
        "counterexample": "The built-in selection does not compare an alternative provider.",
        "revision_direction": "Identify the supported discovery path that compares multiple providers.",
    }


def last_result(messages):
    return json.loads(next(message.content for message in reversed(messages) if isinstance(message, ToolMessage)))


def approval_basis(sid):
    return {
        "reachable_trigger": "Reading the exported result uses the pinned assignment directly.",
        "trigger_source_ids": [sid],
        "limiting_case": "The separate value declared alongside result has no effect on this assignment.",
        "limiting_source_ids": [sid],
        "compatibility": "The proposed wording specifies the single affected value and outcome.",
    }


@pytest.mark.parametrize("profile", [None, PUBLIC_TEXT_CONTRACT, GROUNDED_PUBLIC_TEXT_CONTRACT])
@pytest.mark.parametrize(
    ("broad", "narrow", "disposition"),
    [(BROAD, NARROW, "accept"), (FIPS_BROAD, FIPS_NARROW, "needs_evidence")],
)
async def test_public_text_contract_at_product_entry(tmp_path, monkeypatch, profile, broad, narrow, disposition):
    exact = profile is not None
    if profile:
        monkeypatch.setenv(PUBLIC_TEXT_ENV, profile)
    else:
        monkeypatch.delenv(PUBLIC_TEXT_ENV, raising=False)

    def reviewer(messages, turn):
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": broad, "source_ids": [source_id(messages)]}, turn)
        if exact and turn in {3, 4}:
            result = last_result(messages)
            assert result["revision"] == 1
            assert result["verification"]["verdict"] == "revise"
            assert result["verification"]["revision_request"] == revision_fields(broad)
            return call(
                "update_finding",
                {
                    "finding_id": result["finding_id"],
                    "claim": broad if turn == 3 else narrow,
                    "source_ids": result["verification"]["source_ids"],
                    "same_defect_reason": "Resolve the applicability of the same discovery behavior.",
                },
                turn,
            )
        if exact:
            assert turn == 5
            assert last_result(messages)["verification"]["verdict"] == disposition
        return call("finish_review", {"summary": "Reviewed discovery", "gaps": []}, turn)

    def verifier(messages, turn):
        task = json.loads(messages[1].content)
        if exact:
            assert task["public_text"] == public_text(task["claim"])
            assert "Try to find a supported execution" in messages[0].content
        else:
            assert "public_text" not in task
        if turn % 2:
            return call("read_saved_source", {"source_id": task["lead_source_ids"][0]}, turn)
        evidence = {"source_ids": [source_id(messages)], "absence_claims": []}
        if not exact:
            return call(
                "submit_verdict",
                {**evidence, "verdict": "accept", "reason": "The comparator is reached only in mixed discovery."},
                turn,
            )
        if task["revision"] == 1:
            return call("request_finding_revision", {**evidence, **revision_fields(broad)}, turn)
        if disposition == "accept":
            if profile == GROUNDED_PUBLIC_TEXT_CONTRACT:
                sid = evidence["source_ids"][0]
                evidence["approval_basis"] = {
                    "reachable_trigger": "Supported mixed discovery compares an older provider with another provider.",
                    "trigger_source_ids": [sid],
                    "limiting_case": "A sole provider avoids the comparator.",
                    "limiting_source_ids": [sid],
                    "compatibility": "The public text explicitly excludes the sole-provider case.",
                }
            return call(
                "approve_public_text",
                {**evidence, "reason": "The public text already excludes the sole-provider case."},
                turn,
            )
        return call(
            "submit_verdict",
            {
                **evidence,
                "verdict": "needs_evidence",
                "reason": "Mixed classpaths have an unresolved applicability condition.",
                "missing_fact": "Whether mixed external classpaths are supported.",
                "attempted": ["Pinned implementation and bundled runtime selection."],
                "recovery_condition": "Provide the supported external provider classpath policy for this release.",
            },
            turn,
        )

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        report = await entry.run(state())
        assert len(report["findings"]) == 1, report["runtime"]
        finding = report["findings"][0]
        assert finding["revision"] == (2 if exact else 1)
        assert [v["verdict"] for v in report["verdicts"]] == (["revise", disposition] if exact else ["accept"])
        if exact and disposition == "needs_evidence":
            assert report["status"] == "partial", report
            assert remote["posts"] == 0 and not report["deliveries"]
            assert report["verdicts"][-1]["recovery_condition"].startswith("Provide the supported")
        else:
            assert report["status"] == "completed", report
            assert remote["posts"] == 1 and remote["patches"] == 0
            text = public_text(narrow if exact else broad)
            assert remote["comments"][0]["body"].partition("\n\n[logic.py (head)]")[0] == text
            if exact:
                assert report["verdicts"][-1]["approved_text"] == text
                assert broad["body"] not in remote["comments"][0]["body"]
                assert ("approval_basis" in report["verdicts"][-1]) == (profile == GROUNDED_PUBLIC_TEXT_CONTRACT)
        lead._forbidden = independent._forbidden = True
        again = await entry.run(state())
        assert again["status"] == report["status"], again
        assert again["verdicts"] == report["verdicts"]
        assert len(remote["comments"]) == remote["posts"] and remote["patches"] == 0
    finally:
        await github.close()


def exact_store(tmp_path, profile=PUBLIC_TEXT_CONTRACT):
    binding = Binding("run", "owner/repo", 3, BASE, HEAD, {}, {"verdict_text_contract": profile})
    store = DeliveryStore(tmp_path / "store.sqlite", binding)
    store.create_session("lead", "lead")
    source = store.put_source("original", "head", b"code", {"path": "src/a.py", "revision": HEAD, "start_line": 4})
    finding = store.create_finding(BROAD, [source["id"]], "lead")
    return store, finding["id"], source["id"]


def start_verification(store, finding_id, source_id, *, deliver=True):
    verifier = store.create_session("verifier")
    task = store.create_verification(finding_id, verifier["id"])
    if deliver:
        store.record_delivery(task["session_id"], [source_id])
    return task["id"]


def approve(store, task_id, source_id, **kwargs):
    return store.record_verdict(
        task_id,
        "accept",
        [source_id],
        reason="Independently considered excluded paths.",
        **{"approved_text": store.verification_public_text(task_id), **kwargs},
    )


def test_exact_approval_excludes_replacements_and_fences_old_revision(tmp_path):
    store, finding_id, sid = exact_store(tmp_path)
    task = start_verification(store, finding_id, sid, deliver=False)
    with pytest.raises(ValueError, match="not delivered"):
        approve(store, task, sid)
    assert start_verification(store, finding_id, sid) == task
    with pytest.raises(ValueError, match="exact frozen"):
        approve(store, task, sid, approved_text=public_text(NARROW))
    with pytest.raises(ValueError, match="replacement payload"):
        approve(store, task, sid, approved_payload=BROAD)
    with pytest.raises(ValueError, match="distinct dispositions"):
        approve(store, task, sid, revision_request=revision_fields(BROAD))
    with pytest.raises(ValueError, match="exact excerpt"):
        store.record_verdict(
            task, "revise", [sid], revision_request={**revision_fields(BROAD), "affected_text": "missing excerpt"}
        )
    assert not store.list_verdicts() and not store.list_outbox()
    revised = store.record_verdict(task, "revise", [sid], revision_request=revision_fields(BROAD))
    assert store.record_verdict(task, "revise", [sid], revision_request=revision_fields(BROAD)) == revised
    assert not store.list_outbox()
    unchanged = store.update_finding(finding_id, BROAD, [sid], "no actual change")
    assert unchanged["revision"] == 1 and unchanged["state"] == "revise"
    assert start_verification(store, finding_id, sid) == task
    store.update_finding(finding_id, NARROW, [sid], "supported comparison scope")
    with pytest.raises(ValueError, match="stale verification"):
        approve(store, task, sid)
    assert not store.list_outbox()
    store.close()


async def test_published_revision_notice_recovers_lost_edit_and_narrow_text_reuses_comment(tmp_path):
    store, finding_id, sid = exact_store(tmp_path)
    accepted = start_verification(store, finding_id, sid)
    github = Github()
    publisher = FindingPublisher(store, github, 123)
    approve(store, accepted, sid)
    original = await publisher.publish(finding_id)
    store.challenge_finding(finding_id, "One provider skips the comparator.")
    review = start_verification(store, finding_id, sid)
    store.record_verdict(review, "revise", [sid], revision_request=revision_fields(BROAD))
    # A pending notice about the published revision should survive a subsequent edit.
    store.update_finding(finding_id, NARROW, [sid], "supported comparison scope")
    github.fail = "lost"
    with pytest.raises(ConnectionError, match="response lost"):
        await publisher.publish(finding_id)
    assert store.get_outbox(finding_id)["status"] == "uncertain"
    with pytest.raises(ValueError, match="reconcile uncertain"):
        approve(store, start_verification(store, finding_id, sid), sid)
    store.close()

    github.fail = None
    with_notice = len(github.calls)
    resumed = DeliveryStore.reopen(tmp_path / "store.sqlite")
    publisher = FindingPublisher(resumed, github, 123)
    correction = await publisher.publish(finding_id)
    assert correction["status"] == "delivered" and len(github.calls) == with_notice
    assert correction["remote_id"] == original["remote_id"]
    assert github.comments[0]["body"].startswith("**Revision pending")
    narrowed = approve(resumed, start_verification(resumed, finding_id, sid), sid)
    assert narrowed["approved_text"] == public_text(NARROW)
    await publisher.publish(finding_id)
    assert len(github.comments) == 1
    assert [remote_id for remote_id, _body in github.calls] == [None, original["remote_id"], original["remote_id"]]
    assert github.comments[0]["body"].partition("\n\n[src/a.py (head)]")[0] == public_text(NARROW)
    resumed.close()


async def test_earlier_notice_cannot_win_delivery_after_same_revision_approval(tmp_path, monkeypatch):
    store, finding_id, sid = exact_store(tmp_path)
    approve(store, start_verification(store, finding_id, sid), sid)
    github = Github()
    publisher = FindingPublisher(store, github, 123)
    original = await publisher.publish(finding_id)
    challenged = store.challenge_finding(finding_id, "Check the mixed classpath policy.")
    incomplete = start_verification(store, finding_id, sid)
    store.record_verdict(
        incomplete,
        "needs_evidence",
        [sid],
        missing_fact="classpath policy",
        attempted=["pinned discovery"],
        recovery_condition="confirm the supported external classpath",
    )
    inquiry = start_verification(store, finding_id, sid)
    assert inquiry != incomplete
    lookup = publisher._lookup

    async def replace_notice(item):
        assert item["finding_revision"] == challenged["revision"]
        approve(store, inquiry, sid)
        return await lookup(item)

    with monkeypatch.context() as patch:
        patch.setattr(publisher, "_lookup", replace_notice)
        with pytest.raises(ValueError, match="outbox verdict changed"):
            await publisher.publish(finding_id)
    assert store.get_finding(finding_id)["revision"] == challenged["revision"]
    assert (await publisher.publish(finding_id))["remote_id"] == original["remote_id"]
    assert len(github.calls) == len(github.comments) == 1
    store.close()


async def test_conflicting_verdict_actions_cannot_publish_first_action(tmp_path, monkeypatch):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, PUBLIC_TEXT_CONTRACT)

    def reviewer(messages, turn):
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": BROAD, "source_ids": [source_id(messages)]}, turn)
        assert last_result(messages)["verification"]["verdict"] == "revise"
        return call("finish_review", {"summary": "Revision pending", "gaps": []}, turn)

    def verifier(messages, turn):
        task = json.loads(messages[1].content)
        if turn == 1:
            return call("read_saved_source", {"source_id": task["lead_source_ids"][0]}, turn)
        action = call(
            "request_finding_revision",
            {"source_ids": task["lead_source_ids"], "absence_claims": [], **revision_fields(BROAD)},
            turn,
        )
        if turn == 2:
            conflicting = call(
                "approve_public_text",
                {"source_ids": task["lead_source_ids"], "absence_claims": [], "reason": "approved"},
                "conflict",
            )
            action.tool_calls.insert(0, conflicting.tool_calls[0])
        else:
            assert last_result(messages)["error"] == "choose one public-text disposition for this finding"
        return action

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        report = await entry.run(state())
        assert report["status"] == "partial"
        assert [v["verdict"] for v in report["verdicts"]] == ["revise"]
        assert report["runtime"]["unresolved_findings"][0]["revision_request"]["affected_text"] == BROAD["body"]
        assert remote["posts"] == 0 and not report["deliveries"]
    finally:
        await github.close()


async def test_crash_after_revision_verdict_preserves_lead_feedback_without_resampling(tmp_path, monkeypatch):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, PUBLIC_TEXT_CONTRACT)

    def reviewer(messages, turn):
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": BROAD, "source_ids": [source_id(messages)]}, turn)
        feedback = last_result(messages)["verification"]
        assert feedback["verdict"] == "revise" and feedback["revision_request"] == revision_fields(BROAD)
        return call("finish_review", {"summary": "Revision pending", "gaps": []}, turn)

    def verifier(messages, turn):
        task = json.loads(messages[1].content)
        if turn == 1:
            return call("read_saved_source", {"source_id": task["lead_source_ids"][0]}, turn)
        return call(
            "request_finding_revision",
            {"source_ids": task["lead_source_ids"], "absence_claims": [], **revision_fields(BROAD)},
            turn,
        )

    append = DeliveryStore.append_turn

    def fail_after_verdict(store, session, payload, turn_id=None):
        if (
            payload.get("type") == "receipt"
            and payload.get("finished")
            and payload.get("result", {}).get("verdict") == "revise"
        ):
            raise RuntimeError("interrupted after verdict transaction")
        return append(store, session, payload, turn_id)

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(DeliveryStore, "append_turn", fail_after_verdict)
            interrupted = await entry.run(state())
        assert interrupted["runtime"]["error"]["message"] == "interrupted after verdict transaction"
        assert len(interrupted["verdicts"]) == 1 and interrupted["verdicts"][0]["verdict"] == "revise"
        independent._forbidden = True
        resumed = await entry.run(state())
        assert resumed["status"] == "partial" and "error" not in resumed["runtime"]
        assert resumed["verdicts"] == interrupted["verdicts"]
        assert len(lead._inputs) == 3 and len(independent._inputs) == 2
        assert not resumed["deliveries"] and remote["posts"] == 0
    finally:
        await github.close()


async def test_publisher_blocks_text_that_does_not_match_the_frozen_approval(tmp_path):
    store, finding_id, sid = exact_store(tmp_path)
    verdict = approve(store, start_verification(store, finding_id, sid), sid)
    store.db.execute(
        "UPDATE verdict_public_text SET approved_text=? WHERE verdict_id=?", (public_text(NARROW), verdict["id"])
    )
    github = Github()
    with pytest.raises(ValueError, match="outbox public text differs"):
        await FindingPublisher(store, github, 123).publish(finding_id)
    assert not github.calls and not github.comments
    store.close()


async def test_grounded_public_text_requires_basis_and_accepts_a_pure_local_regression(tmp_path, monkeypatch):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, GROUNDED_PUBLIC_TEXT_CONTRACT)
    claim = {
        "title": "The default result changed to zero",
        "body": "Reading the default result now gives 0 instead of 1. The independent `other` value is outside scope.",
    }
    base_sid = None

    def reviewer(messages, turn):
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": claim, "source_ids": [source_id(messages)]}, turn)
        receipt = last_result(messages)
        assert "verification" in receipt, receipt
        verified = receipt["verification"]
        assert verified["approved_text"] == public_text(claim)
        assert verified["approval_basis"] == {
            **approval_basis(verified["source_ids"][0]),
            "trigger_source_ids": verified["source_ids"],
        }
        return call("finish_review", {"summary": "Reviewed the local assignment", "gaps": []}, turn)

    def verifier(messages, turn):
        nonlocal base_sid
        task = json.loads(messages[1].content)
        assert task["public_text"] == public_text(claim)
        assert "an allowed input and the original code" in messages[0].content
        sid = task["lead_source_ids"][0]
        if turn == 1:
            return call("read_saved_source", {"source_id": sid}, turn)
        if turn == 2:
            assert any("result = 0" in str(message.content) for message in messages)
            return call("read_source", {"path": "logic.py", "side": "base"}, turn)
        if turn == 3:
            assert any("result = 1" in str(message.content) for message in messages)
            base_sid = source_id(messages)
        args = {"source_ids": [sid, base_sid], "reason": "Checked the separate assignments.", "absence_claims": []}
        if turn == 4:
            assert "approval_basis" in last_result(messages)["error"]
            args["approval_basis"] = {**approval_basis(sid), "trigger_source_ids": [sid, base_sid]}
        return call("approve_public_text", args, turn)

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        report = await entry.run(state())
        assert report["status"] == "completed", report["runtime"]
        assert len(report["verdicts"]) == len(remote["comments"]) == remote["posts"] == 1
        assert remote["comments"][0]["body"].startswith(public_text(claim) + "\n\n")
        lead._forbidden = independent._forbidden = True
        again = await entry.run(state())
        assert again["verdicts"] == report["verdicts"] and remote["posts"] == 1
    finally:
        await github.close()


async def test_grounded_basis_is_cited_delivered_immutable_and_required_at_publication(tmp_path):
    store, finding_id, sid = exact_store(tmp_path, GROUNDED_PUBLIC_TEXT_CONTRACT)
    task_id = start_verification(store, finding_id, sid)
    other = store.put_source(
        "original", "head", b"contract", {"path": "docs/contract.md", "revision": HEAD, "kind": "documentation"}
    )["id"]
    basis = approval_basis(sid)
    with pytest.raises(ValueError, match="requires the reachable trigger"):
        approve(store, task_id, sid)
    with pytest.raises(ValueError, match="must cite evidence in this verdict"):
        approve(store, task_id, sid, approval_basis={**basis, "limiting_source_ids": [other]})
    with pytest.raises(ValueError, match="requires a concrete explanation"):
        approve(store, task_id, sid, approval_basis={**basis, "compatibility": " "})
    fields = {
        "approved_text": public_text(BROAD),
        "reason": "Original code and contract reviewed independently.",
        "approval_basis": {**basis, "limiting_source_ids": [other]},
    }
    with pytest.raises(ValueError, match="not delivered to verifier"):
        store.record_verdict(task_id, "accept", [sid, other], **fields)
    store.record_delivery(store.get_verification(task_id)["session_id"], [other])
    with pytest.raises(ValueError, match="must include pinned original triggering code"):
        store.record_verdict(task_id, "accept", [sid, other], **{**fields, "approval_basis": approval_basis(other)})
    assert not store.list_verdicts() and not store.list_outbox()
    approved = store.record_verdict(task_id, "accept", [sid, other], **fields)
    assert store.get_outbox(finding_id)["verdict_id"] == approved["id"]
    store.close()
    reopened = DeliveryStore.reopen(tmp_path / "store.sqlite")
    assert reopened.get_verdict(approved["id"])["approval_basis"] == fields["approval_basis"]
    assert reopened.record_verdict(task_id, "accept", [sid, other], **fields) == approved
    with pytest.raises(ValueError, match="different approval basis"):
        reopened.record_verdict(task_id, "accept", [sid, other], **{**fields, "approval_basis": basis})
    reopened.db.execute("DELETE FROM verdict_approval_basis WHERE verdict_id=?", (approved["id"],))
    github = Github()
    with pytest.raises(ValueError, match="no persisted approval basis"):
        await FindingPublisher(reopened, github, 123).publish(finding_id)
    assert not github.calls and not github.comments
    reopened.close()


def test_v1_approval_does_not_require_the_v2_ledger_table(tmp_path):
    store, finding_id, sid = exact_store(tmp_path)
    approved = approve(store, start_verification(store, finding_id, sid), sid)
    store.db.execute("DROP TABLE verdict_approval_basis")
    store.close()
    reopened = DeliveryStore.reopen(tmp_path / "store.sqlite")
    assert reopened.binding.verdict_text_contract == PUBLIC_TEXT_CONTRACT
    assert reopened.get_verdict(approved["id"]) == approved
    reopened.close()
