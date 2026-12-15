"""Regression cases for bounded PR evidence, independent of benchmark references."""

from unittest.mock import AsyncMock

from langchain_core.messages import AIMessage

from reviewforge.core.specs import build_registry
from reviewforge.core.state import StateStore
from reviewforge.engine.planner import Planner
from reviewforge.engine.prompt import _bounded_diff_sections, _bounded_text, build_planner_prompt
from scripts.audit_diff_visibility import measure


def _patch(name, count):
    return f"@@ -0,0 +1,{count} @@\n" + "\n".join(f"+{name}_{i:04d} = calculate_total()" for i in range(count))


async def test_real_planner_keeps_small_middle_file_and_marks_gaps():
    llm = AsyncMock()
    llm.ainvoke.return_value = AIMessage(content='{"tasks":[]}')
    diffs = {"first.py": _patch("first", 800), "middle.py": _patch("middle", 2), "last.py": _patch("last", 800)}
    summary = "\n".join(f"--- {path} (+{patch.count(chr(10))} -0)\n{patch}" for path, patch in diffs.items())
    state = StateStore(repo="org/repo", pr_number=1, files_changed=list(diffs), file_diffs=diffs, diff_summary=summary)
    await Planner(llm, build_registry()).plan(state)
    body = (
        llm.ainvoke.call_args.args[0][1]
        .content.split("## Diff 摘要", 1)[1]
        .split("<<UNTRUSTED_DIFF>>\n", 1)[1]
        .split("\n<<END_UNTRUSTED_DIFF>>")[0]
    )
    assert len(body) <= 24000
    assert "--- middle.py (+2 -0)\n" + diffs["middle.py"] in body
    assert body.count("diff truncated to prompt budget") == 2
    assert state.diff_summary == summary and state.file_diffs == diffs


def test_reviewer_whole_middle_hunk_and_unbroken_source_lines():
    middle = "@@ -11 +11 @@\n-old\n+new"
    patch = "\n".join(["@@ -1 +1 @@", "-start", "+" + "a" * 500, middle, "@@ -20 +20 @@", "-end", "+" + "z" * 500])
    text = _bounded_diff_sections(["a.py"], {"a.py": patch}, 210)
    assert middle in text and len(text) <= 210
    assert "aaaa" not in text and "zzzz" not in text
    assert "truncated" in text


def test_deletion_and_trailing_line_survive_with_original_anchors():
    patch = "@@ -1,2 +0,0 @@\n-remove\n-more\n" + _patch("长标题", 50)
    text = _bounded_diff_sections(["a.py"], {"a.py": patch}, 360)
    assert "@@ -1,2 +0,0 @@\n-remove\n-more\n" in text
    assert "+长标题_0049 = calculate_total()" in text
    assert all(line in patch.split("\n") for line in text.split("\n") if line.startswith(("+", "-", "@@")))


def test_missing_or_inconsistent_planner_input_preserves_custom_summary():
    summary = "--- special.py (+1 -0)\n" + _patch("original", 2000)
    ctx = dict(registry=build_registry(), files_changed=["special.py"], diff_summary=summary)
    for diffs in [None, {}, {"special.py": "+unrelated"}]:
        prompt = build_planner_prompt(dict(ctx, diffs=diffs))[1]["content"]
        assert _bounded_text(summary, 24000) in prompt and "+unrelated" not in prompt


def test_zero_and_tiny_budgets_never_overflow():
    patch = _patch("hello", 5)
    for limit in range(175):
        assert len(_bounded_text(patch, limit)) <= limit
        assert len(_bounded_diff_sections(["a", "b"], {"a": patch, "b": patch}, limit)) <= limit


def test_small_patches_are_byte_identical_and_missing_patch_is_not_a_hunk():
    diffs = {"a.py": _patch("x", 2), "b.py": ""}
    full = "".join(f"### {path}\n{patch}\n\n" for path, patch in diffs.items())
    assert _bounded_diff_sections(list(diffs), diffs, len(full)) == full
    for role in ["planner", "reviewer"]:
        result = measure([{"filename": path, "patch": patch} for path, patch in diffs.items()], role)
        assert result["headers"] == 2 and result["files_with_full_hunk"] == result["hunks"] == result["full_hunks"] == 1


def test_rebalance_recovers_complete_patch_instead_of_three_incomplete_previews():
    diffs = {f"{i}.py": _patch(str(i), 10) for i in range(3)}
    budget = 3 * (len(diffs["0.py"]) - 25)
    body = _bounded_diff_sections(list(diffs), diffs, budget)
    assert len(body) <= budget
    assert all(f"### {path}\n" in body for path in diffs)
    assert any(patch in body for patch in diffs.values())
    assert body == _bounded_diff_sections(list(diffs), diffs, budget)


def test_extreme_paths_do_not_leave_a_false_partial_header():
    long_path = "long" * 200
    body = _bounded_diff_sections([long_path, "short"], {long_path: _patch("a", 1), "short": _patch("b", 1)}, 70)
    assert "### long" not in body and "### short" in body
    assert "truncated" in body and len(body) <= 70


def test_reallocate_one_extra_hunk_to_cover_a_single_hunk_file():
    short = "@@ -1 +1 @@\n-was\n+now"
    long = "@@ -30,2 +30,2 @@\n " + "x" * 180 + "\n-old\n+added"
    single = _patch("other", 15)
    diffs = {"many.py": short + "\n" + long, "one.py": single}
    full = "".join(f"### {path}\n{patch}\n\n" for path, patch in diffs.items())
    result = _bounded_diff_sections(list(diffs), diffs, len(full) - 75)
    assert len(result) <= len(full) - 75
    assert single in result and short in result
    assert long not in result and "[... 1 unchanged ...]" in result
    assert "-old\n+added" in result


def test_donor_keeps_all_complete_hunks_when_only_its_partial_preview_is_needed():
    first = "@@ -1 +1 @@\n-old\n+new"
    second = "@@ -10 +10 @@\n-two\n+second"
    extra = "@@ -50,2 +50,2 @@\n " + "z" * 100 + "\n-z\n+" + "x" * 500
    diffs = {"a": "\n".join([first, second, extra]), "b": _patch("b", 10)}
    budget = 2 * (len(diffs["b"]) - 30) + len("### a\n\n\n### b\n\n\n")
    result = _bounded_diff_sections(list(diffs), diffs, budget)
    assert first in result and second in result and diffs["b"] in result
    assert len(result) <= budget


def test_donor_never_loses_only_hunk_or_two_complete_hunks():
    first = "@@ -1 +1 @@\n-a\n+" + "a" * 100
    second = "@@ -20 +20 @@\n-b\n+" + "b" * 100
    diffs = {"a": first + "\n" + second, "b": _patch("b", 30)}
    full = "".join(f"### {path}\n{patch}\n\n" for path, patch in diffs.items())
    # Even a small deficit cannot justify dropping a changed line.
    result = _bounded_diff_sections(list(diffs), diffs, len(full) - 50)
    assert diffs["a"] in result and diffs["b"] not in result
    assert len(result) <= len(full) - 50
