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
