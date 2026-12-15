"""Exercise related excerpts at the actual calibration request boundary."""

import json
import re
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage

from reviewforge.core.events import EventBus
from reviewforge.core.specs import build_registry
from reviewforge.core.state import Finding, ReviewTask, StateStore
from reviewforge.engine.calibrator import CalibrationContext, DynamicCalibrator
from reviewforge.engine.orchestrator import Orchestrator
from reviewforge.engine.planner import Planner
from reviewforge.tools.gateway import ToolGateway
from reviewforge.tools.mock_github import MockGitHubClient


def context(prompt):
    if "<<UNTRUSTED_CONTEXT>>\n" not in prompt:
        return {}
    text = prompt.split("<<UNTRUSTED_CONTEXT>>\n", 1)[1].split("\n<<END_UNTRUSTED_CONTEXT>>", 1)[0]
    assert len(text) <= 3000
    return json.loads(text)


class Recorder:
    def __init__(self):
        self.calls = []

    async def ainvoke(self, messages, **kwargs):
        system, user = (m.content for m in messages)
        ids = re.findall(r"^- \[([^\]]+)\] .+:\d+ \(", user, re.M)
        judge = "最终裁决者" in system
        self.calls.append((judge, ids, user))
        if judge:
            result = [dict(finding_id=i, verdict="false_positive", confidence=0.1, reason="fixture") for i in ids]
        else:
            result = [
                dict(finding_id=i, verdict="false_positive", adjusted_confidence=0.1, challenge="fixture") for i in ids
            ]
        return AIMessage(content=json.dumps(result))


@pytest.mark.parametrize("wrapper", [False, True, "forwarder"])
@pytest.mark.parametrize("body", ["return None if not values else sum(values)", "return sum(values)"])
async def test_orchestrator_delivers_current_contract_to_both_rounds_without_wiki(body, wrapper):
    sources = {
        "cart.py": "from totals import aggregate\ndef checkout(values):\n    return aggregate(values) + 1",
        "totals.py": f"def aggregate(values):\n    {body}",
    }
    # The dependency is outside the PR. Only the caller reaches the local diff.
    if wrapper == "forwarder":
        sources["cart.py"] = "from totals import aggregate\ndef checkout(values) -> int:\n    return aggregate(values)"
    if wrapper:
        patch = "@@ -0,0 +1,3 @@\n+" + sources["cart.py"].replace("\n", "\n+")
    else:
        patch = "@@ -3 +3 @@\n-    return 1\n+    return aggregate(values) + 1"
    state = StateStore(
        repo="demo/cart",
        pr_number=1,
        head_sha="rev",
        files_changed=["cart.py"],
        file_diffs={"cart.py": patch},
        diff_summary=("--- cart.py (+3 -0)\n" if wrapper else "--- cart.py (+1 -1)\n") + patch,
    )
    registry = build_registry()
    gateway = ToolGateway(registry, MockGitHubClient())
    original = gateway.invoke

    async def invoke(name, args, state, **kwargs):
        if name == "read_file":
            return sources[args["file_path"]]
        if name == "search_code":
            return "- totals.py:1" if args["pattern"] == "aggregate" else ""
        return await original(name, args, state, **kwargs)

    gateway.invoke = invoke
    planner, reviewer = Mock(), Mock()
    planner.ainvoke = AsyncMock(
        return_value=AIMessage(
            content=json.dumps({"tasks": [{"reviewer": "correctness_reviewer", "files": ["cart.py"]}]})
        )
    )
    candidate = dict(
        file="cart.py",
        line=3,
        category="bug",
        severity="warning",
        confidence=0.9,
        message="Empty input can return None despite the declared int result."
        if wrapper == "forwarder"
        else "Adding one to the empty input result can raise TypeError.",
        suggestion="Return a numeric default.",
    )
    reviewer.ainvoke = AsyncMock(return_value=AIMessage(content=json.dumps({"findings": [candidate]})))
    capture = Recorder()
    engine = Orchestrator(registry, gateway, EventBus(), planner, reviewer, capture, escalation_enabled=False)
    load = engine._context_engine._load_wiki_context

    async def without_wiki(*args):
        await load(*args)
        return []

    engine._context_engine._load_wiki_context = without_wiki
    await engine.run(state)
    if wrapper == "forwarder":
        planner.ainvoke.assert_not_awaited()
        reviewer.ainvoke.assert_awaited_once()
    assert state.related_source and body in reviewer.ainvoke.call_args.args[0][1].content
    assert [judge for judge, _, _ in capture.calls] == [False, True]
    for _, ids, user in capture.calls:
        assert body not in user.split("<<END_UNTRUSTED_DIFF>>", 1)[0]
        (pair,) = context(user).get("related_source", [])
        assert pair["finding_ids"] == ids and pair["head"] == "rev"
        assert pair["definition"]["text"] == sources["totals.py"]


def link(name, head="rev"):
    return dict(
        head=head,
        anchors=[f"{name}.py", f"{name}_lib.py"],
        symbol=name,
        call=dict(path=f"{name}.py", start=2, text=f"return {name}()"),
        definition=dict(path=f"{name}_lib.py", start=4, text=f"def {name}():\n    return 9"),
        definition_end=5,
        partial_definition=False,
    )


def finding(name, line=2):
    return Finding(
        id=f"candidate_{name}",
        file=f"{name}.py",
        line=line,
        severity="warning",
        category="bug",
        message="The empty collection causes a crash.",
        confidence=0.9,
        reviewer="correctness_reviewer",
    )


def test_scopes_by_current_head_reviewer_and_definition_range_without_mutation():
    state = StateStore(
        head_sha="rev",
        related_source=[link("a"), link("b", "old")],
        impact_manifest={"wiki_pages": [{"title": "current"}]},
    )
    before = json.dumps(state.related_source)
    evidence = CalibrationContext.from_state(state)
    wrong = finding("a")
    wrong.reviewer = "testing_reviewer"
    assert evidence.render([wrong, finding("a", 3), finding("b"), finding("a_lib", 6)]) == evidence.wiki
    payload = json.loads(evidence.render([finding("a"), finding("a_lib", 5)]))
    assert payload["related_source"][0]["finding_ids"] == ["candidate_a", "candidate_a_lib"]
    assert payload["wiki_pages"] == state.impact_manifest["wiki_pages"]
    assert json.dumps(state.related_source) == before
    state.head_sha = ""
    assert CalibrationContext.from_state(state) == evidence.wiki


async def test_retry_split_and_judge_reselect_for_only_the_current_batch():
    class SplitRecorder(Recorder):
        async def ainvoke(self, messages, **kwargs):
            answer = await super().ainvoke(messages)
            if len(self.calls[-1][1]) > 1:
                return AIMessage(content="[]")
            return answer

    model = SplitRecorder()
    state = StateStore(head_sha="rev", related_source=[link("left"), link("right")])
    await DynamicCalibrator(model, build_registry()).calibrate(
        [finding("left"), finding("right")], "", CalibrationContext.from_state(state)
    )
    assert len(model.calls) == 8
    for judge, ids, user in model.calls:
        pairs = context(user)["related_source"]
        assert [p["finding_ids"] for p in pairs] == [[i] for i in ids]
        assert [p["symbol"] for p in pairs] == [i.removeprefix("candidate_") for i in ids]


async def test_consensus_is_excluded_from_judge_and_large_wiki_is_bounded():
    class PartialRecorder(Recorder):
        async def ainvoke(self, messages, **kwargs):
            answer = await super().ainvoke(messages)
            if len(self.calls) == 1:
                rows = json.loads(answer.content)
                rows[0].update(verdict="confirmed", adjusted_confidence=0.9)
                return AIMessage(content=json.dumps(rows))
            return answer

    model = PartialRecorder()
    state = StateStore(
        head_sha="rev",
        related_source=[link("left"), link("right")],
        impact_manifest={"wiki_pages": [{"title": "x" * 6000}]},
    )
    await DynamicCalibrator(model, build_registry()).calibrate(
        [finding("left"), finding("right")], "", CalibrationContext.from_state(state)
    )
    assert [call[1] for call in model.calls] == [["candidate_left", "candidate_right"], ["candidate_right"]]
    assert [p["symbol"] for p in context(model.calls[1][2])["related_source"]] == ["right"]
    assert len(state.impact_manifest["wiki_pages"][0]["title"]) == 6000


@pytest.mark.parametrize(
    "mode", ["import_only", "stale", "line_mismatch", "already_done", "unknown_head", "missing_diff"]
)
async def test_wrapper_does_not_trigger_for_unresolved_or_replayed_calls(mode):
    patch = "@@ -0,0 +1,3 @@\n+from cart_lib import cart\n+def checkout():\n+    return cart()"
    state = StateStore(head_sha="rev", files_changed=["cart.py"], related_source=[link("cart")])
    state.related_source[0]["call"].update(start=3, text="    return cart()")
    if mode == "import_only":
        patch = "@@ -0,0 +1 @@\n+from cart_lib import cart"
    if mode == "stale":
        state.head_sha = "new"
    if mode == "line_mismatch":
        patch = patch.replace("return cart()", "return cart(3)")
    if mode == "already_done":
        state.add_task(ReviewTask(reviewer="correctness_reviewer", files=["cart.py"], status="completed"))
    if mode == "unknown_head":
        state.head_sha = ""
    state.file_diffs = {} if mode == "missing_diff" else {"cart.py": patch}
    state.diff_summary = patch
    assert await Planner(Mock(), build_registry()).plan(state) == []


def test_budget_preserves_line_and_provenance_before_wiki_metadata():
    from scripts.audit_calibration_handoff import wiki_rows

    source = {"sha": "rev", "path": "totals.py", "start": 1, "end": 6}
    facts = [{"kind": kind, "line": 5, "evidence": "return 0"} for kind in ("guard", "return-or-error")]
    page = {"source": source, "title": "n" * 1900, "facts": facts}
    item = link("cart")
    item["definition"]["text"] += "x" * 610
    state = StateStore(head_sha="rev", related_source=[item], impact_manifest={"wiki_pages": [page]})
    evidence = CalibrationContext.from_state(state)
    text = evidence.render([finding("cart")])
    result = json.loads(text)
    assert len(text) <= 3000 and result["truncated"] and result["related_source"]
    assert wiki_rows(result) == wiki_rows(json.loads(evidence.wiki)) == {("rev", "totals.py", 5, "return 0")}
    assert len(result["wiki_pages"][0]["facts"]) == 1 and len(facts) == 2


def test_wiki_tail_truncated_at_fact_boundaries_when_provenance_is_large():
    page = {
        "source": {"sha": "rev", "path": "totals.py"},
        "facts": [{"line": i, "evidence": str(i) * 250} for i in range(1, 9)],
    }
    item = link("cart")
    item["definition"]["text"] += "x" * 650
    state = StateStore(head_sha="rev", related_source=[item], impact_manifest={"wiki_pages": [page]})
    evidence = CalibrationContext.from_state(state)
    text = evidence.render([finding("cart")])
    result = json.loads(text)
    assert len(text) <= 3000 and result["truncated"] and result["related_source"]
    kept = result["wiki_pages"][0]["facts"]
    assert 0 < len(kept) < 8 and kept == page["facts"][: len(kept)]


@pytest.mark.parametrize("mismatch", ["head", "anchor", "source"])
def test_audit_rejects_mismatched_evidence(mismatch):
    from scripts.audit_calibration_handoff import check_relation

    pair = link("cart")
    sources = {"cart.py": "\nreturn cart()", "cart_lib.py": "\n\n\ndef cart():\n    return 9"}
    check_relation(pair, finding("cart"), "rev", sources)
    if mismatch == "head":
        pair["head"] = "stale"
    elif mismatch == "source":
        sources["cart_lib.py"] = "different"
    else:
        pair["call"]["start"] = 1
    with pytest.raises(ValueError):
        check_relation(pair, finding("cart"), "rev", sources)
