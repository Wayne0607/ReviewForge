"""Run only the authored examples, independently from the reviewer under test."""

import subprocess
import sys

import pytest

from scripts.thesis_handoff import fixture, method_fixture


@pytest.mark.parametrize(
    "number,expression,expected,error",
    [
        (0, "stop_count(Directory({}), 'lake')", "0", "TypeError"),
        (1, "stock(Warehouse())", "0", "TypeError"),
        (3, "span(Planner())", "3", "ValueError"),
        (5, "caption(Catalog())", "news", "KeyError"),
    ],
)
def test_execution_oracle(number, expression, expected, error, tmp_path):
    if number:
        before, after = method_fixture(number), method_fixture(number + 1)
        assert before["file_diffs"] == after["file_diffs"]
    else:
        before, after = fixture(False), fixture(True)
    assert before["input_sha256"] != after["input_sha256"]
    for item in [before, after]:
        for path, source in item["sources"].items():
            (tmp_path / path).write_text(source, encoding="utf8")
        result = subprocess.run(
            [sys.executable, "-S", "-B", "-c", f"from change import *; print({expression})"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if item is before:
            assert result.returncode and result.stderr.splitlines()[-1].startswith(error + ":")
        else:
            assert not result.returncode and result.stdout.strip() == expected
