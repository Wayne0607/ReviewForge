import json

import pytest

from reviewforge.review_delivery.contracts import GROUNDED_REVISION_PUBLIC_TEXT_CONTRACT, PUBLIC_TEXT_ENV
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_entry import HEAD, NativeModel, Workspace, call, product, source_id, state
from tests.test_review_delivery_public_text import exact_store, last_result, public_text, start_verification

BROAD = {"title": "Pagination skips the last page", "body": "The last page is skipped for every positive total."}
NARROW = {
    "title": "Pagination skips the last full page",
    "body": "For a positive total divisible by 50, the last full page is skipped. Other totals retain their last page.",
}
HEAD_CODE = (
    b"def page_starts(total):\n    stop = total - 50 if total % 50 == 0 else total\n    return range(0, stop, 50)\n"
)
BASE_CODE = b"def page_starts(total):\n    return range(0, total, 50)\n"


def revise_fields(sid):
    return {
        "affected_text": BROAD["body"],
        "counterexample": "A total of 2 still visits the only page.",
        "revision_direction": "Restrict the finding to totals with a missing final page.",
        "narrower_defect": "A total of 100 leaves records 51 through 100 unvisited because the range excludes 50.",
        "narrower_source_ids": [sid],
    }


def test_grounded_revision_requires_cited_originals_and_persists_on_the_same_finding(tmp_path):
    store, finding_id, sid = exact_store(tmp_path, GROUNDED_REVISION_PUBLIC_TEXT_CONTRACT)
    original = store.get_finding(finding_id)["claim"]
    task = start_verification(store, finding_id, sid, deliver=False)
    fields = {**revise_fields(sid), "affected_text": original["body"]}
    with pytest.raises(ValueError, match="not delivered to verifier"):
        store.record_verdict(task, "revise", [sid], revision_request=fields)
    session = store.get_verification(task)["session_id"]
    machine = store.put_source(
        "machine_check",
        "head",
        b"check",
        {"kind": "test", "metadata": {"check_type": "closed-text-1"}, "path": "", "revision": store.binding.head_sha},
    )["id"]
    store.record_delivery(session, [sid, machine])
    with pytest.raises(ValueError, match="narrower_defect and narrower_source_ids"):
        store.record_verdict(task, "revise", [sid], revision_request={**fields, "narrower_defect": " "})
    with pytest.raises(ValueError, match="must cite evidence in this verdict"):
        store.record_verdict(task, "revise", [sid], revision_request={**fields, "narrower_source_ids": [machine]})
    with pytest.raises(ValueError, match="require original evidence including pinned source code"):
        store.record_verdict(
            task, "revise", [sid, machine], revision_request={**fields, "narrower_source_ids": [sid, machine]}
        )
    unpaged_check = store.put_source("original", "head", b"check", store.get_source(machine)["metadata"])["id"]
    store.record_delivery(session, [unpaged_check])
    with pytest.raises(ValueError, match="require original evidence including pinned source code"):
        store.record_verdict(
            task,
            "revise",
            [sid, unpaged_check],
            revision_request={**fields, "narrower_source_ids": [sid, unpaged_check]},
        )
    assert not store.list_verdicts() and not store.list_outbox()
    assert store.get_finding(finding_id)["state"] == "open"

    verdict = store.record_verdict(task, "revise", [sid], revision_request=fields)
    assert verdict["finding_id"] == finding_id
    assert not store.list_outbox()
    store.close()
    reopened = DeliveryStore.reopen(tmp_path / "store.sqlite")
    try:
        assert reopened.revision_request(finding_id, 1) == {**fields, "source_ids": [sid]}
        assert reopened.record_verdict(task, "revise", [sid], revision_request=fields) == verdict
        with pytest.raises(ValueError, match="different public-text disposition"):
            reopened.record_verdict(
                task, "revise", [sid], revision_request={**fields, "narrower_defect": "A changed explanation."}
            )
    finally:
        reopened.close()


async def test_grounded_revision_product_corrects_and_delivers_a_code_only_finding(tmp_path, monkeypatch):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, GROUNDED_REVISION_PUBLIC_TEXT_CONTRACT)

    def read_pagination(workspace, path):
        assert path == "logic.py"
        return HEAD_CODE if workspace.head_sha == HEAD else BASE_CODE

    monkeypatch.setattr(Workspace, "read_bytes", read_pagination)

    def reviewer(messages, turn):
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": BROAD, "source_ids": [source_id(messages)]}, turn)
        result = last_result(messages)
        if turn == 3:
            verification = result["verification"]
            refs = verification["source_ids"]
            assert verification["revision_request"] == revise_fields(refs[0])
            return call(
                "update_finding",
                {
                    "finding_id": result["finding_id"],
                    "claim": NARROW,
                    "source_ids": refs,
                    "same_defect_reason": "Apply the verified input condition to the same pagination regression.",
                },
                turn,
            )
        assert result["verification"]["approved_text"] == public_text(NARROW)
        return call("finish_review", {"summary": "Reviewed page boundaries", "gaps": []}, turn)

    def verifier(messages, turn):
        task = json.loads(messages[1].content)
        assert "words verbatim and identify their original source ID" in messages[0].content
        assert "no policy or documentation citation is needed" in messages[0].content
        assert "whether a particular use is supported, submit needs_evidence" in messages[0].content
        if turn in {1, 4}:
            return call("read_saved_source", {"source_id": task["lead_source_ids"][0]}, turn)
        assert any("total - 50 if total % 50 == 0" in str(message.content) for message in messages)
        sid = task["lead_source_ids"][0]
        evidence = {"source_ids": [sid], "absence_claims": []}
        fields = revise_fields(sid)
        if turn == 2:
            del fields["narrower_defect"]
            return call("request_finding_revision", {**evidence, **fields}, turn)
        if turn == 3:
            assert "narrower_defect" in last_result(messages)["error"]
            return call("request_finding_revision", {**evidence, **fields}, turn)
        return call(
            "approve_public_text",
            {
                **evidence,
                "reason": "The original code omits a page for positive multiples of the page size.",
                "approval_basis": {
                    "reachable_trigger": fields["narrower_defect"],
                    "trigger_source_ids": [sid],
                    "limiting_case": fields["counterexample"],
                    "limiting_source_ids": [sid],
                    "compatibility": "The revised text explicitly restricts its scope to positive multiples of 50.",
                },
            },
            turn,
        )

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        report = await entry.run(state())
        assert report["status"] == "completed", report["runtime"]
        assert len(report["findings"]) == 1
        assert [v["verdict"] for v in report["verdicts"]] == ["revise", "accept"]
        assert {v["finding_id"] for v in report["verdicts"]} == {report["findings"][0]["id"]}
        assert remote["posts"] == 1 and not remote["patches"]
        assert remote["comments"][0]["body"].startswith(public_text(NARROW) + "\n\n")
        lead._forbidden = independent._forbidden = True
        again = await entry.run(state())
        assert again["verdicts"] == report["verdicts"] and remote["posts"] == 1
    finally:
        await github.close()
