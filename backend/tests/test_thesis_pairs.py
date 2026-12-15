"""Behavioral fixtures are controlled development cases, not blind PRs."""

from collections import Counter
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage

from reviewforge.core.specs import build_registry
from reviewforge.core.state import StateStore
from reviewforge.engine.context_engine import ContextEngine
from reviewforge.engine.detectors.unified_diff import iter_added_lines
from reviewforge.engine.planner import Planner, _looks_like_cross_pr_wrapper
from reviewforge.eval.live_benchmark import score_live_benchmark
from scripts.audit_related_source import CacheGateway
from scripts.thesis_pairs import PAIRS, build, digest


@pytest.fixture(scope="module")
def prepared():
    return build()


def test_behavioral_probes_and_scoring_inputs_are_separate(prepared):
    inputs, manifest = prepared
    assert Counter(p.group for p in PAIRS) == dict(
        boundary=4, exception=4, concurrency=4, cross_file=4, **{"return": 4}
    )
    assert len(inputs["prs"]) == 40 and len({p.name for p in PAIRS}) == 20
    assert len({case["input_sha256"] for case in inputs["prs"]}) == 40
    for item, answer in zip(inputs["prs"], manifest["prs"], strict=True):
        assert set(item) == {"pr_number", "sources", "file_diffs", "input_sha256"}
        assert item["pr_number"] == answer["pr_number"]
        assert (
            item["input_sha256"]
            == answer["input_sha256"]
            == digest(dict(sources=item["sources"], file_diffs=item["file_diffs"]))
        )
        added = dict(iter_added_lines(item["file_diffs"]["change.py"]))
        assert list(added.values()) == item["sources"]["change.py"].splitlines()
        assert "clean" not in answer
        assert (answer["expected"] == answer["result"]) == answer["repaired"]
        if answer["repaired"]:
            assert not answer["issues"]
        else:
            assert answer["issues"][0]["line"] in added


def test_scorer_tracks_misses_and_duplicates_without_declaring_controls_clean(prepared):
    _, manifest = prepared
    findings = [dict(pr_number=p["pr_number"], **issue) for p in manifest["prs"] for issue in p["issues"]]
    assert score_live_benchmark(manifest, [])["false_negatives"] == 20
    duplicate = score_live_benchmark(manifest, [*findings, findings[0]], line_tolerance=0)
    assert duplicate["true_positives"] == 20 and duplicate["false_positives"] == 1
    assert duplicate["clean_changed_lines"] == 0


async def test_all_controlled_variants_reach_correctness_even_with_empty_planner(prepared):
    inputs, _ = prepared
    missing = []
    model = Mock()
    model.ainvoke = AsyncMock(return_value=AIMessage(content='{"tasks":[]}'))
    planner = Planner(model, build_registry())
    for item in inputs["prs"]:
        patch = item["file_diffs"]["change.py"]
        lines = len(item["sources"]["change.py"].splitlines())
        state = StateStore(
            repo="test/controlled",
            pr_number=item["pr_number"],
            head_sha=item["input_sha256"],
            files_changed=["change.py"],
            diff_summary=f"--- change.py (+{lines} -0)\n{patch}",
            file_diffs=item["file_diffs"],
        )
        await ContextEngine(CacheGateway(item["sources"])).build(state)
        tasks = await planner.plan(state)
        if not any(t.reviewer == "correctness_reviewer" and "change.py" in t.files for t in tasks):
            missing.append(item["pr_number"])
    assert not missing


@pytest.mark.parametrize(
    "body",
    [
        "    return convert(value) + 1",
        "    return convert(transform(value))",
        "    if value:\n        return convert(value)",
        "    cache.clear()\n    return convert(value)",
        "    return other(value)",
        "    return convert(value) if value else 0",
    ],
)
def test_import_does_not_hide_behavior(body):
    source = "from lib import convert\ndef compute(value):\n" + body
    assert not _looks_like_cross_pr_wrapper(["compute.py"], "+" + source.replace("\n", "\n+"))


def test_simple_forwarder_and_import_only_preserve_skip():
    assert _looks_like_cross_pr_wrapper(["compute.py"], "+from lib import convert")
    assert _looks_like_cross_pr_wrapper(
        ["compute.py"], "+from lib import convert as f\n+def compute(value):\n+    return f(value)"
    )
