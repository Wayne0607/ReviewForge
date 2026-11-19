import hashlib

import pytest

from reviewforge.review_delivery.contracts import INHERITED_PREMISE_PUBLIC_TEXT_CONTRACT, Binding
from reviewforge.review_delivery.publication import FindingPublisher
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_amendment_store import replace, retain, reviews, verify
from tests.test_review_delivery_publication import BASE, HEAD, Github

BROADER = "An upgrade always fails with a legacy plugin."
CONDITIONAL = "If a loaded plugin lacks `order()` and the list is sorted, startup fails."
POLICY = b"The supported upgrade keeps plugins compiled against the previous API on the classpath."


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "premises.sqlite"
    binding = Binding(
        "run", "owner/repo", 3, BASE, HEAD, {}, {"verdict_text_contract": INHERITED_PREMISE_PUBLIC_TEXT_CONTRACT}
    )
    store = DeliveryStore(path, binding)
    store.create_session("lead", "lead")
    code = original(store, "Loader.java", b"plugins.sort(comparing(Plugin::order));", kind="source")
    yield store, path, code
    store.close()


def original(store, path, content, kind="documentation"):
    return store.put_source("original", "head", content, {"kind": kind, "path": path, "revision": HEAD})["id"]


def gap(store, task, code, fact="The supported upgrade retains plugins compiled against the old API."):
    return store.record_verdict(
        task,
        "needs_evidence",
        [code],
        missing_fact=fact,
        recovery_condition="Find an applicable pinned upgrade policy.",
    )


def draft(store, finding, text, code):
    return store.update_finding(finding["id"], {"title": "Startup failure", "body": text}, [code], "same startup path")


def accept(store, task, code, premise_reviews=None, policy=None, prior_review=None, *, cite=()):
    sources = [code, *cite, *([policy] if policy else [])]
    return store.record_verdict(
        task,
        "accept",
        sources,
        reason="The exact proposed wording was independently checked.",
        approved_text=store.verification_public_text(task),
        approval_basis={
            "reachable_trigger": "The sort invokes `order()` on loaded plugins.",
            "limiting_case": "Plugins with compatible `order()` implementations satisfy the call.",
            "compatibility": "The claim is scoped to the stated loading conditions.",
            "trigger_source_ids": sources,
            "limiting_source_ids": [code],
        },
        change_reviews=reviews(store, task, code),
        prior_approval_review=prior_review,
        premise_reviews=premise_reviews,
    )


def proves(missing, source, excerpt=POLICY.decode()):
    return {
        "premise_id": missing["id"],
        "disposition": "supported",
        "reason": "The pinned policy applies to this upgrade and explicitly allows the old binaries to remain.",
        "source_id": source,
        "source_excerpt": excerpt,
    }


def removes(store, task, missing, code):
    return {
        "premise_id": missing["id"],
        "disposition": "dependency_removed",
        "reason": "The headline and the conditional body avoid claiming an upgrade leaves old plugins loaded.",
        "affected_text": BROADER,
        "unit_reviews": [
            {
                "unit_id": unit["unit_id"],
                "disposition": "conditional" if unit["text"].startswith("If") else "independent",
                "reason": "The title gives the effect. The code proves the trigger under the stated conditions.",
                "source_ids": [code],
            }
            for unit in store.verification_amendment(task)["candidate_units"]
        ],
    }


async def test_gap_crosses_intervening_revise_restart_and_conditional_approval(ledger):
    store, path, code = ledger
    finding = store.create_finding({"body": BROADER}, [code], "lead")
    initial = gap(store, verify(store, finding, code), code)

    intermediate = draft(store, finding, "Every old plugin implements only `name()`.", code)
    task = verify(store, intermediate, code)
    revised = store.record_verdict(
        task,
        "revise",
        [code],
        revision_request={
            "affected_text": "only `name()`",
            "counterexample": "A plugin can implement optional methods.",
            "revision_direction": "Name the actual missing method as a condition.",
            "narrower_defect": CONDITIONAL,
            "narrower_source_ids": [code],
        },
    )
    exact = draft(store, finding, CONDITIONAL, code)
    task = verify(store, exact, code)
    context = store.verification_amendment(task)
    assert context["previous_candidate"]["verdict"]["id"] == revised["id"]
    assert [item["premise_id"] for item in context["inherited_premises"]] == [initial["id"]]
    assert context["inherited_premises"][0]["prior_text"] == BROADER
    assert "".join(unit["text"] for unit in context["candidate_units"]) == store.verification_public_text(task)

    resumed = DeliveryStore.reopen(path)
    try:
        assert resumed.verification_amendment(task) == context
        plan = removes(resumed, task, initial, code)
        with pytest.raises(ValueError, match="every frozen inherited premise"):
            accept(resumed, task, code)
        with pytest.raises(ValueError, match="every frozen candidate text unit"):
            accept(resumed, task, code, [plan | {"unit_reviews": plan["unit_reviews"][1:]}])
        with pytest.raises(ValueError, match="every frozen inherited premise"):
            accept(resumed, task, code, [plan | {"premise_id": "invented"}])
        with pytest.raises(ValueError, match="pinned original"):
            empty = [unit | {"source_ids": []} for unit in plan["unit_reviews"]]
            accept(resumed, task, code, [plan | {"unit_reviews": empty}])
        assert resumed.get_finding(finding["id"]) == exact
        assert resumed.get_outbox(finding["id"]) is None
        approved = accept(resumed, task, code, [plan])
        assert accept(resumed, task, code, [plan]) == approved
        assert resumed.get_verdict(approved["id"])["premise_reviews"] == [plan]
        github = Github()
        published = await FindingPublisher(resumed, github, 123).publish(finding["id"])

        widened = draft(resumed, finding, f"{BROADER} {CONDITIONAL}", code)
        later = verify(resumed, widened, code)
        frozen = resumed.verification_amendment(later)
        assert frozen["inherited_premises"] == context["inherited_premises"]
        replacement = replace(approved, code, CONDITIONAL, "Reconsider the scope of the old finding.")
        broad_plan = removes(resumed, later, initial, code)
        reviews_without_broad_claim = [
            unit for unit, text in zip(broad_plan["unit_reviews"], frozen["candidate_units"]) if text["text"] != BROADER
        ]
        with pytest.raises(ValueError, match="every frozen candidate text unit"):
            accept(
                resumed,
                later,
                code,
                [broad_plan | {"unit_reviews": reviews_without_broad_claim}],
                prior_review=replacement,
            )
        resumed.record_verdict(
            later,
            "reject",
            [code],
            reason="The new text assumes a supported upgrade.",
            prior_approval_review=retain(approved, code),
        )
        assert resumed.get_outbox(finding["id"]) == published
        assert len(github.calls) == 1
        assert resumed.inherited_premises(finding["id"]) == context["inherited_premises"]
    finally:
        resumed.close()


def test_authoritative_support_requires_delivered_exact_and_materially_new_evidence(ledger):
    store, _, code = ledger
    loader_only = b"The loader discovers plugins by scanning the current classpath."
    prior_material = original(store, "loader.md", loader_only)
    finding = store.create_finding({"body": BROADER}, [code], "lead")
    task = verify(store, finding, code)
    store.record_delivery(store.get_verification(task)["session_id"], [prior_material])
    missing = gap(store, task, code)
    newer = draft(store, finding, "A supported upgrade fails with a legacy plugin.", code)
    task = verify(store, newer, code)
    session = store.get_verification(task)["session_id"]
    alias = original(store, "loader-copy.md", loader_only)
    repackaged = original(store, "loader-and-logging.md", loader_only + b" Logging is configured on boot.")
    policy = original(store, "policy.md", POLICY)
    missing_excerpt = proves(missing, policy, "Unsupported quote")
    with pytest.raises(ValueError, match="source not delivered"):
        accept(store, task, code, [proves(missing, policy)], policy)
    store.record_delivery(session, [alias, repackaged, policy])
    for recycled in (alias, repackaged):
        with pytest.raises(ValueError, match="materially new evidence"):
            accept(store, task, code, [proves(missing, recycled, loader_only.decode())], recycled)
    with pytest.raises(ValueError, match="exact excerpt from the cited original"):
        accept(store, task, code, [missing_excerpt], policy)
    with pytest.raises(ValueError, match="original independently delivered and cited"):
        accept(store, task, code, [proves(missing, policy)])
    assert store.get_outbox(finding["id"]) is None
    approved = accept(store, task, code, [proves(missing, policy)], policy)
    assert approved["premise_reviews"] == [proves(missing, policy)]
    assert store.inherited_premises(finding["id"]) == []

    revised = draft(store, finding, "A supported upgrade fails when a legacy plugin is sorted.", code)
    later = verify(store, revised, code)
    invalidated = store.record_verdict(
        later,
        "reject",
        [code],
        reason="A supporting example was wrong.",
        prior_approval_review={
            "verdict_id": approved["id"],
            "disposition": "invalidate",
            "affected_text": "fails with a legacy plugin",
            "reason": "A compatible legacy plugin can supply the method.",
            "source_ids": [code],
        },
    )
    reopened = store.inherited_premises(finding["id"])
    assert [item["premise_id"] for item in reopened] == [missing["id"]]
    assert reopened[0]["invalidated_support"][0]["invalidation_verdict_id"] == invalidated["id"]
    assert reopened[0]["invalidated_support"][0]["source_id"] == policy

    fixed = draft(store, finding, "A supported upgrade can fail when a legacy plugin lacks `order()`.", code)
    task = verify(store, fixed, code)
    store.record_delivery(store.get_verification(task)["session_id"], [policy])
    restored = accept(store, task, code, [proves(missing, policy)], policy)
    assert restored["premise_reviews"] == [proves(missing, policy)]
    assert store.inherited_premises(finding["id"]) == []


def test_same_revision_recovery_and_cross_finding_supplement_scope(ledger):
    store, _, code = ledger
    finding = store.create_finding({"body": BROADER}, [code], "lead")
    missing = gap(store, verify(store, finding, code), code)
    recovery = store._queue_recovery(
        finding["id"],
        1,
        missing["id"],
        POLICY,
        {
            "source_url": "https://example.test/upgrade",
            "revision": "v1",
            "sha256": hashlib.sha256(POLICY).hexdigest(),
            "captured_at": "2026-11-19T00:00:00+00:00",
            "historical_head_time": False,
            "capture_method": "operator_supplied",
        },
    )
    supplement = recovery["source_id"]
    store.record_delivery(recovery["session_id"], [code, supplement])
    task = recovery["verification_id"]
    with pytest.raises(ValueError, match="every frozen inherited premise"):
        accept(store, task, code, policy=supplement)
    assert store.get_outbox(finding["id"]) is None

    separate = store.create_finding({"body": "A different plugin is skipped."}, [code], "lead")
    other_session = store.get_verification(verify(store, separate, code))["session_id"]
    with pytest.raises(ValueError, match="unknown source for this session"):
        store.record_delivery(other_session, [supplement])

    # A later revision can independently read the capture, without inheriting any receipt.
    newer = draft(store, finding, "A supported upgrade fails when it loads an incompatible plugin.", code)
    later = verify(store, newer, code)
    later_session = store.get_verification(later)["session_id"]
    assert supplement not in store.delivered_sources(later_session)
    store.record_delivery(later_session, [supplement])
    assert accept(store, later, code, [proves(missing, supplement)], supplement)["finding_revision"] == 2


def test_same_revision_recovery_approved_only_with_each_current_and_historical_gap(ledger):
    store, _, code = ledger
    finding = store.create_finding({"body": BROADER}, [code], "lead")
    first = gap(store, verify(store, finding, code), code)
    second = gap(store, verify(store, finding, code), code, "Is loading old plugins an applicable supported path?")
    policy = original(store, "upgrade-policy.md", POLICY)
    task = verify(store, finding, code)
    store.record_delivery(store.get_verification(task)["session_id"], [policy])
    with pytest.raises(ValueError, match="every frozen inherited premise"):
        accept(store, task, code, [proves(second, policy)], policy)
    plans = [proves(first, policy), proves(second, policy)]
    approved = accept(store, task, code, plans, policy)
    assert approved["finding_revision"] == 1
    assert approved["premise_reviews"] == plans
