import hashlib
import json
from contextlib import closing
from pathlib import Path

import pytest

from reviewforge.review_delivery import integration
from reviewforge.review_delivery.contracts import GROUNDED_REVISION_PUBLIC_TEXT_CONTRACT, PUBLIC_TEXT_ENV
from reviewforge.review_delivery.recovery import supply_recovery_evidence
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_entry import NativeModel, call, lead_script, product, source_id, state
from tests.test_review_delivery_public_text import approval_basis, public_text
from tests.test_review_delivery_recovery import (
    ATTEMPTED,
    MISSING_FACT,
    POLICY,
    RECOVERY_CONDITION,
    SOURCE_REVISION,
    SOURCE_URL,
    _subprocess,
)

DISPUTED_PREMISE = "Trigger scenario 1 is supported and its result must be nonzero."
UNRELATED = "Compatibility contract v2\nTrigger scenario 2 is supported and its result may be zero.\n"
NARROWED = {"title": "The result constant changed", "body": "Reading result directly returns zero instead of one."}
APPROVAL_REASON = "The contract supports the exact trigger and requires a nonzero result."


def _recovery_approval_basis(code, supplement):
    return {
        "reachable_trigger": DISPUTED_PREMISE,
        "trigger_source_ids": [code, supplement],
        "limiting_case": "This is the result value for trigger scenario 1 only.",
        "limiting_source_ids": [code],
        "compatibility": "The text claims only an incorrect result for the supported scenario 1.",
    }


def _revise(messages, turn):
    task = json.loads(messages[1].content)
    assert "recovery" not in task
    code = task["lead_source_ids"][0]
    if turn == 1:
        return call("read_saved_source", {"source_id": code}, turn)
    assert turn == 2
    return call(
        "request_finding_revision",
        {
            "source_ids": [code],
            "absence_claims": [],
            "affected_text": task["claim"]["body"],
            "counterexample": "The implementation does not establish support for trigger scenario 1.",
            "revision_direction": "Limit the finding to direct code behavior without asserting scenario support.",
            "narrower_defect": "Reading the result constant directly observes zero instead of the previous one.",
            "narrower_source_ids": [code],
        },
        turn,
    )


@pytest.fixture
async def saved_revise(tmp_path, monkeypatch):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, GROUNDED_REVISION_PUBLIC_TEXT_CONTRACT)
    lead, verifier = NativeModel(lead_script()), NativeModel(_revise)
    entry, remote, github = product(tmp_path, monkeypatch, lead, verifier)
    try:
        initial = await entry.run(state())
        assert initial["status"] == "partial", initial["runtime"]
        (finding,), (verdict,) = initial["findings"], initial["verdicts"]
        assert finding["state"] == verdict["verdict"] == "revise"
        assert initial["comments_sent"] == remote["posts"] == remote["patches"] == 0
        assert not initial["deliveries"]
        lead._forbidden = verifier._forbidden = True
        yield entry, remote, lead, initial, finding, verdict
    finally:
        await github.close()


def _submission(tmp_path, report, finding, verdict, document_text):
    document = tmp_path / "compatibility-v2.txt"
    document.write_bytes(document_text.encode())
    return (tmp_path, report["run_id"], finding["id"]), {
        "finding_revision": finding["revision"],
        "gap_verdict_id": verdict["id"],
        "document_path": document,
        "source_url": SOURCE_URL,
        "source_revision": SOURCE_REVISION,
        "sha256": hashlib.sha256(document_text.encode()).hexdigest(),
        "disputed_premise": DISPUTED_PREMISE,
    }


async def _supply_cli(destination, options):
    cli_args = []
    for key, value in options.items():
        flag = "--document" if key == "document_path" else "--" + key.replace("_", "-")
        cli_args.extend([flag, value])
    return await _subprocess(
        "from reviewforge.cli import main; main()",
        "supply-finding-evidence",
        "--state-dir",
        destination[0],
        "--run-id",
        destination[1],
        "--finding-id",
        destination[2],
        *cli_args,
    )


def _recover(receipt, finding, revise, document_text, disposition):
    def reply(messages, turn):
        task = json.loads(messages[1].content)
        assert (task["finding_id"], task["revision"], task["public_text"]) == (
            finding["id"],
            finding["revision"],
            public_text(finding["claim"]),
        )
        recovery = task["recovery"]
        assert recovery["gap_verdict_id"] == revise["id"]
        assert recovery["disputed_premise"] == DISPUTED_PREMISE
        assert recovery["revision_request"] == {**revise["revision_request"], "source_ids": revise["source_ids"]}
        (supplement,) = recovery["sources"]
        assert "content" not in supplement
        assert supplement["id"] == receipt["source_id"]
        assert supplement["metadata"]["provenance"]["source_url"] == SOURCE_URL
        code = task["lead_source_ids"][0]
        if turn == 1:
            assert document_text not in "\n".join(str(message.content) for message in messages)
            return call("read_saved_source", {"source_id": code}, turn)
        if turn == 2:
            return call("read_saved_source", {"source_id": supplement["id"]}, turn)
        assert turn == 3
        working_set = json.loads(messages[2].content.split(": ", 1)[1])
        originals = {source["id"]: source["content"] for source in working_set["retained_sources"]}
        assert originals[supplement["id"]] == document_text
        assert "result = 0" in originals[code]
        evidence = {"source_ids": [code, supplement["id"]], "absence_claims": []}
        if disposition == "needs_evidence":
            return call(
                "submit_verdict",
                {
                    **evidence,
                    "verdict": "needs_evidence",
                    "reason": "The supplied contract covers scenario 2 and leaves scenario 1 unresolved.",
                    "missing_fact": MISSING_FACT,
                    "attempted": [*ATTEMPTED, "Supplied compatibility contract for trigger scenario 2"],
                    "recovery_condition": RECOVERY_CONDITION,
                },
                turn,
            )
        return call(
            "approve_public_text",
            {
                **evidence,
                "reason": APPROVAL_REASON,
                "approval_basis": _recovery_approval_basis(code, supplement["id"]),
            },
            turn,
        )

    return reply


@pytest.mark.parametrize(
    ("document_text", "disposition"),
    [(POLICY, "accept"), (UNRELATED, "needs_evidence")],
    ids=["supported", "unrelated"],
)
async def test_same_revise_version_reopens_only_for_submitted_material(
    tmp_path, saved_revise, document_text, disposition
):
    entry, remote, lead, initial, finding, revise = saved_revise
    untouched = await entry.run(state())
    assert untouched["status"] == "partial" and untouched["runtime"] == initial["runtime"]
    assert untouched["verdicts"] == [revise] and not untouched["deliveries"]
    initial_requests = initial["metrics"]["usage"]["physical_requests"]
    assert untouched["metrics"]["usage"]["physical_requests"] == initial_requests

    destination, options = _submission(tmp_path, initial, finding, revise, document_text)
    without_premise = {key: value for key, value in options.items() if key != "disputed_premise"}
    with pytest.raises(ValueError, match="disputed premise"):
        supply_recovery_evidence(*destination, **without_premise)

    database = tmp_path / initial["run_id"] / "review.sqlite"
    with closing(DeliveryStore.reopen(database)) as store:
        code = store.get_source(finding["source_ids"][0])["content"]
    alternate_path = tmp_path / "already-delivered.txt"
    alternate_path.write_bytes(code)
    with pytest.raises(ValueError, match="new material that has not already been delivered"):
        supply_recovery_evidence(
            *destination,
            **{
                **options,
                "document_path": alternate_path,
                "source_url": "https://example.test/renamed-contract",
                "source_revision": "v3",
                "sha256": hashlib.sha256(code).hexdigest(),
            },
        )

    queued = await _supply_cli(destination, options)
    assert queued.returncode == 0, queued.stderr
    receipt = json.loads(queued.stdout)
    assert receipt["status"] == "queued" and receipt["disputed_premise"] == DISPUTED_PREMISE
    duplicate = {**receipt, "status": "already_queued"}
    assert supply_recovery_evidence(*destination, **options) == duplicate
    with pytest.raises(ValueError, match="different disputed premise"):
        supply_recovery_evidence(*destination, **{**options, "disputed_premise": "Scenario 2 is supported."})

    with closing(DeliveryStore.reopen(database)) as store:
        original_session = store.get_verification(revise["task_id"])["session_id"]
        assert original_session != receipt["session_id"]
        assert store.get_finding(finding["id"]) == finding
        assert store.get_outbox(finding["id"]) is None
        assert store.get_source(receipt["source_id"])["content"] == document_text.encode()
        assert not store.delivered_sources(receipt["session_id"])
        with pytest.raises(ValueError, match="unknown source for this session"):
            store.require_source_access(original_session, receipt["source_id"])

    verifier = NativeModel(_recover(receipt, finding, revise, document_text, disposition))
    entry._model_router.get_llm = lambda name: lead if name == "v42_reviewer" else verifier
    resolved = await entry.run(state())
    assert len(resolved["verdicts"]) == 2, resolved["runtime"]
    previous, recovered = resolved["verdicts"]
    assert previous == revise
    assert (recovered["finding_id"], recovered["finding_revision"], recovered["task_id"], recovered["verdict"]) == (
        finding["id"],
        finding["revision"],
        receipt["verification_id"],
        disposition,
    )
    assert resolved["findings"] == [{**finding, "state": disposition}]
    assert len(verifier._inputs) == 3
    requests = resolved["metrics"]["usage"]["physical_requests"]
    assert requests == initial_requests + 3
    assert supply_recovery_evidence(*destination, **options) == duplicate
    if disposition == "accept":
        assert resolved["status"] == "completed", resolved["runtime"]
        assert remote["posts"] == resolved["comments_sent"] == 1 and remote["patches"] == 0
        assert remote["comments"][0]["body"].startswith(public_text(finding["claim"]) + "\n\n")
        assert receipt["source_id"] in recovered["approval_basis"]["trigger_source_ids"]
        restart = await _subprocess(
            "import asyncio, sys; from tests.test_review_delivery_recovery import _restart; "
            "asyncio.run(_restart(sys.argv[1], int(sys.argv[2])))",
            tmp_path,
            requests,
        )
        assert restart.returncode == 0, restart.stderr
    else:
        assert resolved["status"] == "partial", resolved["runtime"]
        assert not resolved["deliveries"] and remote["posts"] == remote["patches"] == resolved["comments_sent"] == 0
        assert recovered["missing_fact"] == MISSING_FACT
        assert recovered["recovery_condition"] == RECOVERY_CONDITION
        verifier._forbidden = True
        again = await entry.run(state())
        assert again["verdicts"] == resolved["verdicts"] and not again["deliveries"]
        assert again["metrics"]["usage"]["physical_requests"] == requests


async def test_wrong_or_superseded_revision_conflicts_and_cannot_publish(tmp_path, saved_revise):
    entry, remote, lead, initial, finding, revise = saved_revise
    destination, options = _submission(tmp_path, initial, finding, revise, POLICY)
    conflict = {
        "status": "conflict",
        "error_code": "stale_finding_revision",
        "finding_id": finding["id"],
        "finding_revision": finding["revision"],
        "state": "revise",
    }
    wrong = await _supply_cli(destination, {**options, "finding_revision": finding["revision"] + 1})
    assert wrong.returncode == 2 and not wrong.stdout
    assert wrong.stderr.startswith("{"), wrong.stderr
    assert json.loads(wrong.stderr) == conflict

    receipt = supply_recovery_evidence(*destination, **options)
    assert receipt["status"] == "queued"
    database = tmp_path / initial["run_id"] / "review.sqlite"
    with closing(DeliveryStore.reopen(database)) as verifying_store:
        # The old verifier has received its originals, but has not committed the approval.
        code = finding["source_ids"][0]
        sources = [code, receipt["source_id"]]
        verifying_store.record_delivery(receipt["session_id"], sources)
        with closing(DeliveryStore.reopen(database)) as editing_store:
            newer = editing_store.update_finding(
                finding["id"], NARROWED, [code], "Apply the requested restriction to this finding."
            )
        assert (newer["id"], newer["revision"], newer["state"]) == (finding["id"], finding["revision"] + 1, "open")
        with pytest.raises(ValueError, match="stale verification"):
            verifying_store.record_verdict(
                receipt["verification_id"],
                "accept",
                sources,
                reason=APPROVAL_REASON,
                approved_text=public_text(finding["claim"]),
                approval_basis=_recovery_approval_basis(code, receipt["source_id"]),
            )
        assert verifying_store.list_verdicts() == [revise]
        assert not verifying_store.list_outbox()

    current_conflict = {**conflict, "finding_revision": newer["revision"], "state": newer["state"]}
    for requested_revision in (finding["revision"], newer["revision"]):
        stale = await _supply_cli(destination, {**options, "finding_revision": requested_revision})
        assert stale.returncode == 2 and not stale.stdout
        assert stale.stderr.startswith("{"), stale.stderr
        assert json.loads(stale.stderr) == current_conflict

    def review_current(messages, turn):
        task = json.loads(messages[1].content)
        assert task["finding_id"] == newer["id"] and task["revision"] == newer["revision"]
        assert task["public_text"] == public_text(NARROWED) and "recovery" not in task
        if turn == 1:
            return call("read_saved_source", {"source_id": code}, turn)
        assert turn == 2
        return call(
            "approve_public_text",
            {
                "source_ids": [source_id(messages)],
                "absence_claims": [],
                "reason": "The code changes the value read directly from result from one to zero.",
                "approval_basis": approval_basis(code),
            },
            turn,
        )

    verifier = NativeModel(review_current)
    entry._model_router.get_llm = lambda name: lead if name == "v42_reviewer" else verifier
    resumed = await entry.run(state())
    assert resumed["status"] == "completed", resumed["runtime"]
    assert len(verifier._inputs) == 2
    previous, current = resumed["verdicts"]
    assert previous == revise
    assert (current["finding_id"], current["finding_revision"], current["verdict"]) == (
        newer["id"],
        newer["revision"],
        "accept",
    )
    assert resumed["comments_sent"] == remote["posts"] == 1 and remote["patches"] == 0
    assert remote["comments"][0]["body"].startswith(public_text(NARROWED) + "\n\n")


async def test_revise_intake_rejects_a_different_frozen_kernel_without_writing(tmp_path, monkeypatch):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, GROUNDED_REVISION_PUBLIC_TEXT_CONTRACT)
    lead, verifier = NativeModel(lead_script()), NativeModel(_revise)
    entry, remote, github = product(tmp_path, monkeypatch, lead, verifier)
    runtime_file = Path(integration.__file__).with_name("runtime.py")
    read_bytes = Path.read_bytes

    def historical_bytes(path):
        content = read_bytes(path)
        return content + b"\n# Older runtime revision.\n" if path == runtime_file else content

    try:
        # Freeze the previous runtime's source identity via normal product entry.
        with monkeypatch.context() as historical:
            historical.setattr(Path, "read_bytes", historical_bytes)
            initial = await entry.run(state())
        assert initial["status"] == "partial", initial["runtime"]
        (finding,), (verdict,) = initial["findings"], initial["verdicts"]
        assert finding["state"] == verdict["verdict"] == "revise"
        database = tmp_path / initial["run_id"] / "review.sqlite"
        lead._forbidden = verifier._forbidden = True
        resumed = await entry.run(state())
        assert resumed["runtime"]["error"]["message"] == "run binding mismatch"
        before = database.read_bytes()
        destination, options = _submission(tmp_path, initial, finding, verdict, POLICY)

        with pytest.raises(ValueError, match="installed review delivery kernel.*frozen run binding"):
            supply_recovery_evidence(*destination, **options)

        assert database.read_bytes() == before
        assert remote["posts"] == remote["patches"] == 0
    finally:
        await github.close()
