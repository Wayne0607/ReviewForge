"""Cross-stage invariants, using unrelated contracts rather than benchmark IDs."""

from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from reviewforge.core.candidate_evidence import check_packet, digest, packet_for, project_packet
from reviewforge.core.config import DiscoveryConfig
from reviewforge.core.database import Database
from reviewforge.core.events import EventBus
from reviewforge.core.specs import build_registry
from reviewforge.core.state import Finding, StateStore
from reviewforge.engine.candidate_verification import CandidateVerifier, consolidate_candidates
from reviewforge.engine.discovery_context import source_record
from reviewforge.engine.orchestrator import CommentDeliveryResult, Orchestrator
from reviewforge.engine.phase0 import Phase0ScanResult, scan_changed_files


def state():
    return StateStore(
        repo="o/r", head_repo="f/r", base_sha="b" * 40, head_sha="a" * 40, files_changed=["caller.py"], pr_number=1
    )


def candidate(
    s, text="result = decode(payload).value", *, path="helper.py", message="Caller consumes an incompatible result"
):
    finding = Finding(
        id="case-1",
        file="caller.py",
        line=3,
        category="correctness",
        message=message,
        reviewer="correctness_reviewer",
        confidence=0.9,
    )
    identity, original = source_record(s, path, "head", 1, len(text.splitlines()), text)
    finding.evidence = packet_for(finding, s, {identity: original}, origin="task/primary/contract")
    return finding


class Model:
    model_name = "deepseek-v4.1-flash"
    openai_api_base = "https://example.test/v1"
    temperature = 0

    def __init__(self, answers):
        self.answers = iter(answers)
        self.calls = []
        self.options = []

    def bind_tools(self, tools, **options):
        self.options.append(options)
        # All public tool schemas must be serializable, including citations.
        for tool in tools:
            json.dumps(tool.args_schema.model_json_schema())
        return self

    async def ainvoke(self, chat):
        self.calls.append(copy.deepcopy(chat))
        answer = next(self.answers)
        if isinstance(answer, BaseException):
            raise answer
        return answer(chat) if callable(answer) else answer


class Gateway:
    def __init__(self):
        self.calls = []

    async def cleanup_workspace(self, state):
        pass

    async def invoke(self, name, args, state, agent_name=""):
        self.calls.append((name, copy.deepcopy(args), state.repo, state.head_sha))
        if name == "read_file":
            return "def decode(payload):\n    return payload['value']\n"
        if name == "search_code":
            return "[snapshot_complete=false; matches_limited=true]\nNo matches in available scope"
        return "@@ -1 +1 @@\n-old(value)\n+new(value)"


def action(name, args, identity="action-1"):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": identity}])


def verdict(outcome="confirmed", *, source=None, quote=None):
    def answer(chat):
        originals = json.loads(chat[1].content)["originals"]
        identity = source or next(iter(originals))
        text = quote or originals[identity]["text"]
        return action(
            "record_verdict",
            {
                "outcome": outcome,
                "reason": "声明、实际调用及返回值契约支持这一判断。",
                "citations": [{"source_id": identity, "quote": text}],
                "missing_evidence": [],
            },
            "verdict-" + str(len(chat)),
        )

    return answer


def gap():
    return action(
        "record_verdict",
        {
            "outcome": "needs_evidence",
            "reason": "调用方的完整契约尚不可得。",
            "citations": [],
            "missing_evidence": ["Read the caller's declared return contract"],
        },
    )


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "review.db")
    await database.connect()
    await database.create_run("run", "o/r", 1, "a" * 40, "b" * 40)
    yield database
    await database.close()


@pytest.mark.parametrize(
    "original",
    [
        "def submit(account_id, record_id):\n    store(account_id, record_id)",
        "def refresh():\n    return {'access_token': 'fresh-token'}",
        "def release(handle):\n    handle.close()\n    consume(handle)",
        "def process(task):\n    try: return task()\n    except TimeoutError: return RETRY",
        "class Connection:\n    def __enter__(self): return self\n    def __exit__(self, *exc): self.close()",
    ],
)
async def test_cross_file_original_reaches_single_independent_decision(original, db):
    s = state()
    finding = candidate(s, original)
    model, gateway = Model([verdict()]), Gateway()
    result = await CandidateVerifier(model, gateway, DiscoveryConfig(enabled=True), db=db, run_id="run").verify(
        finding, s
    )
    assert result.status == "confirmed"
    assert len(model.calls) == 1 and not gateway.calls
    assert original in model.calls[0][1].content.replace("\\n", "\n")
    assert result.assessment["presented_ids"] == list(result.evidence["sources"])
    assert result.assessment["evidence_sha256"] == digest(result.evidence)
    proposal = json.loads(model.calls[0][1].content)["proposal"]
    assert "confidence" not in proposal and proposal["severity"] == finding.severity
    await db.insert_finding("run", result.to_dict())
    stored = (await db.get_findings(run_id="run"))[0]
    assert stored["evidence"] == result.evidence and stored["assessment"] == result.assessment
    assert stored["verify_reason"] == result.verify_reason
    # Process-style restoration accepts precisely the augmented saved result.
    restored = Finding(**{k: v for k, v in stored.items() if k != "run_id"})
    stop = Model([AssertionError("terminal verification must not request another response")])

    async def no_write(*args):
        raise AssertionError("terminal verification must be read-only")

    db.save_candidate_verification = no_write
    repeated = await CandidateVerifier(stop, gateway, DiscoveryConfig(enabled=True), db=db, run_id="run").verify(
        restored, s
    )
    assert repeated.to_dict() == restored.to_dict() and not stop.calls


@pytest.mark.parametrize("answer", [RuntimeError("provider unavailable"), AIMessage(content="not a verdict"), gap()])
async def test_missing_or_failed_verification_is_not_semantic_refutation(answer, db):
    s = state()
    finding = candidate(s)
    model = Model([answer])
    config = DiscoveryConfig(enabled=True, verification_max_steps=1)
    result = await CandidateVerifier(model, Gateway(), config, db=db, run_id="run").verify(finding, s)
    assert result.status == "candidate" and result.assessment["outcome"] in {"error", "needs_evidence"}
    assert result.assessment["missing_evidence"]
    assert len(model.calls) == 1
    second = await CandidateVerifier(model, Gateway(), config, db=db, run_id="run").verify(result, s)
    assert second.to_dict() == result.to_dict() and len(model.calls) == 1


async def test_refutation_requires_delivered_originals_and_preserves_counterevidence():
    s = state()
    finding = candidate(s, "def decode(payload):\n    return Payload(value=payload['value'])")
    model = Model([verdict("refuted")])
    result = await CandidateVerifier(model, Gateway(), DiscoveryConfig(enabled=True)).verify(finding, s)
    assert result.status == "false_positive" and result.assessment["outcome"] == "refuted"
    assert result.assessment["citations"][0]["quote"].endswith("Payload(value=payload['value'])")


async def test_host_read_in_same_batch_is_not_a_model_received_original():
    s = state()
    finding = candidate(s, "def decode(payload): return '" + "a" * 200 + "'")
    identity, original = source_record(
        s, "consumer.py", "head", 1, 1, "def consume(record): return '" + "b" * 200 + "'"
    )
    finding.evidence["sources"][identity] = original
    config = DiscoveryConfig(enabled=True, verification_context_chars=700)
    _, delivered, deferred = project_packet(check_packet(finding, s), max_chars=700)
    assert delivered and identity in deferred
    premature = AIMessage(
        content="",
        tool_calls=[
            {"name": "read_source", "args": {"source_id": identity}, "id": "read-deferred"},
            {
                "name": "record_verdict",
                "args": {
                    "outcome": "confirmed",
                    "reason": "A model must receive this original before citing it.",
                    "citations": [{"source_id": identity, "quote": original["text"]}],
                    "missing_evidence": [],
                },
                "id": "premature-verdict",
            },
        ],
    )
    model = Model([premature, gap()])
    result = await CandidateVerifier(model, Gateway(), config).verify(finding, s)
    assert result.assessment["outcome"] == "needs_evidence"
    assert len(model.calls) == 2
    assert "Action rejected" in model.calls[1][-1].content


@pytest.mark.parametrize("outcome", ["confirmed", "refuted", "withheld"])
async def test_decisive_verdict_cannot_retain_an_unresolved_fact(outcome):
    s = state()
    finding = candidate(s)

    def contradictory(chat):
        response = verdict(outcome)(chat)
        response.tool_calls[0]["args"]["missing_evidence"] = ["Need the caller contract to establish the trigger"]
        return response

    model = Model([contradictory, gap()])
    result = await CandidateVerifier(model, Gateway(), DiscoveryConfig(enabled=True)).verify(finding, s)
    assert result.assessment["outcome"] == "needs_evidence"
    assert len(model.calls) == 2


async def test_host_resolves_line_citations_without_retranscribing_the_source():
    s = state()
    finding = candidate(s, "if enabled:\n    return result;\nraise Failure()")
    identity = next(iter(finding.evidence["sources"]))
    model = Model(
        [
            action(
                "record_verdict",
                {
                    "outcome": "confirmed",
                    "reason": "The cited return establishes the contract.",
                    "citations": [{"source_id": identity, "start_line": 2, "end_line": 2}],
                    "missing_evidence": [],
                },
            )
        ]
    )
    result = await CandidateVerifier(model, Gateway(), DiscoveryConfig(enabled=True)).verify(finding, s)
    assert result.status == "confirmed"
    assert result.assessment["citations"] == [
        {"source_id": identity, "start_line": 2, "end_line": 2, "quote": "    return result;"}
    ]


@pytest.mark.parametrize("first,last,quote", [(None, 2, ""), (2, 1, ""), (1, 4, ""), (2, 2, "raise Failure()")])
async def test_line_citations_cannot_escape_or_replace_the_delivered_original(first, last, quote):
    s = state()
    finding = candidate(s, "if enabled:\n    return result;\nraise Failure()")
    identity = next(iter(finding.evidence["sources"]))
    model = Model(
        [
            action(
                "record_verdict",
                {
                    "outcome": "confirmed",
                    "reason": "Invalid range must not be approved.",
                    "citations": [{"source_id": identity, "start_line": first, "end_line": last, "quote": quote}],
                    "missing_evidence": [],
                },
            ),
            gap(),
        ]
    )
    result = await CandidateVerifier(model, Gateway(), DiscoveryConfig(enabled=True)).verify(finding, s)
    assert result.assessment["outcome"] == "needs_evidence" and len(model.calls) == 2


@pytest.mark.parametrize(
    "quote,source", [("invented declaration not in source", None), ("substantial original text", "source_forged")]
)
async def test_ungrounded_approval_is_recoverable_not_false_positive(quote, source):
    s = state()
    model = Model([verdict(source=source, quote=quote), gap()])
    result = await CandidateVerifier(model, Gateway(), DiscoveryConfig(enabled=True)).verify(candidate(s), s)
    assert result.status == "candidate" and result.assessment["outcome"] == "needs_evidence"
    assert "Action rejected" in model.calls[1][-1].content


async def test_tool_read_adds_actual_original_and_survives_interrupted_receipt(db, monkeypatch):
    s = state()
    finding = candidate(s)
    gateway = Gateway()
    model = Model([action("read_file", {"file_path": "declaration.py", "side": "base"})])
    original_save = db.save_candidate_verification
    interrupted = False

    async def interrupt(run_id, finding_id, session):
        nonlocal interrupted
        await original_save(run_id, finding_id, session)
        if not interrupted and session["chat"][-1]["type"] == "tool":
            interrupted = True
            raise asyncio.CancelledError()

    monkeypatch.setattr(db, "save_candidate_verification", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await CandidateVerifier(model, gateway, DiscoveryConfig(enabled=True), db=db, run_id="run").verify(finding, s)
    saved = await db.load_candidate_verification("run", finding.id)
    assert len(gateway.calls) == 1 and saved["steps"] == 1

    def decide(chat):
        receipt = json.loads(next(m.content for m in chat if isinstance(m, ToolMessage)))
        return action(
            "record_verdict",
            {
                "outcome": "refuted",
                "reason": "实际声明反驳了候选的返回值假设。",
                "citations": [{"source_id": receipt["source_id"], "quote": receipt["text"]}],
                "missing_evidence": [],
            },
        )

    monkeypatch.setattr(db, "save_candidate_verification", original_save)
    recovery = Model([decide])
    result = await CandidateVerifier(recovery, gateway, DiscoveryConfig(enabled=True), db=db, run_id="run").verify(
        finding, s
    )
    assert len(gateway.calls) == 1 and result.status == "false_positive"
    assert len(result.evidence["sources"]) == 2
    assert result.assessment["citations"][0]["source_id"] in result.assessment["presented_ids"]
    check_packet(result, s)
    # The restored augmented packet must not trigger a different input binding.
    repeated = await CandidateVerifier(Model([]), gateway, DiscoveryConfig(enabled=True), db=db, run_id="run").verify(
        result, s
    )
    assert repeated.to_dict() == result.to_dict()


async def test_intact_lines_from_a_large_read_support_a_verdict_without_rereading():
    s = state()
    gateway = Gateway()
    gateway.invoke = AsyncMock(return_value="".join(f"def operation_{n}(value): return value\n" for n in range(900)))

    def decide(chat):
        receipt = json.loads(next(m.content for m in chat if isinstance(m, ToolMessage)))
        return action(
            "record_verdict",
            {
                "outcome": "confirmed",
                "reason": "The delivered intact declaration establishes the contract.",
                "citations": [
                    {"source_id": receipt["source_id"], "start_line": receipt["start"], "end_line": receipt["start"]}
                ],
                "missing_evidence": [],
            },
        )

    model = Model([action("read_file", {"file_path": "declarations.py"}), decide, gap()])
    result = await CandidateVerifier(model, gateway, DiscoveryConfig(enabled=True)).verify(candidate(s), s)
    assert result.status == "confirmed" and len(model.calls) == 2
    receipt = json.loads(next(m.content for m in model.calls[1] if isinstance(m, ToolMessage)))
    assert receipt["complete"] and receipt["end"] < 900
    assert len(receipt["text"].splitlines()) == receipt["end"] - receipt["start"] + 1
    assert "tool output incomplete" not in receipt["text"]
    assert receipt["read_scope"]["request_complete"] is False
    assert receipt["source_id"] in result.assessment["presented_ids"]
    gateway.invoke.assert_awaited_once()


async def test_deferred_evidence_cannot_be_cited_before_delivery():
    s = state()
    finding = candidate(s, "def alpha(): return '" + "a" * 160 + "'")
    for name in ("beta", "gamma", "delta"):
        identity, source = source_record(s, name + ".py", "head", 1, 1, f"def {name}(): return '" + "b" * 160 + "'")
        finding.evidence["sources"][identity] = source
    config = DiscoveryConfig(enabled=True, verification_context_chars=1000)
    _, delivered, deferred = project_packet(check_packet(finding, s), max_chars=1000)
    assert delivered and deferred
    identity = deferred[0]
    text = finding.evidence["sources"][identity]["text"]
    model = Model(
        [
            verdict(source=identity, quote=text),
            action("read_source", {"source_id": identity}),
            verdict(source=identity, quote=text),
        ]
    )
    result = await CandidateVerifier(model, Gateway(), config).verify(finding, s)
    assert len(model.calls) == 3 and result.status == "confirmed"
    assert "not delivered" in model.calls[1][-1].content
    assert identity in result.assessment["presented_ids"]
    assert len(result.assessment["deferred_ids"]) == len(deferred) - 1


@pytest.mark.parametrize("change", ["snapshot", "claim", "content", "source_id", "fork"])
async def test_stale_or_forged_evidence_never_reaches_model(change):
    s = state()
    finding = candidate(s)
    if change == "snapshot":
        s.head_sha = "c" * 40
    elif change == "claim":
        finding.message += " Another claim."
    elif change == "content":
        next(iter(finding.evidence["sources"].values()))["text"] += " invented"
    elif change == "source_id":
        finding.evidence["sources"]["source_wrong"] = finding.evidence["sources"].pop(
            next(iter(finding.evidence["sources"]))
        )
    else:
        s.head_repo = "different/fork"
    model = Model([])
    with pytest.raises(ValueError):
        await CandidateVerifier(model, Gateway(), DiscoveryConfig(enabled=True)).verify(finding, s)
    assert not model.calls


def test_same_coordinate_does_not_merge_distinct_mechanisms_and_does_not_launder_sources():
    s = state()
    first = candidate(s)
    different = candidate(s, "def close(handle): handle.close()", message="Resource is closed before consumption")
    different.id = "case-2"
    duplicate = replace(first, id="case-3", evidence=copy.deepcopy(first.evidence))
    extra, original = source_record(s, "caller.py", "base", 1, 1, "return decode(payload).value")
    duplicate.evidence["sources"][extra] = original
    kept, duplicates = consolidate_candidates([first, different, duplicate], s)
    assert len(kept) == 2 and [f.id for f in duplicates] == ["case-3"]
    assert extra in first.evidence["sources"] and extra not in different.evidence["sources"]
    assert duplicates[0].status == "duplicate" and duplicates[0].assessment["representative_id"] == first.id


async def test_orchestrator_v51_uses_one_verifier_and_preserves_unknown_and_duplicate_states(db):
    s = state()
    first = candidate(s)
    second = replace(first, id="duplicate-1", evidence=copy.deepcopy(first.evidence))
    for finding in (first, second):
        s.add_finding(finding)
    model, gateway = Model([verdict()]), Gateway()
    registry = build_registry()
    orch = Orchestrator(
        registry=registry,
        gateway=gateway,
        event_bus=EventBus(),
        planner_llm=model,
        reviewer_llm=model,
        calibrator_llm=model,
        publication_gate_llm=model,
        discovery_config=DiscoveryConfig(enabled=True),
    )

    # Calling the actual main-chain entry must not call the legacy calibrator.
    async def forbidden(*args, **kwargs):
        raise AssertionError("v5.1 must not re-judge through the legacy stack")

    orch._calibrator.calibrate = forbidden
    stats, _ = await orch._run_v51_evidence_pipeline(s, "run")
    assert len(model.calls) == 1 and stats.agentic_confirmed == 1
    assert s.get_finding("duplicate-1").status == "duplicate"
    assert s.get_finding(first.id).status == "confirmed"


@pytest.mark.parametrize("case", ["cross-file-query-loop", "file-reader-argv"])
async def test_v51_semantic_prefilters_cannot_override_delivered_cross_file_evidence(case):
    s = state()
    if case == "cross-file-query-loop":
        code = "def endpoint(ids):\n    return load_profiles(ids)\n"
        helper = "def load_profiles(ids):\n    return [database.fetch_one(user_id) for user_id in ids]\n"
        patch = (
            "@@ -1,2 +1,2 @@\n def endpoint(ids):\n-    return database.fetch_all(ids)\n+    return load_profiles(ids)"
        )
        finding = Finding(
            id=case,
            file="caller.py",
            line=2,
            category="n-plus-one",
            reviewer="performance_reviewer",
            message="The endpoint replaces one bulk query with load_profiles(ids), whose implementation issues "
            "one query per ID. A 1000-ID request now performs 1000 database round trips.",
        )
    else:
        code = (
            "import subprocess\n\ndef endpoint(request):\n"
            '    return subprocess.check_output(["cat", request.args["path"]])\n'
        )
        helper = ""
        patch = "@@ -0,0 +1,4 @@\n" + "".join("+" + line + "\n" for line in code.splitlines())
        finding = Finding(
            id=case,
            file="caller.py",
            line=4,
            category="path-traversal",
            reviewer="security_reviewer",
            message='The endpoint passes request.args["path"] directly to cat and returns its output. '
            "A request for /etc/passwd reads outside the document directory. Separate argv elements "
            "prevent shell expansion but do not constrain which file cat opens.",
        )
    s.file_diffs = {"caller.py": patch}
    s.diff_summary = "--- caller.py\n" + patch
    sources = {}
    for path, text in [("caller.py", code), ("helper.py", helper)]:
        if text:
            identity, original = source_record(s, path, "head", 1, len(text.splitlines()), text)
            sources[identity] = original
    finding.evidence = packet_for(finding, s, sources)
    original_packet = copy.deepcopy(finding.evidence)
    s.add_finding(finding)
    model = Model([verdict()])
    orch = Orchestrator(
        registry=build_registry(),
        gateway=Gateway(),
        event_bus=EventBus(),
        planner_llm=model,
        reviewer_llm=model,
        calibrator_llm=model,
        publication_gate_llm=model,
        discovery_config=DiscoveryConfig(enabled=True),
    )
    stats, _ = await orch._run_v51_evidence_pipeline(s, "run")
    # These claims used to be terminally rejected from the anchor diff alone.
    # The independent session must receive their actual fixed originals first.
    assert len(model.calls) == 1
    assert stats.agentic_confirmed == 1
    actual = s.get_finding(case)
    assert actual.status == "confirmed" and actual.assessment["stage"] == "independent-verification"
    assert actual.evidence == original_packet
    assert set(json.loads(model.calls[0][1].content)["originals"]) == set(sources)


async def test_schema_migrates_old_finding_table_without_changing_legacy_data(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as connection:
        connection.execute("""CREATE TABLE review_findings (
            id TEXT PRIMARY KEY, run_id TEXT, file TEXT, line INTEGER, severity TEXT, category TEXT,
            message TEXT, suggestion TEXT, confidence REAL, reviewer TEXT, status TEXT, verified_by TEXT)""")
        connection.execute("""INSERT INTO review_findings VALUES ('old','old-run','a.py',1,'error','correctness',
                           'original text','fix',0.8,'correctness_reviewer','reported','legacy')""")
    db = Database(path)
    await db.connect()
    try:
        restored = (await db.get_findings(run_id="old-run"))[0]
        assert restored["status"] == "reported" and restored["message"] == "original text"
        assert restored["evidence"] == {} and restored["assessment"] == {} and restored["verify_reason"] == ""
    finally:
        await db.close()


@pytest.mark.parametrize("outcome", ["confirmed", "refuted", "needs_evidence", "withheld"])
async def test_normal_run_entry_uses_only_grounded_decision_for_delivery(outcome, monkeypatch):
    s = state()
    original = candidate(s)
    s.add_finding(original)
    s.add_finding(replace(original, id="duplicate-at-normal-entry", evidence=copy.deepcopy(original.evidence)))
    model = Model([gap() if outcome == "needs_evidence" else verdict(outcome)])
    gateway = Gateway()
    registry = build_registry()
    orch = Orchestrator(
        registry=registry,
        gateway=gateway,
        event_bus=EventBus(),
        planner_llm=model,
        reviewer_llm=model,
        calibrator_llm=model,
        publication_gate_llm=model,
        discovery_config=DiscoveryConfig(enabled=True),
    )
    monkeypatch.setattr(orch._planner, "plan", AsyncMock(return_value=[]))
    monkeypatch.setattr(orch._context_engine, "build", AsyncMock(return_value={}))
    monkeypatch.setattr(
        "reviewforge.engine.orchestrator.scan_changed_files", AsyncMock(return_value=Phase0ScanResult())
    )
    posts = []

    async def deliver(findings, current):
        posts.extend(findings)
        for finding in findings:
            assert finding.assessment["outcome"] == "confirmed"
            assert finding.assessment["evidence_sha256"] == digest(finding.evidence)
            current.update_finding(finding.id, status="reported")
        return CommentDeliveryResult(reported=len(findings))

    monkeypatch.setattr(orch, "_post_comments", deliver)
    summary = await orch.run(s)
    assert len(model.calls) == 1
    assert len(posts) == int(outcome == "confirmed")
    assert summary["false_positives"] == int(outcome == "refuted")
    assert summary.get("status") == ("partial" if outcome == "needs_evidence" else None)
    assert summary["candidate_pipeline"]["outcomes"][outcome] == 1
    assert summary["candidate_pipeline"]["outcomes"]["duplicate"] == 1
    assert summary["duplicates"] == 1
    assert summary["publication_gate"].get("agentic_withheld", 0) == int(outcome == "withheld")


async def test_policy_withholding_can_decide_scope_without_asserting_code_truth():
    s = state()
    finding = candidate(s, message="Test names should follow a different naming convention")
    model = Model(
        [
            action(
                "record_verdict",
                {
                    "outcome": "withheld",
                    "reason": "Style preference alone is outside the publication standard.",
                    "citations": [],
                    "missing_evidence": [],
                },
            )
        ]
    )
    result = await CandidateVerifier(model, Gateway(), DiscoveryConfig(enabled=True)).verify(finding, s)
    assert result.status == "withheld" and result.assessment["outcome"] == "withheld"
    assert not result.assessment["citations"] and len(model.calls) == 1


@pytest.mark.parametrize("mutation", ["message", "severity", "evidence", "decision"])
async def test_external_comment_boundary_rejects_changed_approved_revision(mutation):
    s = state()
    result = await CandidateVerifier(Model([verdict()]), Gateway(), DiscoveryConfig(enabled=True)).verify(
        candidate(s), s
    )
    if mutation == "message":
        result.message += " broader claim"
    elif mutation == "severity":
        result.severity = "error"
    elif mutation == "evidence":
        next(iter(result.evidence["sources"].values()))["complete"] = False
    else:
        result.assessment["outcome"] = "needs_evidence"
    s.add_finding(result)
    gateway, model = Gateway(), Model([])
    orch = Orchestrator(
        registry=build_registry(),
        gateway=gateway,
        event_bus=EventBus(),
        planner_llm=model,
        reviewer_llm=model,
        calibrator_llm=model,
        discovery_config=DiscoveryConfig(enabled=True),
    )
    delivery = await orch._post_comments([result], s)
    assert delivery.reported == 0 and delivery.permanent_rejections == 1
    assert not gateway.calls and not model.calls
    assert s.get_finding(result.id).status == "withheld"
    assert s.get_finding(result.id).assessment["outcome"] == "withheld"


@pytest.mark.parametrize("delivery_error", [None, "patch", "write"])
@pytest.mark.parametrize("include_reported", [False, True])
async def test_mixed_approval_batch_preserves_eligibility_and_dispositions(delivery_error, include_reported, db):
    s = state()
    approved = await CandidateVerifier(Model([verdict()]), Gateway(), DiscoveryConfig(enabled=True)).verify(
        candidate(s), s
    )
    changed = copy.deepcopy(approved)
    changed.id = "changed-after-approval"
    changed.message += " and a broader unsupported claim"
    reported = copy.deepcopy(changed)
    reported.id, reported.status = "already-reported", "reported"
    for finding in (approved, changed, reported):
        s.add_finding(finding)
        await db.insert_finding("run", finding.to_dict())
    s.file_diffs = {"caller.py": "@@ -0,0 +1,3 @@\n+first\n+second\n+third"}
    gateway, model = Gateway(), Model([])
    gateway.ensure_file_diffs = AsyncMock(
        side_effect=RuntimeError("patch unavailable") if delivery_error == "patch" else None
    )
    gateway.invoke = AsyncMock(
        return_value={"delivered_indexes": [0], "failures": []},
        side_effect=RuntimeError("network unavailable") if delivery_error == "write" else None,
    )
    orch = Orchestrator(
        registry=build_registry(),
        gateway=gateway,
        event_bus=EventBus(),
        planner_llm=model,
        reviewer_llm=model,
        calibrator_llm=model,
        discovery_config=DiscoveryConfig(enabled=True),
        db=db,
    )
    inputs = [changed, *([reported] if include_reported else []), approved, changed]
    result = await orch._post_comments(inputs, s)
    assert result.reported == int(delivery_error is None)
    assert result.permanent_rejections == 1
    assert result.transient_failures == int(delivery_error is not None)
    if delivery_error == "patch":
        gateway.invoke.assert_not_awaited()
    else:
        gateway.invoke.assert_awaited_once()
        args = gateway.invoke.await_args.args
        assert args[0] == "post_review"
        assert args[1]["comments"] == [
            {"file_path": approved.file, "line": approved.line, "body": orch._format_comment(approved)}
        ]
    rows = {row["id"]: row for row in await db.get_findings(run_id="run")}
    for read in (lambda identity: s.get_finding(identity).to_dict(), rows.__getitem__):
        assert read(approved.id)["status"] == ("reported" if delivery_error is None else "confirmed")
        assert read(changed.id)["status"] == "withheld"
        assert read(changed.id)["verified_by"] == "publication-binding"
        assert read(reported.id)["status"] == "reported"
    assert not model.calls


async def test_deterministic_ingestion_also_preserves_distinct_claims_at_one_coordinate(monkeypatch):
    first = Finding(file="caller.py", line=3, category="correctness", message="incorrect argument binding")
    second = replace(first, message="resource lifetime ends before consumption")
    monkeypatch.setattr("reviewforge.engine.phase0.detect_security_findings", lambda diffs: [first, second])
    for scanner in ("detect_dependency_findings", "detect_accessibility_findings", "detect_quality_findings"):
        monkeypatch.setattr("reviewforge.engine.phase0." + scanner, lambda diffs: [])
    modern = await scan_changed_files(Gateway(), state(), preserve_claims=True)
    legacy = await scan_changed_files(Gateway(), state())
    assert len(modern.findings) == 2 and len(legacy.findings) == 1
    assert {f.message for f in modern.findings} == {first.message, second.message}
