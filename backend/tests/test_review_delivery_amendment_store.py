import hashlib

import pytest

from reviewforge.review_delivery import store as delivery_store
from reviewforge.review_delivery.contracts import AMENDMENT_PUBLIC_TEXT_CONTRACT, Binding
from reviewforge.review_delivery.publication import FindingPublisher
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_publication import BASE, HEAD, Github


@pytest.fixture
def amendment(tmp_path):
    db = DeliveryStore(
        tmp_path / "amendment.sqlite",
        Binding("run", "owner/repo", 3, BASE, HEAD, {}, {"verdict_text_contract": AMENDMENT_PUBLIC_TEXT_CONTRACT}),
    )
    db.create_session("lead", "lead")
    source = db.put_source(
        "original",
        "head",
        b"def ms(seconds):\n    return seconds * 100\n",
        {"kind": "source", "path": "unit.py", "revision": HEAD},
    )
    yield db, source["id"]
    db.close()


def verify(db, finding, source):
    session = db.create_session("verifier")
    task = db.create_verification(finding["id"], session["id"])
    db.record_delivery(task["session_id"], [source])
    return task["id"]


def approve(db, task, source, reviews=None, supplemental=None, prior_review=None):
    triggers = [source, supplemental] if supplemental else [source]
    return db.record_verdict(
        task,
        "accept",
        triggers,
        reason="The pinned function determines this output.",
        approved_text=db.verification_public_text(task),
        approval_basis={
            "reachable_trigger": "A caller passes 1 second.",
            "limiting_case": "Passing 0 still returns zero.",
            "compatibility": "Seconds and milliseconds have a fixed conversion.",
            "trigger_source_ids": triggers,
            "limiting_source_ids": [source],
        },
        change_reviews=reviews,
        prior_approval_review=prior_review,
    )


def reviews(db, task, source):
    return [
        {"change_id": change["id"], "reason": "Checked the formula against the shown examples.", "source_ids": [source]}
        for change in db.verification_amendment(task)["changes"]
    ]


def retain(accepted, source):
    return {
        "verdict_id": accepted["id"],
        "disposition": "retain",
        "reason": "One second still returns 100 ms.",
        "source_ids": [source],
    }


def replace(accepted, source, affected, reason):
    return {
        "verdict_id": accepted["id"],
        "disposition": "replace",
        "affected_text": affected,
        "reason": reason,
        "source_ids": [source],
    }


async def test_withheld_amendment_keeps_public_origin_and_later_supported_change_updates_it(amendment, tmp_path):
    db, source = amendment
    finding = db.create_finding({"body": "1 second returns 100 instead of 1000."}, [source], "lead")
    ident = finding["id"]
    initial = approve(db, verify(db, finding, source), source)
    github = Github()
    publisher = FindingPublisher(db, github, 123)
    delivered = await publisher.publish(ident)
    assert delivered["status"] == "delivered"

    proposal = db.update_finding(ident, {"body": "Every duration is short by a factor of ten."}, [source], "clarify")
    task = verify(db, proposal, source)
    context = db.verification_amendment(task)
    assert context["approved_baseline"]["verdict_id"] == initial["id"]
    assert context["previous_candidate"]["verdict"]["id"] == initial["id"]
    assert context["changes"][0]["after"] == proposal["claim"]["body"]
    with pytest.raises(ValueError, match="every frozen text change"):
        approve(db, task, source)
    with pytest.raises(ValueError, match="frozen prior approval"):
        db.record_verdict(task, "reject", [source], reason="Zero stays zero.")
    disposition = {"reason": "Zero stays zero.", "prior_approval_review": retain(initial, source)}
    withheld = db.record_verdict(task, "reject", [source], **disposition)
    assert db.record_verdict(task, "reject", [source], **disposition) == withheld
    assert db.get_outbox(ident) == delivered
    assert db.approved_baseline(ident)["verdict_id"] == initial["id"]

    with_reopened = DeliveryStore.reopen(tmp_path / "amendment.sqlite")
    try:
        after_restart = FindingPublisher(with_reopened, github, 123)
        assert (await after_restart.publish(ident)) == delivered
        assert len(github.calls) == 1
        proposal = with_reopened.update_finding(
            ident, {"body": "For input 1, `ms` returns 100, but 1 second equals 1000 ms."}, [source], "same case"
        )
        task = verify(with_reopened, proposal, source)
        assert {item["against"] for item in with_reopened.verification_amendment(task)["changes"]} == {
            "approved_baseline",
            "previous_candidate",
        }
        replacement = replace(
            initial, source, "100 instead of 1000", "The unlabeled result omits the contractually required ms unit."
        )
        final = approve(with_reopened, task, source, reviews(with_reopened, task, source), prior_review=replacement)
        assert len(final["change_reviews"]) == 2
        assert final["prior_approval_review"] == replacement
        assert (await after_restart.publish(ident))["remote_id"] == delivered["remote_id"]
        assert len(github.calls) == 2 and len(github.comments) == 1
        assert with_reopened.approved_baseline(ident)["verdict_id"] == final["id"]
    finally:
        with_reopened.close()


def test_before_publication_exact_diff_covers_insert_replace_and_delete(amendment):
    db, source = amendment
    finding = db.create_finding({"body": "wrong\nanchor one\ndelete\nanchor two\nlast\n"}, [source], "lead")
    task = verify(db, finding, source)
    rejected = db.record_verdict(task, "reject", [source], reason="Wrong example.")
    proposal = db.update_finding(
        finding["id"], {"body": "100 ms\nanchor one\nanchor two\nlast\ninsert\n"}, [source], "correct example"
    )
    task = verify(db, proposal, source)
    context = db.verification_amendment(task)
    assert context["approved_baseline"] is None
    assert context["previous_candidate"]["verdict"] == rejected
    assert [(change["before"], change["after"]) for change in context["changes"]] == [
        ("wrong\n", "100 ms\n"),
        ("delete\n", ""),
        ("", "insert\n"),
    ]
    coverage = reviews(db, task, source)
    with pytest.raises(ValueError, match="exactly one"):
        approve(db, task, source, [*coverage[:-1], coverage[0]])
    withheld = coverage[0] | {"source_ids": ["not-independently-delivered"]}
    with pytest.raises(ValueError, match="delivered evidence"):
        approve(db, task, source, [withheld, *coverage[1:]])
    assert approve(db, task, source, coverage)["change_reviews"] == coverage


async def test_pending_accept_does_not_hide_published_baseline_then_challenge_withdraws_it(amendment):
    db, source = amendment
    finding = db.create_finding({"body": "Every duration fails to convert."}, [source], "lead")
    ident = finding["id"]
    initial = approve(db, verify(db, finding, source), source)
    github = Github()
    publisher = FindingPublisher(db, github, 123)
    receipt = await publisher.publish(ident)
    proposal = db.update_finding(ident, {"body": "Every nonzero duration fails to convert."}, [source], "same formula")
    task = verify(db, proposal, source)
    replacement = replace(
        initial, source, "Every duration", "Zero returns zero, so limit the reported defect to nonzero inputs."
    )
    pending = approve(db, task, source, reviews(db, task, source), prior_review=replacement)
    assert db.get_outbox(ident)["verdict_id"] == pending["id"]

    draft = db.update_finding(ident, {"body": "No caller can pass duration zero."}, [source], "same consequence")
    task = verify(db, draft, source)
    assert db.get_outbox(ident) == receipt
    assert db.verification_amendment(task)["approved_baseline"]["verdict_id"] == initial["id"]
    db.record_verdict(
        task, "reject", [source], reason="Unestablished bound.", prior_approval_review=retain(initial, source)
    )

    challenged = db.challenge_finding(ident, "Input 0 is accepted and converts to zero.", [source], challenge_id="zero")
    assert (
        db.challenge_finding(ident, "Input 0 is accepted and converts to zero.", [source], challenge_id="zero")
        == challenged
    )
    assert challenged["claim"] == finding["claim"]
    task = verify(db, challenged, source)
    invalidate = {
        "verdict_id": initial["id"],
        "disposition": "invalidate",
        "reason": "Input 0 returns 0.",
        "source_ids": [source],
        "affected_text": "Every duration",
    }
    with pytest.raises(ValueError, match="exact excerpt"):
        db.record_verdict(
            task,
            "reject",
            [source],
            reason="Refuted.",
            prior_approval_review=invalidate | {"affected_text": "No caller"},
        )
    db.record_verdict(task, "reject", [source], reason="Refuted.", prior_approval_review=invalidate)
    assert db.approved_baseline(ident) is None
    correction = await publisher.publish(ident)
    assert correction["remote_id"] == receipt["remote_id"]
    assert len(github.calls) == 2 and len(github.comments) == 1
    assert "Retracted" in correction["body"] and "Input 0 returns 0." in correction["body"]
    assert correction["body"].endswith(receipt["body"])


async def test_cited_recovery_original_is_readable_only_by_the_bound_amendment_verifier(amendment):
    db, source = amendment
    code_claim = {"body": "Published API contract requires milliseconds; 1 second returns 100."}
    finding = db.create_finding(code_claim, [source], "lead")
    ident = finding["id"]
    gap = db.record_verdict(
        verify(db, finding, source),
        "needs_evidence",
        [source],
        missing_fact="API output unit",
        recovery_condition="Provide the pinned API policy.",
    )
    content = b"API v1 returns a duration in milliseconds."
    recovery = db._queue_recovery(
        ident,
        1,
        gap["id"],
        content,
        {
            "source_url": "https://example.test/api-v1",
            "revision": "1",
            "sha256": hashlib.sha256(content).hexdigest(),
            "captured_at": "2026-11-19T00:00:00+00:00",
            "historical_head_time": False,
            "capture_method": "operator_supplied",
        },
    )
    supplemental = recovery["source_id"]
    db.record_delivery(recovery["session_id"], [source, supplemental])
    initial = approve(db, recovery["verification_id"], source, supplemental=supplemental)
    github = Github()
    assert await FindingPublisher(db, github, 123).publish(ident)

    candidate = db.update_finding(ident, {"body": code_claim["body"] + " Example: 1s → 100 ms."}, [source], "clarify")
    task = verify(db, candidate, source)
    session = db.get_verification(task)["session_id"]
    assert db.verification_amendment(task)["approved_baseline"]["verdict_id"] == initial["id"]
    assert supplemental not in db.delivered_sources(session)
    assert supplemental in {item["id"] for item in db.list_session_sources(session)}
    db.record_delivery(session, [supplemental])
    assert supplemental in db.delivered_sources(session)

    unrelated = db.create_finding({"body": "Unrelated finding."}, [source], "lead")
    other_session = db.get_verification(verify(db, unrelated, source))["session_id"]
    with pytest.raises(ValueError, match="unknown source for this session"):
        db.record_delivery(other_session, [supplemental])

    candidate = db.update_finding(
        ident, {"body": "New text unsupported by the published contract."}, [source], "clarify"
    )
    with pytest.raises(ValueError, match="fresh independent verifier session"):
        db.create_verification(ident, session)
    current = verify(db, candidate, source)
    db.record_verdict(
        current,
        "reject",
        [source],
        reason="No supported reachability.",
        prior_approval_review=retain(initial, source) | {"disposition": "invalidate", "affected_text": "API contract"},
    )
    replacement = db.update_finding(ident, {"body": "A proposed recovery."}, [source], "clarify")
    next_session = db.get_verification(verify(db, replacement, source))["session_id"]
    with pytest.raises(ValueError, match="unknown source for this session"):
        db.record_delivery(next_session, [supplemental])


async def test_pending_correction_precedes_accepted_replacement_across_lost_receipt_and_head_change(
    amendment, tmp_path
):
    db, source = amendment
    finding = db.create_finding({"body": "Every duration converts incorrectly."}, [source], "lead")
    ident = finding["id"]
    initial = approve(db, verify(db, finding, source), source)
    github = Github()
    publisher = FindingPublisher(db, github, 123)
    original = await publisher.publish(ident)
    challenged = db.challenge_finding(ident, "Input zero is a counterexample.", [source])
    correction = db.record_verdict(
        verify(db, challenged, source),
        "reject",
        [source],
        reason="No failure for zero.",
        prior_approval_review=retain(initial, source)
        | {"disposition": "invalidate", "affected_text": "Every duration"},
    )
    updated = db.update_finding(ident, {"body": "Input 1 incorrectly returns 100 ms."}, [source], "narrow to 1")
    task = verify(db, updated, source)
    replacement = approve(db, task, source, reviews(db, task, source))
    pending = db.get_outbox(ident)
    assert pending["verdict_id"] == correction["id"]
    assert pending["deferred_approval"] == {"verdict_id": replacement["id"], "finding_revision": updated["revision"]}

    github.head = "c" * 40
    github.fail = "lost"
    assert (await publisher.drain())[0]["status"] == "uncertain"
    assert "Retracted" in github.comments[0]["body"]
    assert len(github.calls) == 2
    github.fail = None
    restarted = DeliveryStore.reopen(tmp_path / "amendment.sqlite")
    try:
        result = (await FindingPublisher(restarted, github, 123).drain())[0]
        assert result["verdict_id"] == replacement["id"] and result["status"] == "head_changed"
        assert result["remote_id"] == original["remote_id"]
        assert result["last_delivered_body"] == github.comments[0]["body"]
        assert len(github.calls) == 2
        assert not restarted.approved_baseline(ident)["published"]
    finally:
        restarted.close()


async def test_withheld_draft_does_not_promote_superseded_unissued_approval(amendment):
    db, source = amendment
    finding = db.create_finding({"body": "Input 1 returns 100 ms."}, [source], "lead")
    ident = finding["id"]
    approved = approve(db, verify(db, finding, source), source)
    assert db.get_outbox(ident)["status"] == "intended"
    proposal = db.update_finding(ident, {"body": "Every duration fails."}, [source], "amend wording")
    task = verify(db, proposal, source)
    db.record_verdict(
        task, "reject", [source], reason="Zero is correct.", prior_approval_review=retain(approved, source)
    )
    baseline = db.approved_baseline(ident)
    assert baseline["verdict_id"] == approved["id"] and not baseline["published"]
    assert db.get_outbox(ident) is None
    github = Github()
    assert await FindingPublisher(db, github, 123).drain() == []
    assert github.calls == []


async def test_generalization_has_its_own_review_and_valid_prior_cannot_be_replaced_implicitly(amendment):
    db, source = amendment
    old = "Calling convert(1) returns 100. One second is 1000 ms, so the converted duration is ten times too short."
    code = "```python\ndef convert(seconds):\n    return seconds * 100\n```\n\n"
    wider = (
        "Calling `convert(1)` returns `100`. One second is 1000 ms, so every converted duration is ten times too short."
        "\n\nThe multiplier changed.\n\n" + code + "Callers using the output may understate their durations."
    )
    finding = db.create_finding({"body": old}, [source], "lead")
    ident = finding["id"]
    initial = approve(db, verify(db, finding, source), source)
    github = Github()
    publisher = FindingPublisher(db, github, 123)
    delivered = await publisher.publish(ident)
    proposal = db.update_finding(ident, {"body": wider}, [source], "Add excerpts and consequences.")
    task = verify(db, proposal, source)
    changes = db.verification_amendment(task)["changes"]
    assert len(changes) == 5
    assert "".join(change["before"] for change in changes) == old
    assert "".join(change["after"] for change in changes) == wider
    assert changes[1]["wording"] == {"before": "the", "after": "every"}
    assert changes[3]["before"] == "" and changes[3]["after"] == code
    coverage = reviews(db, task, source)
    with pytest.raises(ValueError, match="every frozen text change"):
        approve(db, task, source, coverage[:1])
    with pytest.raises(ValueError, match="independent replace disposition"):
        approve(db, task, source, coverage)
    missing = replace(initial, source, "every converted duration", "The old text does not discuss zero.")
    with pytest.raises(ValueError, match="exact excerpt"):
        approve(db, task, source, coverage, prior_review=missing)
    unknown = replace(initial, "other-source", "the converted duration", "The old text does not discuss zero.")
    with pytest.raises(ValueError, match="delivered evidence"):
        approve(db, task, source, coverage, prior_review=unknown)
    db.record_verdict(
        task, "reject", [source], reason="Zero stays zero.", prior_approval_review=retain(initial, source)
    )
    assert await publisher.publish(ident) == delivered
    assert len(github.calls) == 1


def test_bounded_middle_diff_still_returns_exact_units_for_insertions_and_deletions(monkeypatch):
    monkeypatch.setattr(delivery_store, "_MAX_DIFF_COMPARISONS", 1)
    common = "Common header\n"
    tail = "Common footer\n"
    shorter, longer = "Old example\n", "New example\nNew limitation\n"
    # The large-region fallback preserves both original and proposed units even without interior matching.
    for before, after in ((shorter, longer), (longer, shorter)):
        changes = delivery_store._public_text_changes(
            common + after + tail, {"previous_candidate": {"text": common + before + tail}}
        )
        assert "".join(change["before"] for change in changes) == before
        assert "".join(change["after"] for change in changes) == after
        assert len(changes) == 2
