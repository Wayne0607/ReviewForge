import asyncio
import hashlib
import json
from contextlib import closing
from pathlib import Path

import pytest
from langchain_core.messages import ToolMessage

from reviewforge.review_delivery.contracts import (
    CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT,
    INDEPENDENT_WORKFLOW,
    PUBLIC_TEXT_CONTRACT,
    PUBLIC_TEXT_ENV,
    WORKFLOW_ENV,
    Binding,
)
from reviewforge.review_delivery.recovery import supply_recovery_evidence
from reviewforge.review_delivery.runtime import DeliveryRuntime
from reviewforge.review_delivery.shared_inferences import SHARED_INFERENCE_CHECK, SHARED_INFERENCE_PARAGRAPH
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_decisive_premises import approve, source_witness
from tests.test_review_delivery_editorial import CODE, OVERSTATEMENT, TRIGGER
from tests.test_review_delivery_entry import NativeModel, Workspace, call, product, source_id, state
from tests.test_review_delivery_inference_withdrawal import gap, revision
from tests.test_review_delivery_proof_references import support_inferences
from tests.test_review_delivery_public_text import BROAD, NARROW, revision_fields
from tests.test_review_delivery_runtime import Gateway, Script


def workflow_store(path):
    return DeliveryStore(
        path,
        Binding(
            "run",
            "org/repo",
            1,
            "base",
            "head",
            {},
            {"workflow_contract": INDEPENDENT_WORKFLOW, "verdict_text_contract": PUBLIC_TEXT_CONTRACT},
        ),
    )


def finish(turn):
    return call("finish_review", {"summary": "Reviewed changed behavior.", "gaps": []}, turn)


async def test_workflow_switch_binds_exact_text_and_rejects_incompatible_override(tmp_path, monkeypatch):
    monkeypatch.setenv(WORKFLOW_ENV, INDEPENDENT_WORKFLOW)
    monkeypatch.setenv(PUBLIC_TEXT_ENV, PUBLIC_TEXT_CONTRACT)
    lead, verifier = NativeModel(lambda _, turn: finish(turn)), NativeModel(lambda _, turn: finish(turn))
    entry, remote, github = product(tmp_path, monkeypatch, lead, verifier)
    try:
        rejected = await entry.run(state())
        assert rejected["status"] == "partial"
        assert "requires public-text-14" in rejected["runtime"]["error"]["message"]
        assert not lead._inputs and not verifier._inputs and remote["posts"] == 0
        monkeypatch.delenv(PUBLIC_TEXT_ENV)
        report = await entry.run(state())
        assert report["status"] == "completed", report["runtime"]
        with closing(DeliveryStore.reopen(Path(report["report_path"]).with_name("review.sqlite"))) as store:
            assert store.binding.independent_work
            assert store.binding.verdict_text_contract == CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT
        monkeypatch.delenv(WORKFLOW_ENV)
        lead._forbidden = verifier._forbidden = True
        mismatched = await entry.run(state())
        assert mismatched["status"] == "partial"
        assert mismatched["runtime"]["error"]["message"] == "run binding mismatch"
        assert len(lead._inputs) == 1 and not verifier._inputs and remote["posts"] == 0
    finally:
        await github.close()


async def test_discovery_interruption_preserves_approval_and_durable_queue(tmp_path, monkeypatch):
    monkeypatch.setenv(WORKFLOW_ENV, INDEPENDENT_WORKFLOW)
    monkeypatch.delenv(PUBLIC_TEXT_ENV, raising=False)
    result = {"title": "Preserve result", "body": "The result assignment now stores zero."}
    other = {"title": "Preserve other", "body": "The other assignment now stores None."}
    proofs = {result["title"]: "result = 0", other["title"]: "other = None"}
    queue = []
    discovery_during_verification = []
    interrupted = False
    sid = None
    running = None

    def discover(messages, turn):
        nonlocal sid, interrupted
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if not queue:
            sid = source_id(messages)
            queue.append(result)
            return call("submit_finding", {"claim": result, "source_ids": [sid]}, turn)
        if not remote["posts"]:
            discovery_during_verification.append(len(verifier._inputs))
            return call("set_progress", {"focus": f"Read change {turn}", "next_steps": "Check other callers."}, turn)
        if len(queue) == 1:
            queue.append(other)
            return call("submit_finding", {"claim": other, "source_ids": [sid]}, turn)
        if not interrupted:
            interrupted = True
            running.cancel("controlled discovery stop")
        return finish(turn)

    def verify(messages, turn):
        task = json.loads(messages[1].content)
        if task.get("phase") == SHARED_INFERENCE_CHECK:
            result = support_inferences(task)
            if task.get("allow_condition_objections"):
                result["condition_bindings"] = []
            return call("submit_inference_check", result, turn)
        if task.get("phase") == SHARED_INFERENCE_PARAGRAPH:
            title = task["public_units"][0]["text"].strip().strip("*")
            rows = []
            for unit in task["units"]:
                row = {"unit_id": unit["unit_id"], "verdict": "non_assertive"}
                if unit["text"].strip() != f"**{title}**":
                    row = {
                        "unit_id": unit["unit_id"],
                        "verdict": "supported",
                        "reason": "The assignment is exact.",
                        "premise_checks": [source_witness("The new assignment", sid, proofs[title])],
                    }
                rows.append(row)
            return call("submit_inference_paragraph", {"unit_reviews": rows}, turn)
        if not any(isinstance(message, ToolMessage) for message in messages):
            return call("read_saved_source", {"source_id": task["lead_source_ids"][0]}, turn)
        claim = task["claim"]
        return approve(
            task, claim["body"], turn, non_assertive=f"**{claim['title']}**", limit="The adjacent value differs."
        )

    lead, verifier = NativeModel(discover), NativeModel(verify)
    entry, remote, github = product(tmp_path, monkeypatch, lead, verifier)
    try:
        running = asyncio.create_task(entry.run(state()))
        with pytest.raises(asyncio.CancelledError):
            await running
        report = json.loads(next(tmp_path.glob("fd_*/report.json")).read_text(encoding="utf-8"))
        assert report["status"] == "partial", report["runtime"]
        assert report["comments_sent"] == remote["posts"] == 1
        assert [finding["claim"] for finding in report["findings"]] == queue
        assert [finding["state"] for finding in report["findings"]] == ["accept", "open"]
        (queued,) = report["runtime"]["unresolved_verifications"]
        assert queued["finding_id"] == report["findings"][1]["id"]
        assert discovery_during_verification == sorted(set(discovery_during_verification))
        assert len(discovery_during_verification) > 1
        interrupted_lead = lead._inputs[-1][0]
        resumed = await entry.run(state())
        assert lead._inputs[-1][0] == interrupted_lead
        assert resumed["status"] == "completed", resumed["runtime"]
        assert resumed["confirmed"] == remote["posts"] == 2 and remote["patches"] == 0
        assert resumed["verdicts"][0] == report["verdicts"][0]
        lead._forbidden = verifier._forbidden = True
        terminal = await entry.run(state())
        assert terminal["status"] == "completed" and terminal["verdicts"] == resumed["verdicts"]
        assert remote["posts"] == 2
    finally:
        await github.close()


@pytest.mark.parametrize("changed", [False, True])
async def test_supplement_backed_revision_handoff_uses_exact_scoped_originals(tmp_path, monkeypatch, changed):
    monkeypatch.setenv(WORKFLOW_ENV, INDEPENDENT_WORKFLOW)
    monkeypatch.delenv(PUBLIC_TEXT_ENV, raising=False)
    monkeypatch.setattr(Workspace, "read_bytes", lambda *_: CODE.encode())
    broad = {"title": "Review token inputs", "body": OVERSTATEMENT}
    policy = b"The released interface accepts either a string or an integer token.\n"
    captured = None

    def assert_received_policy(messages):
        working_set = json.loads(messages[2].content.split(": ", 1)[1])
        source = next(source for source in working_set["retained_sources"] if source["id"] == captured)
        assert source["content"] == policy.decode()

    def discover(messages, turn):
        task = json.loads(messages[1].content)
        if feedback := task.get("revision_feedback"):
            assert captured in feedback["revision_request"]["source_ids"]
            code = feedback["source_ids"][0]
            if not any(isinstance(message, ToolMessage) for message in messages):
                return call("read_saved_source", {"source_id": captured}, turn)
            if source_id(messages) == captured:
                assert_received_policy(messages)
                return call("read_saved_source", {"source_id": code}, turn)
            return call(
                "update_finding",
                {
                    "finding_id": feedback["finding_id"],
                    "claim": {**broad, "body": TRIGGER} if changed else broad,
                    "source_ids": [code, captured],
                    "same_defect_reason": "Use only the demonstrated integer-input behavior.",
                },
                turn,
            )
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": broad, "source_ids": [source_id(messages)]}, turn)
        return finish(turn)

    def verify(messages, turn):
        task = json.loads(messages[1].content)
        if task.get("phase") == SHARED_INFERENCE_CHECK:
            return call("submit_inference_check", support_inferences(task), turn)
        if task["revision"] == 2:
            assert changed and captured in task["lead_source_ids"] and "recovery" not in task
            if not any(isinstance(message, ToolMessage) for message in messages):
                return call("read_saved_source", {"source_id": captured}, turn)
            assert_received_policy(messages)
            return call("submit_verdict", gap(captured), turn)
        (code,) = task["lead_source_ids"]
        if not any(isinstance(message, ToolMessage) for message in messages):
            return call("read_saved_source", {"source_id": captured if "recovery" in task else code}, turn)
        if "recovery" not in task:
            return call("submit_verdict", gap(code), turn)
        if source_id(messages) == captured:
            return call("read_saved_source", {"source_id": code}, turn)
        proposal = revision(code)
        proposal["source_ids"].append(captured)
        proposal["inferences"][1]["source_ids"].append(captured)
        return call("request_finding_revision", proposal, turn)

    lead, verifier = NativeModel(discover), NativeModel(verify)
    entry, remote, github = product(tmp_path, monkeypatch, lead, verifier)
    try:
        initial = await entry.run(state())
        (finding,), (blocked,) = initial["findings"], initial["verdicts"]
        assert blocked["verdict"] == "needs_evidence"
        document = tmp_path / "contract.txt"
        document.write_bytes(policy)
        captured = supply_recovery_evidence(
            tmp_path,
            initial["run_id"],
            finding["id"],
            finding_revision=1,
            gap_verdict_id=blocked["id"],
            document_path=document,
            source_url="https://example.test/tokens",
            source_revision="2",
            sha256=hashlib.sha256(policy).hexdigest(),
        )["source_id"]
        report = await entry.run(state())
        (current,) = report["findings"]
        assert current["id"] == finding["id"] and current["revision"] == (2 if changed else 1)
        assert report["status"] == "partial", report["runtime"]
        assert [verdict["verdict"] for verdict in report["verdicts"]] == (
            ["needs_evidence", "revise", "needs_evidence"] if changed else ["needs_evidence", "revise"]
        )
        assert remote["posts"] == 0
        lead._forbidden = verifier._forbidden = True
        restarted = await entry.run(state())
        assert restarted["verdicts"] == report["verdicts"] and restarted["runtime"] == report["runtime"]
        with closing(DeliveryStore.reopen(Path(report["report_path"]).with_name("review.sqlite"))) as store:
            focused = next(session for session in store.list_sessions() if session["role"] == "revision")
            assert captured in store.delivered_sources(focused["id"])
            discovery = next(session for session in store.list_sessions() if session["role"] == "lead")
            with pytest.raises(ValueError, match="unknown source for this session"):
                store.require_source_access(discovery["id"], captured)
            if changed:
                latest = store.list_verifications()[-1]
                assert latest["finding_id"] == finding["id"] and latest["finding_revision"] == 2
                assert captured in store.delivered_sources(latest["session_id"])
                with pytest.raises(ValueError, match="unknown source for this session"):
                    store.require_source_access(focused["id"], captured)
            else:
                (handoff,) = report["runtime"]["revision_work"]
                assert handoff["outcome"]["status"] == "partial"
            unrelated_claim = {"title": "Other defect", "body": "Its trigger is separate."}
            unrelated = store.create_finding(unrelated_claim, [captured], discovery["id"])
            unrelated_verifier = store.create_session("verifier")
            store.create_verification(unrelated["id"], unrelated_verifier["id"])
            with pytest.raises(ValueError, match="unknown source for this session"):
                store.require_source_access(unrelated_verifier["id"], captured)
    finally:
        await github.close()


@pytest.mark.parametrize("changed", [False, True])
async def test_formal_revision_stays_on_same_finding_and_unchanged_draft_is_not_requeued(tmp_path, changed):
    path = tmp_path / "review.sqlite"

    def update(messages):
        feedback = json.loads(messages[1].content)["revision_feedback"]
        assert feedback["finding_revision"] == 1
        assert feedback["revision_request"]["counterexample"] == revision_fields(BROAD)["counterexample"]
        return call(
            "update_finding",
            {
                "finding_id": feedback["finding_id"],
                "claim": NARROW if changed else BROAD,
                "source_ids": [source_id(messages)],
                "same_defect_reason": "Address the comparison trigger.",
            },
            6,
        )

    def read_candidate(messages):
        return call("read_saved_source", {"source_id": json.loads(messages[1].content)["lead_source_ids"][0]}, 1)

    def request_revision(messages):
        return call(
            "request_finding_revision",
            {**revision_fields(BROAD), "source_ids": [source_id(messages)], "absence_claims": []},
            2,
        )

    def read_feedback(messages):
        feedback = json.loads(messages[1].content)["revision_feedback"]
        return call("read_saved_source", {"source_id": feedback["revision_request"]["source_ids"][0]}, 4)

    with closing(workflow_store(path)) as store:
        lead = Script(
            [
                call("read_source", {"path": "logic.py"}, 1),
                lambda m: call("submit_finding", {"claim": BROAD, "source_ids": [source_id(m)]}, 2),
                call("set_progress", {"focus": "Check adjacent callers", "next_steps": "Inspect context"}, 3),
                read_feedback,
                finish(5),
                update,
            ]
        )
        verifier = Script(
            [
                read_candidate,
                request_revision,
                *(
                    [
                        read_candidate,
                        lambda m: call(
                            "approve_public_text",
                            {
                                "source_ids": [source_id(m)],
                                "absence_claims": [],
                                "reason": "The sole-provider path is excluded.",
                            },
                            4,
                        ),
                    ]
                    if changed
                    else []
                ),
            ]
        )
        report = await DeliveryRuntime(store, Gateway(), lead, verifier).run("Review this change")
        (finding,) = store.list_findings()
        assert finding["revision"] == (2 if changed else 1)
        assert len(store.list_verifications()) == (2 if changed else 1)
        assert verifier.calls == (4 if changed else 2)
        if changed:
            assert report["status"] == "complete" and len(store.list_outbox()) == 1
        else:
            assert report["status"] == "partial" and not store.list_outbox()
            (handoff,) = report["revision_work"]
            assert handoff["finding_id"] == finding["id"] and handoff["outcome"]["status"] == "partial"
    with closing(DeliveryStore.reopen(path)) as store:
        restart = await DeliveryRuntime(store, Gateway(), Script([]), Script([])).run("Review this change")
        assert restart == report


async def test_unchanged_malformed_discovery_does_not_resample_after_reopen(tmp_path):
    path = tmp_path / "review.sqlite"
    with closing(workflow_store(path)) as store:
        lead = Script([call("unknown_tool", {}, turn) for turn in range(3)])
        result = await DeliveryRuntime(store, Gateway(), lead, Script([])).run("Review this change")
        assert result["status"] == "partial" and lead.calls == 3
    with closing(DeliveryStore.reopen(path)) as store:
        result_after_reopen = await DeliveryRuntime(store, Gateway(), Script([]), Script([])).run("Review this change")
        assert result_after_reopen == result
