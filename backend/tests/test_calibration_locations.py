"""Exercise the handoff from a disputed batch to independent publication review."""

import json
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage

from reviewforge.core.specs import build_registry
from reviewforge.core.state import Finding, StateStore
from reviewforge.engine.calibrator import CalibrationContext, CalibrationResponseError, DynamicCalibrator
from reviewforge.engine.escalation import PublicationGateReviewer


def setup_batch():
    state = StateStore(
        head_sha="current",
        files_changed=["invoice.py", "checkout.py"],
        file_diffs={
            "invoice.py": "@@ -0,0 +1 @@\n+def price(items): return None if not items else sum(items)",
            "checkout.py": "@@ -1 +1,2 @@\n import invoice\n+total = invoice.price(cart) + tax",
        },
    )
    for key, path, line, text in [
        ("producer", "invoice.py", 1, "An empty invoice returns None, breaking addition."),
        ("consumer", "checkout.py", 2, "Adding tax to the empty cart price fails. Private peer text."),
        ("outside", "outside.py", 3, "Unrelated finding outside the batch."),
    ]:
        state.add_finding(Finding(id=key, file=path, line=line, message=text, reviewer="correctness_reviewer"))
    return state


def judgments(ids):
    return [
        dict(
            finding_id="producer",
            verdict="confirmed",
            confidence=0.95,
            reason="Check empty input.",
            related_finding_ids=ids,
        ),
        dict(finding_id="consumer", verdict="false_positive", confidence=0.1, reason="Same operation as producer."),
    ]


async def judge(state, answer):
    model = Mock()
    model.ainvoke = AsyncMock(return_value=AIMessage(content=json.dumps(answer)))
    batch = [state.get_finding(key) for key in ("producer", "consumer")]
    findings = await DynamicCalibrator(model, build_registry())._judge_batch(
        batch, "", CalibrationContext.from_state(state)
    )
    for f in findings:
        state.update_finding(f.id, status=f.status, verified_by=f.verified_by, verify_reason=f.verify_reason)
    return model.ainvoke.call_args.args[0][1].content


def prompt(state):
    return PublicationGateReviewer(Mock(), Mock())._build_prompt(state.get_finding("producer"), state)[1].content


async def test_merged_location_reaches_gate_without_peer_claim_or_approval(monkeypatch):
    state = setup_batch()
    request = await judge(state, judgments(["consumer", "producer", "consumer", "outside", "missing"]))
    gate = PublicationGateReviewer(Mock(), Mock())
    sent = []
    monkeypatch.setattr(gate, "_ensure_tools", lambda _: ([], {}, None))

    async def quote_navigation(chat, *args, **kwargs):
        sent.append(chat[1].content)
        return gate._attach_tool_evidence(dict(verdict="confirmed", evidence_quote=sent[0], confidence=0.95), chat)

    monkeypatch.setattr(gate, "_run_tool_loop", quote_navigation)
    result = await gate.escalate(state.get_finding("producer"), state)
    assert sent[0].count('"path":"checkout.py","start":2') == 1
    assert "related_finding_ids" in request
    assert all(
        x not in sent[0] for x in ("outside.py", "Private peer text", "invoice.price(cart)", '"path":"invoice.py"')
    )
    assert result.verified_by == "publication-gate-ungrounded"
    assert state.get_finding("consumer").status == "false_positive"
    assert "calibration_locations" not in state.snapshot()
    state.head_sha = "another"
    assert "checkout.py" not in prompt(state)


@pytest.mark.parametrize("ids", [None, "consumer", [{"path": "checkout.py"}], ["outside"], ["producer"], []])
async def test_free_text_and_invalid_peer_ids_do_not_add_locations(ids):
    state = setup_batch()
    answer = judgments(ids)
    if ids is None:
        del answer[0]["related_finding_ids"]
    await judge(state, answer)
    assert "checkout.py" not in prompt(state)


async def test_invalid_batch_or_missing_diff_anchor_cannot_supply_locations():
    state = setup_batch()
    with pytest.raises(CalibrationResponseError):
        await judge(state, judgments(["consumer"])[:1])
    assert "checkout.py" not in prompt(state)
    state.file_diffs["checkout.py"] = "@@ -1 +1 @@\n-old\n+new"
    await judge(state, judgments(["consumer"]))
    assert "checkout.py" not in prompt(state)


async def test_retry_split_only_resolves_ids_in_successful_subbatch():
    state = setup_batch()
    model = Mock()
    answer = judgments(["consumer"])
    model.ainvoke = AsyncMock(
        side_effect=[AIMessage(content=json.dumps(rows)) for rows in (answer[:1], answer[:1], answer[1:])]
    )
    batch = [state.get_finding(key) for key in ("producer", "consumer")]
    result = await DynamicCalibrator(model, build_registry())._judge_batch_resilient(
        batch, "", retries=0, context_evidence=CalibrationContext.from_state(state)
    )
    assert [f.status for f in result] == ["confirmed", "false_positive"]
    assert model.ainvoke.await_count == 3
    assert not state.calibration_locations


async def test_recalibration_without_judge_drops_prior_locations():
    state = setup_batch()
    await judge(state, judgments(["consumer"]))
    assert "checkout.py" in prompt(state)
    model = Mock()
    answer = [dict(finding_id="producer", verdict="confirmed", adjusted_confidence=0.5, challenge="Still fails.")]
    model.ainvoke = AsyncMock(return_value=AIMessage(content=json.dumps(answer)))
    await DynamicCalibrator(model, build_registry()).calibrate(
        [state.get_finding("producer")], "", CalibrationContext.from_state(state)
    )
    model.ainvoke.assert_awaited_once()
    assert "checkout.py" not in prompt(state)


async def test_independent_verdicts_survive_shared_locations_and_static_hint_is_not_repeated():
    state = setup_batch()
    state.related_source = [
        dict(
            head="current",
            anchors=["invoice.py"],
            partial_definition=False,
            definition_end=1,
            call=dict(path="checkout.py", start=2),
            definition=dict(path="invoice.py", start=1),
        )
    ]
    answer = judgments(["consumer"])
    answer[1].update(verdict="confirmed", confidence=0.93, reason="Distinct failure when tax is missing.")
    await judge(state, answer)
    assert state.get_finding("consumer").status == "confirmed"
    assert state.get_finding("producer").status == "confirmed"
    assert prompt(state).count("checkout.py") == 1


@pytest.mark.parametrize("case", ["same-site", "plain-text", "cross-file", "unrelated", "failed"])
async def test_joint_judgment_compares_possible_aliases_without_merging_by_position(case):
    from reviewforge.engine.calibrator import _CALIBRATION_FAIL_CLOSED_SOURCE, ChallengeResult

    state = setup_batch()
    a, b = [state.get_finding(key) for key in ("producer", "consumer")]
    a.message = "The `price(items)` result breaks summation in checkout.py."
    b.message = "The `price(items)` operation in invoice.py also drops currency metadata."
    if case == "plain-text":
        a.message = a.message.replace("`", "")
    if case in ("same-site", "plain-text"):
        b.file, b.line = a.file, a.line
    if case == "unrelated":
        b.message = "Another `price(items)` call has a different caller."
    model = Mock()
    both = judgments([])
    both[1].update(verdict="confirmed", reason="A distinct consequence.")
    model.ainvoke = AsyncMock(return_value=AIMessage(content=json.dumps(both)))
    engine = DynamicCalibrator(model, build_registry())
    challenges = [ChallengeResult(f.id, "confirmed", f.confidence, "Visible impact") for f in (a, b)]
    if case == "cross-file":
        challenges[1].verdict = "false_positive"
    if case == "failed":
        challenges[1].verified_by = _CALIBRATION_FAIL_CLOSED_SOURCE
        challenges[1].verdict = "false_positive"
    engine._adversarial_round = AsyncMock(return_value=challenges)
    result = await engine.calibrate([a, b], "", CalibrationContext.from_state(state))
    if case in ("failed", "unrelated"):
        model.ainvoke.assert_not_awaited()
        assert result[1].status == challenges[1].verdict
    else:
        model.ainvoke.assert_awaited_once()
        text = model.ainvoke.call_args.args[0][1].content
        assert "[producer]" in text and "[consumer]" in text
        assert [f.status for f in result] == ["confirmed", "confirmed"]


@pytest.mark.parametrize("size", [2, 17])
def test_judgment_boundary_keeps_a_site_together_when_it_fits_and_never_drops_the_tail(size):
    from reviewforge.engine.calibrator import _joint_judgment_batches

    ordinary = [Finding(file="main.py", line=i + 1, message="dispute") for i in range(15)]
    peers = [Finding(file="other.py", line=200, message="same line", status="confirmed") for _ in range(size)]
    batches = _joint_judgment_batches(ordinary + peers, ordinary)
    assert all(len(batch) <= 16 for batch in batches)
    assert [f.id for batch in batches for f in batch] == [f.id for f in ordinary + peers]
    if size == 2:
        assert batches[-1] == peers
