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


@pytest.mark.parametrize("number", range(1, 7))
async def test_changed_receiver_selects_method_from_annotated_class(number):
    from scripts.thesis_handoff import prepare

    item = method_fixture(number)
    state, _, _ = await prepare(item)
    (link,) = state.related_source
    assert link["head"] == item["input_sha256"]
    assert link["call"]["start"] == 4
    assert link["definition"] == dict(
        path="service.py", start=10, text="\n".join(item["sources"]["service.py"].splitlines()[-2:])
    )
    assert link["symbol"].split(".")[0] in item["sources"]["change.py"].splitlines()[0]


@pytest.mark.parametrize(
    "variant",
    [
        "shadow",
        "rebound",
        "ambiguous",
        "decorator",
        "nested",
        "inherited",
        "untyped",
        "monkey_patch",
        "wildcard",
        "local_import",
        "overwritten_member",
        "unrelated_change",
        "conditional",
        "unrelated_owner",
        "complex_type",
    ],
)
def test_skip_uncertain_receiver(variant):
    from reviewforge.engine.related_source import IndexedSource, collect_links
    from reviewforge.engine.symbol_extractor import extract_calls, extract_definitions, extract_imports

    sources = method_fixture(1)["sources"]
    caller, service = sources.values()
    caller = {
        "shadow": caller.replace("    return", "    store = alternate\n    return"),
        "rebound": caller.replace("def stock", "Warehouse = alternate\ndef stock"),
        "nested": caller.replace("    return", "    def inner(store):\n        return"),
        "untyped": caller.replace(": Warehouse", ""),
        "local_import": caller.replace("    return", "    from other import store\n    return"),
        "conditional": "if enabled:\n    " + caller,
        "wildcard": "from another import *\n" + caller,
        "complex_type": caller.replace(": Warehouse", ": Warehouse | Archive"),
    }.get(variant, caller)
    service = {
        "decorator": service.replace("    def bins", "    @property\n    def bins"),
        "inherited": service.replace("class Warehouse:", "class Warehouse(Base):"),
        "monkey_patch": service + "Warehouse.bins = other\n",
        "overwritten_member": service + "    bins = other\n",
        "ambiguous": service + "class Warehouse:\n    pass\n",
        "unrelated_owner": service.replace("class Warehouse:", "class Store:"),
    }.get(variant, service)
    index = {}
    for path, text in [("change.py", caller), ("service.py", service)]:
        changed = set() if path == "service.py" else {1} if variant == "unrelated_change" else set(range(1, 12))
        index[path] = IndexedSource(
            text, extract_definitions(text, path), extract_imports(text, path), extract_calls(text, path), changed
        )
    assert not collect_links(index, "head")


async def test_method_navigation_reaches_calibration_and_gate_only_on_matching_head():
    from unittest.mock import Mock

    from reviewforge.core.state import Finding
    from reviewforge.engine.calibrator import CalibrationContext
    from reviewforge.engine.escalation import PublicationGateReviewer
    from scripts.thesis_handoff import prepare

    state, _, gateway = await prepare(method_fixture(3))
    candidate = Finding(file="change.py", line=4, reviewer="correctness_reviewer", message="Unpacking fails")
    assert "Planner.bounds" in CalibrationContext.from_state(state).render([candidate])
    gate = PublicationGateReviewer(Mock(), gateway)
    assert '"path":"service.py","start":10' in gate._build_prompt(candidate, state)[1].content
    state.head_sha = "new"
    assert "service.py" not in gate._build_prompt(candidate, state)[1].content


@pytest.mark.parametrize("annotation", ["Note | None", "None | Note", "Note"])
@pytest.mark.parametrize(
    "decorator,valid",
    [
        ("@record(frozen=True)", True),
        ("@record", True),
        ("@external", False),
        ("@record()\n@external", False),
        ("record = external\n@record", False),
    ],
)
def test_dataclass_navigation_requires_unambiguous_standard_import(annotation, decorator, valid):
    from reviewforge.engine.related_source import IndexedSource, collect_links
    from reviewforge.engine.symbol_extractor import extract_calls, extract_definitions, extract_imports

    sources = {
        "service.py": f"from dataclasses import dataclass as record\n{decorator}\nclass Entry:\n"
        "    value: str\n    def render(self):\n        return self.value\n",
        "change.py": f"from service import Entry as Note\n"
        f"def show(entry: {annotation}):\n    return entry.render() if entry else ''\n",
    }
    index = {
        path: IndexedSource(
            text,
            extract_definitions(text, path),
            extract_imports(text, path),
            extract_calls(text, path),
            {3} if path == "change.py" else set(),
        )
        for path, text in sources.items()
    }
    links = collect_links(index, "current")
    assert [link["symbol"] for link in links] == (["Entry.render"] if valid else [])
