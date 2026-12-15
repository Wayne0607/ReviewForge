"""Historical judge score audit uses paired PR rows, never candidate-level resampling."""

import pytest

from scripts.audit_reference_matches import audit


def test_pairs_and_detects_stale_reference_text():
    reference = {"comment": "example", "category": "bug", "severity": "High"}
    items = [{"golden_url": "pr", "golden_comments": [reference]}]
    hit = {"golden_index": 0, "candidate_index": 0, "golden_comment": "example"}
    good = dict(tp=1, fp=0, fn=0, total_candidates=1, true_positives=[hit])
    empty = dict(tp=0, fp=0, fn=1, total_candidates=0, true_positives=[])
    scores = {"public173|pr": {"a": good, "b": empty}}
    result = audit(items, scores, "a", "b")
    assert result["paired_pr_bootstrap_95_pp"] == [100, 100]
    assert result["severity"]["High"] == {"a": 1, "b": 0, "total": 1}
    reference["comment"] = "edited"
    with pytest.raises(ValueError, match="mismatch"):
        audit(items, scores, "a", "b")
    with pytest.raises(ValueError, match="one-to-one"):
        good["true_positives"].append(hit)
        audit(items, scores, "a", "b")
