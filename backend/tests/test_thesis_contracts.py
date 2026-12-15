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
