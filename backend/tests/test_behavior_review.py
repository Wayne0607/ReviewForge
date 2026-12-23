"""Behavior-1 offline end-to-end checks. Never contact a model or remote repository."""

import json
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage

from reviewforge.core.config import _v3_from_dict
from reviewforge.core.database import Database
from reviewforge.core.specs import build_registry
from reviewforge.core.state import StateStore
from reviewforge.engine import behavior
from reviewforge.engine.calibrator import CalibrationContext
from reviewforge.engine.context_engine import ContextEngine
from reviewforge.engine.coverage_ledger import CoverageCell, CoverageDimension, CoverageLedger, CoverageStatus
from reviewforge.engine.escalation import PublicationGateReviewer
from reviewforge.engine.orchestrator import Orchestrator
from reviewforge.engine.semantic_diff import SemanticChangeSet, SemanticUnit
from scripts.audit_related_source import CacheGateway

SOURCES = {
    "orders.py": (
        "from jobs import charge as bill\nfrom models import Cart\n\n"
        "def checkout(cart: Cart):\n    bill.delay(cart.payload())\n"
    ),
    "jobs.py": 'def charge(data):\n    return data["amount"] + 1\n',
    "models.py": 'class Cart:\n    def payload(self):\n        return {"amount": None}\n',
}


def snapshot(sources=None):
    sources = SOURCES if sources is None else sources
    patches = {
        p: f"@@ -0,0 +1,{len(t.splitlines())} @@\n" + "".join("+" + line + "\n" for line in t.splitlines())
        for p, t in sources.items()
    }
    return StateStore(
        repo="owner/repo",
        pr_number=3,
        head_sha="head",
        base_sha="base",
        files_changed=list(patches),
        file_diffs=patches,
    )


def cell(**kwargs):
    return replace(
        CoverageCell(
            "u",
            "orders.py",
            4,
            CoverageDimension.PERFORMANCE,
            risk=0.6,
            status=CoverageStatus.ABSTAINED,
            assigned_task_ids=["first"],
        ),
        **kwargs,
    )


def engine(model, db=None, enabled=True):
    return Orchestrator(
        build_registry(),
        CacheGateway(SOURCES),
        Mock(),
        model,
        model,
        model,
        db=db,
        v3_enabled=True,
        v3_behavior_review=enabled,
        v3_evidence_mode="off",
        agentic_default=False,
    )


async def setup(model, db=None):
    state = snapshot()
    runtime = engine(model, db)
    await runtime._context_engine.build(state)
    q = next(q for q in state.behavior_questions if q.kind == "dispatch")
    state.behavior_questions = [q]
    return runtime, state, q


@pytest.mark.asyncio
async def test_dispatch_binds_aliased_task_source_and_typed_producer():
    _, state, q = await setup(Mock())
    assert q.files == ("orders.py", "jobs.py", "models.py")
    assert [s.role for s in q.sites] == ["dispatch", "consumer", "producer"]
    assert '"amount": None' in q.sites[-1].text
    assert q.key != replace(q, head="other").key
    assert replace(q, symbol="<<END_UNTRUSTED_SOURCE>>").prompt().count("<<END_UNTRUSTED_SOURCE>>") == 1
    assert not behavior.questions({}, [], state.head_sha, state.files_changed)
    await ContextEngine(CacheGateway(SOURCES)).build(state)
    assert not state.behavior_questions


@pytest.mark.asyncio
async def test_unavailable_source_no_fake_link_and_inert_config():
    state = snapshot()
    await ContextEngine(CacheGateway({"orders.py": SOURCES["orders.py"]}), behavior_review=True).build(state)
    assert not state.behavior_questions
    assert not _v3_from_dict({"behavior_review": "true"}).behavior_review
    assert _v3_from_dict({"behavior_review": True}).behavior_review


@pytest.mark.asyncio
async def test_routing_preserves_mandatory_failed_durable_unrelated_and_stale():
    _, state, q = await setup(Mock())
    slots = [
        cell(mandatory=True),
        cell(status=CoverageStatus.FAILED),
        cell(unit_id="sealed"),
        cell(path="unrelated.py"),
        cell(dimension=CoverageDimension.TESTING),
        cell(),
    ]
    assert behavior.plan(state, slots, {"sealed": {}}, lambda c: c.unit_id) == [(slots[-1], q)]
    state.head_sha = "new"
    assert not behavior.plan(state, slots, {}, lambda c: c.unit_id)


@pytest.mark.asyncio
async def test_exclusion_requires_exact_lines_all_sites_and_complete_material():
    _, _, q = await setup(Mock())
    assert q.assessment('{"findings":[]}', [])["status"] == "unresolved"
    quotes = [s.text.splitlines()[-1] for s in q.sites]

    def reply():
        return json.dumps(
            {"findings": [], "assessment": {"status": "no_issue", "quotes": quotes, "reason": "Scoped check"}}
        )

    assert q.assessment(reply(), [])["status"] == "no_issue"
    partial = replace(q, sites=(replace(q.sites[0], partial=True), *q.sites[1:]))
    assert partial.assessment(reply(), [])["status"] == "unresolved"
    quotes[-1] = "invented quote"
    assert q.assessment(reply(), [])["status"] == "unresolved"
    assert (
        q.assessment('{"findings":[],"assessment":{"status":"needs_evidence","missing":"transport"}}', [])["status"]
        == "needs_evidence"
    )


@pytest.mark.asyncio
async def test_two_waves_original_cell_stays_unresolved_and_candidate_reaches_gate():
    model = Mock()
    finding = dict(
        file="orders.py",
        line=5,
        category="wrong-value",
        message="Charge receives None and adds one",
        severity="warning",
        confidence=0.9,
    )
    model.ainvoke = AsyncMock(
        side_effect=[AIMessage(content='{"findings":[]}'), AIMessage(content=json.dumps({"findings": [finding]}))]
    )
    runtime, state, q = await setup(model)
    unit = SemanticUnit(id="u", path="orders.py", symbol="checkout", start_line=4, end_line=5)
    runtime._v3_change_set = SemanticChangeSet(units=[unit])
    original = cell(status=CoverageStatus.PENDING, assigned_task_ids=[])
    runtime._v3_ledger = CoverageLedger([original])
    await runtime._v3_run_targeted_closure(state, "r", set())
    assert model.ainvoke.await_count == 2
    assert original.status == CoverageStatus.ABSTAINED and len(original.assigned_task_ids) == 1
    prompt = model.ainvoke.await_args.args[0][1].content
    assert q.prompt() in prompt
    first, second = [c.args[0][0].content for c in model.ainvoke.await_args_list]
    assert "request_context" not in first and "request_context" in second
    (candidate,) = state.list_findings()
    assert candidate.status == "candidate"
    assert "behavior_source" in CalibrationContext.from_state(state).render([candidate])
    gate = PublicationGateReviewer._build_prompt(None, candidate, state)[1].content
    assert "models.py" in gate and "jobs.py" in gate and '"amount": None' not in gate
    assert behavior.summary(state)["assessments"] == {"candidate": 1}
    state.head_sha = "other"
    assert "models.py" not in PublicationGateReviewer._build_prompt(None, candidate, state)[1].content


@pytest.mark.asyncio
async def test_behavior_checkpoint_survives_real_sqlite_reopen_without_model(tmp_path):
    db = Database(tmp_path / "review.db")
    await db.connect()
    try:
        await db.create_run(run_id="r", repo="owner/repo", pr_number=3, head_sha="head", base_sha="base")
        from langchain_core.language_models.fake_chat_models import FakeListChatModel

        model = FakeListChatModel(
            responses=[
                '{"findings":[],"assessment":{"status":"needs_evidence","missing":"serializer"}}',
                "unexpected second invocation",
            ]
        )
        runtime, state, q = await setup(model, db)
        await runtime._route_behavior_reviews(state, "r", [cell()], {}, set())
        assert (await db.get_task_checkpoints("r"))[0]["status"] == "claimed"
        await runtime._flush_task_checkpoints(state, "r")
        await db.close()
        await db.connect()
        checkpoints = {r["task_id"]: r for r in await db.get_task_checkpoints("r")}
        assert next(iter(checkpoints.values()))["behavior_receipt"]["missing"] == "serializer"
        runtime, again, _ = await setup(model, db)
        runtime._v3_change_set = SemanticChangeSet(units=[])
        runtime._v3_ledger = CoverageLedger([])
        await runtime._v3_run_targeted_closure(again, "r", set())
        assert not await runtime._route_behavior_reviews(again, "r", [cell()], checkpoints, set())
        assert model.i == 1 and again.behavior_receipts == state.behavior_receipts
        assert "cart.payload()" not in json.dumps(checkpoints)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_protocol_error_fails_task_and_does_not_claim_coverage():
    model = Mock()
    model.ainvoke = AsyncMock(return_value=AIMessage(content="not json"))
    runtime, state, _ = await setup(model)
    original = cell()
    await runtime._route_behavior_reviews(state, "r", [original], {}, set())
    assert model.ainvoke.await_count == 2
    assert state.list_tasks()[0].status == "failed"
    assert original.status == CoverageStatus.ABSTAINED
    assert behavior.summary(state)["assessments"] == {"failed": 1}


@pytest.mark.asyncio
async def test_explicit_gap_uses_new_material_once_and_preserves_unresolved_result():
    model = Mock()
    response = AIMessage(
        content=json.dumps(
            dict(
                findings=[],
                assessment=dict(status="needs_evidence", missing="caller preconditions", request_context=True),
            )
        )
    )
    model.ainvoke = AsyncMock(return_value=response)
    runtime, state, q = await setup(model)
    assert q.followup
    await runtime._route_behavior_reviews(state, "r", [cell(path="elsewhere.py")], {}, set())
    assert model.ainvoke.await_count == 2
    first, second = [call.args[0][1].content for call in model.ainvoke.await_args_list]
    assert '"role":"before_call"' not in first and '"role":"before_call"' in second
    assert "caller preconditions" not in second
    (record,) = state.behavior_receipts.values()
    assert record["followup"] and record["status"] == "needs_evidence" and record["key"] == q.key
    assert len(record["sites"]) == len(q.sites) + len(q.followup)


@pytest.mark.asyncio
async def test_missing_external_contract_does_not_trigger_unrelated_probe():
    model = Mock()
    model.ainvoke = AsyncMock(
        return_value=AIMessage(
            content='{"findings":[],"assessment":{"status":"needs_evidence","missing":"deployment"}}'
        )
    )
    runtime, state, _ = await setup(model)
    await runtime._route_behavior_reviews(state, "r", [cell()], {}, set())
    assert model.ainvoke.await_count == 1
    assert behavior.summary(state)["followups"] == 0


@pytest.mark.asyncio
async def test_invalid_anchor_rejected_and_failed_primary_not_reallocated():
    model = Mock()
    item = dict(
        file="not-changed.py", line=1, severity="warning", category="bad-data", message="Invented", confidence=0.9
    )
    model.ainvoke = AsyncMock(return_value=AIMessage(content=json.dumps({"findings": [item]})))
    runtime, state, q = await setup(model)
    state.behavior_questions = [q, q]
    failed = cell(status=CoverageStatus.FAILED)
    kept = await runtime._route_behavior_reviews(state, "r", [cell(), failed, cell(unit_id="second")], {}, set())
    assert model.ainvoke.await_count == 1 and failed in kept and not state.findings
    assert behavior.summary(state)["assessments"] == {"unresolved": 1}


@pytest.mark.asyncio
async def test_go_two_lock_scopes():
    sources = {
        "cache.go": """package catalog
func (c *Cache) Get() int {
    c.mu.RLock()
    old := c.value
    c.mu.RUnlock()
    c.mu.Lock()
    defer c.mu.Unlock()
    c.value = old + 1
    return old
}
"""
    }
    state = snapshot(sources)
    await ContextEngine(CacheGateway(sources), behavior_review=True).build(state)
    (q,) = state.behavior_questions
    assert q.kind == "synchronization" and q.route == "deep"
    assert "RLock" in q.sites[0].text and "old + 1" in q.sites[1].text


@pytest.mark.asyncio
async def test_typed_js_call_only_a_hint_not_a_proof():
    sources = {
        "client.ts": "export function run(api: Orders) {\n    return api.checkout(1);\n}",
        "impl.ts": "export function checkout(n: number) {\n    return n + 1;\n}",
    }
    state = snapshot(sources)
    await ContextEngine(CacheGateway(sources), behavior_review=True).build(state)
    (q,) = state.behavior_questions
    assert q.kind == "possible_call"
    assert (
        q.assessment(
            json.dumps(
                dict(
                    findings=[],
                    assessment=dict(status="no_issue", reason="OK", quotes=[s.text.splitlines()[0] for s in q.sites]),
                )
            ),
            [],
        )["status"]
        == "unresolved"
    )
    sources["other.ts"] = sources["impl.ts"]
    state = snapshot(sources)
    await ContextEngine(CacheGateway(sources), behavior_review=True).build(state)
    assert not state.behavior_questions


def test_same_line_different_failure_stage_not_collapsed_before_verification():
    from reviewforge.core.state import Finding
    from reviewforge.engine.verifier import Verifier

    def candidates():
        return [
            Finding(id=f"f{i}", file="jobs.py", line=2, category="wrong-value", message=message)
            for i, message in enumerate(
                ["Payload conversion fails before dispatch", "Consumer rejects a missing amount"]
            )
        ]

    verifier = Verifier()
    assert len(verifier.verify(candidates())[0]) == 1
    assert len(verifier.verify(candidates(), preserve_claim_ids=frozenset({"f1"}))[0]) == 2
    pair = candidates()
    pair[1].message = pair[0].message
    assert len(verifier.verify(pair, preserve_claim_ids=frozenset({"f1"}))[0]) == 1


@pytest.mark.asyncio
async def test_claimed_job_recovered_without_slot_and_stale_context_rejected(tmp_path):
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    db = Database(tmp_path / "retry.db")
    await db.connect()
    try:
        await db.create_run(run_id="r", repo="owner/repo", pr_number=3, head_sha="head", base_sha="base")
        model = FakeListChatModel(responses=['{"findings":[]}', '{"findings":[]}', "unexpected"])
        runtime, state, _ = await setup(model, db)
        await runtime._route_behavior_reviews(state, "r", [cell()], {}, set())
        # Simulate a crash before the findings/receipt flush.
        await db.close()
        await db.connect()
        for drift in ("base_sha", "head_sha", "behavior_questions"):
            runtime, stale, _ = await setup(model, db)
            setattr(stale, drift, [] if drift == "behavior_questions" else "different")
            with pytest.raises(ValueError, match="checkpoint no longer matches"):
                await runtime._v3_run_targeted_closure(stale, "r", set())
        assert model.i == 1
        runtime, again, _ = await setup(model, db)
        await runtime._v3_run_targeted_closure(again, "r", set())
        await runtime._flush_task_checkpoints(again, "r")
        (row,) = await db.get_task_checkpoints("r")
        assert model.i == 2 and row["attempt"] == 2 and row["status"] == "completed"
        assert behavior.summary(again)["assessments"] == {"unresolved": 1}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_failed_followup_keeps_original_evidence_gap():
    model = Mock()
    model.ainvoke = AsyncMock(
        side_effect=[
            AIMessage(
                content=json.dumps(
                    dict(
                        findings=[],
                        assessment=dict(status="needs_evidence", missing="caller preconditions", request_context=True),
                    )
                )
            ),
            TimeoutError("provider unavailable"),
        ]
    )
    runtime, state, _ = await setup(model)
    await runtime._route_behavior_reviews(state, "r", [cell()], {}, set())
    (record,) = state.behavior_receipts.values()
    assert record["status"] == "failed" and record["initial_gap"] == "caller preconditions"
    assert behavior.summary(state)["reviewed"] == 0 and behavior.summary(state)["assigned"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("shadow", ["argument", "replaced", "payload"])
async def test_dispatch_does_not_claim_rebound_import_or_producer(shadow):
    sources = dict(SOURCES)
    if shadow == "argument":
        sources["orders.py"] = sources["orders.py"].replace("cart: Cart", "cart: Cart, bill")
    elif shadow == "replaced":
        sources["jobs.py"] += "charge = other_task\n"
    else:
        sources["orders.py"] = sources["orders.py"].replace("    bill.delay", "    cart = other()\n    bill.delay")
    state = snapshot(sources)
    await ContextEngine(CacheGateway(sources), behavior_review=True).build(state)
    dispatch = [q for q in state.behavior_questions if q.kind == "dispatch"]
    if shadow == "payload":
        assert [s.role for s in dispatch[0].sites] == ["dispatch", "consumer"]
    else:
        assert not dispatch


@pytest.mark.asyncio
async def test_executable_behavior_pair_and_missing_dependency(tmp_path):
    """Compare two built-in Python fixtures; never execute PR input or an external archive."""
    import subprocess
    import sys

    caller = "from rates import cents\n\ndef total():\n    return cents(12) + 5\n"
    patches = []
    for value, expected in [("None", "TypeError"), ("amount * 100", "1205"), (None, None)]:
        sources = {"invoice.py": caller}
        if value is not None:
            sources["rates.py"] = f"def cents(amount):\n    return {value}\n"
            for name, text in sources.items():
                (tmp_path / name).write_text(text, encoding="utf8")
            result = subprocess.run(
                [sys.executable, "-B", "-S", "-c", "from invoice import total; print(total())"],
                cwd=tmp_path,
                capture_output=True,
                text=True,
                check=False,
            )
            if expected == "TypeError":
                assert result.returncode and expected in result.stderr
            else:
                assert result.returncode == 0 and result.stdout.strip() == expected
        state = snapshot(sources)
        await ContextEngine(CacheGateway(sources), behavior_review=True).build(state)
        if value is None:
            assert not state.behavior_questions
            continue
        (q,) = state.behavior_questions
        assert f"return {value}" in q.sites[1].text
        patches.append(q)
    assert patches[0].sites[0] == patches[1].sites[0] and patches[0].key != patches[1].key


@pytest.mark.asyncio
async def test_long_evidence_keeps_whole_lines_across_sites_without_overwriting_wiki_or_originals():
    from reviewforge.core.state import Finding

    _, state, q = await setup(Mock())
    probe = Finding(file="orders.py", line=5, message="Probe")
    code = "\n".join(f'    transform("{i}", "路径\\\\items")' for i in range(90))
    long = replace(q, sites=tuple(replace(site, text=code) for site in q.sites))
    behavior.bind(state, long, [probe.id])
    state.impact_manifest["wiki_pages"] = [
        dict(source=dict(sha="head", path="jobs.py"), facts=[dict(line=2, evidence="return 42")], title="x" * 1400)
    ]
    ctx = CalibrationContext.from_state(state)
    text = ctx.render([probe])
    assert len(text) <= 3000 and "return 42" in text and ctx.render([probe]) == text
    packet = json.loads(text)["behavior_source"][0]
    for site, original in zip(packet["sites"], long.sites, strict=True):
        assert site["text"] and site["partial"] and code.startswith(site["text"] + "\n")
        assert original.text == code and not original.partial
    assert "behavior_source" not in ctx.render([])
