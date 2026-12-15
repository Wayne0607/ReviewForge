from unittest.mock import Mock

import pytest

from reviewforge.core.specs import build_registry
from reviewforge.engine.reviewers import CorrectnessReviewer


@pytest.fixture
def reviewer():
    return CorrectnessReviewer(Mock(), build_registry(), Mock())


def test_complete_single_quoted_candidate_preserves_text_and_stays_unverified(reviewer):
    message = 'A customer\'s "total" is rounded twice in C:\\temp'
    item = dict(file="pay.py", line=8, message=message, category="rounding", confidence=0.45)
    findings, valid = reviewer._parse_findings_result(repr({"findings": [item]}))
    assert valid and len(findings) == 1
    assert findings[0].message == message
    assert findings[0].status == "candidate" and not findings[0].verified_by
    assert findings[0].confidence == 0.45


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{'findings': []}",
        '{\'findings\': [{"file": "a.py", "message": "x"}]} trailing text',
        "{'findings': [{'file': 'a.py', 'message': 'cut off'",
        "{'findings': [{'file': 'a.py', 'message': 'x', 'line': 1+2}]}",
        "{'findings': [{'file': 'a.py', 'message': 'x', 'message': 'y'}]}",
        "{'findings': [{'file': 'a.py', 'message': 'x', 'confidence': 2}]}",
        "{'findings': [{'file': 'a.py', 'message': 'x'}]} trailing prose",
        "{'findings': [{'file': 'a.py', 'message': 'x'}], 'other': 1}",
        "{'findings': [{'file': 'a.py', 'message': 'left' 'right'}]}",
        "{'findings': [{'file': 'a.py', 'message': 'x', 'line': 0x12}]}",
    ],
)
def test_quote_recovery_does_not_authorize_incomplete_or_ambiguous_replies(reviewer, content):
    assert reviewer._parse_findings_result(content) == ([], False)
