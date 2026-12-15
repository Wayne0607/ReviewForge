"""Exercise only the fixed, locally authored sources, outside the review pipeline."""

import subprocess
import sys

import pytest

from scripts.thesis_contracts import snapshot


@pytest.mark.parametrize(
    "number,expr,expected,error",
    [
        (1, "receipt([])", "0", "TypeError"),
        (3, "display('red')", "red", "KeyError"),
        (5, "width(1)", "2", "ValueError"),
        (7, "heading('cap')", "CAP", "AttributeError"),
        (9, "payable([10])", "15", "TypeError"),
    ],
)
def test_pair(number, expr, expected, error, tmp_path):
    a, b = snapshot(number), snapshot(number + 1)
    assert a["file_diffs"] == b["file_diffs"] and a["input_sha256"] != b["input_sha256"]
    assert sum(src != b["sources"][path] for path, src in a["sources"].items()) == 1
    for sample in [a, b]:
        for path, source in sample["sources"].items():
            (tmp_path / path).write_text(source, encoding="utf-8")
        check = subprocess.run(
            [sys.executable, "-B", "-S", "-c", f"from change import *; print({expr})"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if sample is a:
            assert check.returncode and check.stderr.splitlines()[-1].startswith(error + ":")
        else:
            assert check.returncode == 0 and check.stdout.strip() == expected


@pytest.mark.parametrize("number", range(1, 9))
async def test_forwarded_contract_in_current_review_context(number):
    from unittest.mock import Mock

    from reviewforge.core.change_manifest import populate_file_changes
    from reviewforge.core.specs import build_registry
    from reviewforge.core.state import Finding, StateStore
    from reviewforge.engine.calibrator import CalibrationContext
    from reviewforge.engine.context_engine import ContextEngine
    from reviewforge.engine.escalation import PublicationGateReviewer
    from reviewforge.tools.gateway import ToolGateway
    from scripts.run_thesis_go import FixtureGitHub

    item = snapshot(number)
    github = FixtureGitHub(item)
    gateway = ToolGateway(build_registry(), github, pipeline_mode="legacy")
    state = StateStore(
        repo="demo/fixtures",
        pr_number=1,
        head_sha=item["input_sha256"],
        files_changed=list(item["file_diffs"]),
        file_diffs=item["file_diffs"],
    )
    populate_file_changes(state, github.files)
    await ContextEngine(gateway).build(state)
    link = next(x for x in state.related_source if x["call"]["path"] == "change.py")
    endpoint = list(item["sources"])[-1]
    assert link["forwarded"]["definition"]["text"] == item["sources"][endpoint].rstrip()
    finding = Finding(file="change.py", line=3, reviewer="correctness_reviewer", category="bug", message="claim")
    assert endpoint in CalibrationContext.from_state(state).render([finding])
    gate = PublicationGateReviewer(Mock(), gateway)
    assert endpoint in gate._build_prompt(finding, state)[1].content
    state.head_sha = "other"
    assert endpoint not in gate._build_prompt(finding, state)[1].content


@pytest.mark.parametrize(
    "case",
    [
        "reassigned",
        "wildcard",
        "ambiguous",
        "partial",
        "shadowed",
        "conditional",
        "loop",
        "decorator",
        "read_error",
        "oversize",
        "full_budget",
        "no_head",
        "wrapped_rebound",
    ],
)
async def test_optional_dependency_rejects_unreliable_edges(case):
    from reviewforge.core.state import StateStore
    from reviewforge.engine.context_engine import ContextEngine

    item = snapshot(1)
    sources = item["sources"]
    if case == "reassigned":
        sources["tariff.py"] += "quote = other\n"
    if case == "wildcard":
        sources["tariff.py"] += "from other import *\n"
    if case == "wrapped_rebound":
        sources["rates.py"] += "estimate = other\n"
    if case == "decorator":
        sources["tariff.py"] = "@alter\n" + sources["tariff.py"]
    if case == "conditional":
        sources["rates.py"] = sources["rates.py"].replace("return quote(items)", "return quote(items) if items else 0")
    if case == "shadowed":
        sources["rates.py"] = sources["rates.py"].replace("estimate(items)", "estimate(items, quote)")
    if case == "loop":
        sources["rates.py"] = sources["rates.py"].replace(
            "from tariff import quote", "from change import receipt as quote"
        )
    if case == "oversize":
        sources["tariff.py"] = sources["tariff.py"].replace("return ", "# " + "x" * 800 + "\n    return ")

    class Gateway:
        def __init__(self):
            self.searches = []
            self.reads = []

        async def ensure_file_diffs(self, state):
            pass

        async def invoke(self, name, args, state):
            if name == "read_file":
                path = args["file_path"]
                self.reads.append(path)
                if path == "tariff.py" and case == "read_error":
                    raise OSError("unavailable")
                return sources.get(path, "")
            symbol = args["pattern"]
            self.searches.append(symbol)
            if symbol == "estimate":
                return "- rates.py:2" + ("\n- a.py:1\n- b.py:1\n- c.py:1" if case == "full_budget" else "")
            if symbol == "quote":
                prefix = "[search scope: snapshot_complete=false]\n" if case == "partial" else ""
                return prefix + "- tariff.py:1" + ("\n- app/tariff.py:1" if case == "ambiguous" else "")
            return ""

    gw = Gateway()
    state = StateStore(
        repo="example/project",
        pr_number=1,
        head_sha="" if case == "no_head" else "rev",
        files_changed=["change.py"],
        file_diffs=item["file_diffs"],
    )
    await ContextEngine(gw).build(state)
    assert len(gw.searches) <= 4 and len(gw.reads) <= 5
    if case != "no_head":
        assert state.related_source and state.related_source[0]["definition"]["path"] == "rates.py"
    assert not any("forwarded" in link for link in state.related_source)


def test_excessive_forwarded_excerpt_does_not_displace_another_direct_link():
    from reviewforge.engine.related_source import select_links

    first = dict(head="rev", anchors=["one"], partial_definition=False, definition={"text": "a" * 500})
    second = dict(head="rev", anchors=["two"], partial_definition=False, definition={"text": "b" * 500})
    richer = {**first, "forwarded": {"definition": {"text": "c" * 600}}}
    assert select_links([richer, second], ["one", "two"], "rev") == [first, second]
    assert select_links([richer], ["one"], "rev") == [richer]
