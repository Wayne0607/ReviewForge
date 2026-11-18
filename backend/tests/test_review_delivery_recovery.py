import asyncio
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from reviewforge.review_delivery.contracts import GROUNDED_REVISION_PUBLIC_TEXT_CONTRACT, PUBLIC_TEXT_ENV
from reviewforge.review_delivery.recovery import supply_recovery_evidence
from reviewforge.review_delivery.store import DeliveryStore
from reviewforge.review_v42.integration import _process_lock
from tests.test_review_delivery_entry import NativeModel, call, lead_script, product, source_id, state

MISSING_FACT = "Is trigger scenario 1 part of the supported interface?"
ATTEMPTED = ["Pinned implementation of the result calculation"]
RECOVERY_CONDITION = "Supply the versioned compatibility contract for trigger scenario 1."
POLICY = "Compatibility contract v2\r\nTrigger scenario 1 is supported and its result must be nonzero.\r\n"
SOURCE_URL = "https://example.test/compatibility/releases/v2"
SOURCE_REVISION = "v2"


def _missing(messages, turn):
    task = json.loads(messages[1].content)
    assert "recovery" not in task
    assert POLICY.strip() not in "\n".join(str(message.content) for message in messages)
    if turn == 1:
        return call("read_saved_source", {"source_id": task["lead_source_ids"][0]}, turn)
    assert turn == 2
    return call(
        "submit_verdict",
        {
            "verdict": "needs_evidence",
            "source_ids": [source_id(messages)],
            "reason": "Reachability as a supported scenario is unknown.",
            "missing_fact": MISSING_FACT,
            "attempted": ATTEMPTED,
            "recovery_condition": RECOVERY_CONDITION,
        },
        turn,
    )


def _recover(receipt, original_verdict):
    def reply(messages, turn):
        task = json.loads(messages[1].content)
        recovery = task["recovery"]
        assert (task["finding_id"], task["revision"]) == (receipt["finding_id"], receipt["finding_revision"])
        assert recovery["gap_verdict_id"] == original_verdict["id"]
        assert (recovery["missing_fact"], recovery["attempted"], recovery["recovery_condition"]) == (
            MISSING_FACT,
            ATTEMPTED,
            RECOVERY_CONDITION,
        )
        supplemental = recovery["sources"][0]
        supplemental_id = supplemental["id"]
        assert supplemental_id == receipt["source_id"]
        provenance = supplemental["metadata"]["provenance"]
        assert provenance["source_url"] == SOURCE_URL
        assert provenance["revision"] == SOURCE_REVISION
        assert provenance["capture_method"] == "operator_supplied"
        code_id = task["lead_source_ids"][0]
        if turn == 1:
            assert "content" not in supplemental
            return call("read_saved_source", {"source_id": code_id}, turn)
        if turn == 3:
            assert "read the supplemental original" in messages[-1].content
            return call("read_saved_source", {"source_id": supplemental_id}, turn)
        if turn == 4:
            working_set = json.loads(messages[2].content.split(": ", 1)[1])
            resident = {source["id"]: source["content"] for source in working_set["retained_sources"]}
            assert resident[supplemental_id] == POLICY
        if turn == 5:
            assert "cite the supplemental original" in messages[-1].content
        trigger_sources = [code_id, supplemental_id] if turn == 5 else [code_id]
        return call(
            "approve_public_text",
            {
                "source_ids": [code_id, supplemental_id] if turn >= 4 else [code_id],
                "reason": "The versioned compatibility contract makes the result regression actionable.",
                "absence_claims": [],
                "approval_basis": {
                    "reachable_trigger": "The supported scenario in the contract reaches the changed result.",
                    "trigger_source_ids": trigger_sources,
                    "limiting_case": "The claim concerns trigger scenario 1 only.",
                    "limiting_source_ids": [code_id],
                    "compatibility": "The text names the supported scenario and the incorrect result.",
                },
            },
            turn,
        )

    return reply


async def _restart(directory, expected_requests):
    lead = NativeModel(lead_script())
    verifier = NativeModel(_missing)
    lead._forbidden = verifier._forbidden = True
    with pytest.MonkeyPatch.context() as patch:
        obj, remote, github = product(directory, patch, lead, verifier)
        try:
            result = await obj.run(state())
            assert result["status"] == "completed", result["runtime"]
            assert result["comments_sent"] == 1 and remote["posts"] == remote["patches"] == 0
            assert result["metrics"]["usage"]["physical_requests"] == expected_requests
            assert not lead._inputs and not verifier._inputs
        finally:
            await github.close()


async def _subprocess(command, *args):
    return await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", command, *map(str, args)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=45,
    )


async def test_operator_supplies_missing_contract_then_same_finding_publishes_once(tmp_path, monkeypatch):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, GROUNDED_REVISION_PUBLIC_TEXT_CONTRACT)
    lead, verifier = NativeModel(lead_script()), NativeModel(_missing)
    obj, remote, github = product(tmp_path, monkeypatch, lead, verifier)
    try:
        initial = await obj.run(state())
        assert initial["status"] == "partial", initial["runtime"]
        assert initial["comments_sent"] == remote["posts"] == 0
        finding, gap = initial["findings"][0], initial["verdicts"][0]
        assert finding["state"] == gap["verdict"] == "needs_evidence"
        assert (gap["missing_fact"], gap["attempted"], gap["recovery_condition"]) == (
            MISSING_FACT,
            ATTEMPTED,
            RECOVERY_CONDITION,
        )
        database = tmp_path / initial["run_id"] / "review.sqlite"
        store = DeliveryStore.reopen(database)
        try:
            binding = store.binding
            prior_session = store.get_verification(gap["task_id"])["session_id"]
            assert not any(source["snapshot_side"] == "external" for source in store.list_sources())
        finally:
            store.close()

        document = tmp_path / "compatibility-v2.txt"
        document.write_bytes(POLICY.encode())
        options = {
            "finding_revision": finding["revision"],
            "gap_verdict_id": gap["id"],
            "document_path": document,
            "source_url": SOURCE_URL,
            "source_revision": SOURCE_REVISION,
            "sha256": hashlib.sha256(POLICY.encode()).hexdigest(),
        }
        destination = (tmp_path, initial["run_id"], finding["id"])
        with pytest.raises(ValueError, match="SHA-256 mismatch"):
            supply_recovery_evidence(*destination, **{**options, "sha256": "a" * 64})
        with pytest.raises(ValueError, match="gap verdict does not match"):
            supply_recovery_evidence(*destination, **{**options, "finding_revision": finding["revision"] + 1})
        with _process_lock(tmp_path / "locks" / (initial["run_id"] + ".lock")):
            with pytest.raises(BlockingIOError):
                supply_recovery_evidence(*destination, **options)

        queued = await _subprocess(
            "from reviewforge.cli import main; main()",
            "supply-finding-evidence",
            "--state-dir",
            tmp_path,
            "--run-id",
            initial["run_id"],
            "--finding-id",
            finding["id"],
            "--finding-revision",
            finding["revision"],
            "--gap-verdict-id",
            gap["id"],
            "--document",
            document,
            "--source-url",
            SOURCE_URL,
            "--source-revision",
            SOURCE_REVISION,
            "--sha256",
            options["sha256"],
        )
        assert queued.returncode == 0, queued.stderr
        receipt = json.loads(queued.stdout)
        assert receipt["status"] == "queued"
        assert supply_recovery_evidence(*destination, **options) == {**receipt, "status": "already_queued"}
        assert receipt["session_id"] != prior_session

        store = DeliveryStore.reopen(database)
        try:
            assert store.binding == binding
            assert store.get_finding(finding["id"]) == finding
            assert store.get_outbox(finding["id"]) is None
            with pytest.raises(ValueError, match="unknown source for this session"):
                store.require_source_access(prior_session, receipt["source_id"])
            assert receipt["source_id"] not in {source["id"] for source in store.list_session_sources(prior_session)}
            assert not store.delivered_sources(receipt["session_id"])
            assert store.get_source(receipt["source_id"])["content"] == POLICY.encode()
        finally:
            store.close()
        changed_doc = b"Updated local copy must not change the captured original.\n"
        document.write_bytes(changed_doc)
        changed_options = {**options, "sha256": hashlib.sha256(changed_doc).hexdigest()}
        with pytest.raises(ValueError, match="already has a different captured document"):
            supply_recovery_evidence(*destination, **changed_options)

        lead._forbidden = True
        recovered_verifier = NativeModel(_recover(receipt, gap))
        obj._model_router.get_llm = lambda name: lead if name == "v42_reviewer" else recovered_verifier
        recovered = await obj.run(state())
        assert recovered["status"] == "completed", recovered["runtime"]
        assert len(verifier._inputs) == 2 and len(recovered_verifier._inputs) == 5
        assert len(recovered["findings"]) == remote["posts"] == recovered["comments_sent"] == 1
        previous, approval = recovered["verdicts"]
        assert previous == gap
        assert approval["verdict"] == "accept"
        assert approval["task_id"] == receipt["verification_id"]
        assert (approval["finding_id"], approval["finding_revision"]) == (finding["id"], finding["revision"])
        assert receipt["source_id"] in approval["approval_basis"]["trigger_source_ids"]
        assert remote["comments"][0]["body"].startswith(approval["approved_text"])
        assert remote["patches"] == 0

        store = DeliveryStore.reopen(database)
        try:
            assert store.binding == binding
            assert receipt["source_id"] in store.delivered_sources(receipt["session_id"])
            assert receipt["source_id"] not in store.delivered_sources(prior_session)
            requests = [
                turn["payload"]
                for turn in store.list_turns(receipt["session_id"])
                if turn["payload"]["type"] == "request"
            ]
            assert receipt["source_id"] not in requests[0]["source_ids"]
            assert any(receipt["source_id"] in request["source_ids"] for request in requests[1:])
        finally:
            store.close()

        restart = await _subprocess(
            "import asyncio, sys; from tests.test_review_delivery_recovery import _restart; "
            "asyncio.run(_restart(sys.argv[1], int(sys.argv[2])))",
            tmp_path,
            recovered["metrics"]["usage"]["physical_requests"],
        )
        assert restart.returncode == 0, restart.stderr
    finally:
        await github.close()
