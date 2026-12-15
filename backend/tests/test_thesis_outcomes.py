"""Regression checks for the offline retry audit and the isolated gate experiment."""

import pytest

from scripts.audit_retry_outcomes import trace
from scripts.run_thesis_gate import prepare


def archive():
    cell = dict(_event="v3.coverage.cell_reviewed", dimension="performance", unit_id="u", unit_specific_findings=0)
    events = [
        dict(cell, findings=0),
        dict(cell, findings=1),
        dict(_event="reviewer.finding_proposed", finding_id="b", raw={"message": "other location"}),
        dict(_event="finding.pipeline_snapshot", phase="verifier", findings=[{"finding_id": "a"}, {"finding_id": "b"}]),
        dict(_event="root_cause_cluster.completed", absorbed_to_representative={"b": "a"}),
    ]
    findings = [dict(id="a", status="reported", message="original"), dict(id="b", status="false_positive")]
    replies = [("1", "performance", False, ""), ("2", "performance", True, "other location")]
    comments = [dict(body="original")]
    score = dict(
        total_candidates=1, tp=1, true_positives=[dict(candidate_index=0, golden_index=0, matched_candidate="original")]
    )
    return events, findings, replies, comments, score


def test_out_of_unit_absorption_does_not_take_credit_for_direct_publication():
    (row,) = trace(*archive())
    assert row["unit_findings"] == 0
    assert row["finding_id"] == "b" and row["representative"] == "a"
    assert row["comment_index"] == row["reference_index"] == 0


@pytest.mark.parametrize("problem", ["order", "duplicate", "score", "cycle"])
def test_retry_trace_rejects_unreliable_attribution(problem):
    events, findings, replies, comments, score = archive()
    if problem == "order":
        findings.reverse()
    elif problem == "duplicate":
        replies.append(("3", "performance", True, "other location"))
    elif problem == "score":
        comments[0]["body"] = "changed"
    else:
        events[-1]["absorbed_to_representative"]["a"] = "b"
    with pytest.raises(ValueError):
        list(trace(events, findings, replies, comments, score))


@pytest.mark.parametrize("variant", [0, 1])
async def test_gate_fixture_has_same_claim_and_snapshot_across_navigation_arms(variant):
    _, base, claim, body = await prepare(variant, False)
    _, routed, same, other = await prepare(variant, True)
    assert base.head_sha == routed.head_sha and base.file_diffs == routed.file_diffs
    assert claim.message == same.message and body == other
    assert not base.related_source and body in routed.related_source[0]["definition"]["text"]
