import json
import subprocess

import pytest
import test_pi_host as fixtures

from reviewforge.pi_host.snapshot import GitSnapshot
from reviewforge.pi_host.store import PiStore

frozen = fixtures.frozen
deliver = fixtures.deliver

CONTRACT = "discovery-contract"
CONSUMER = "discovery-consumer"
CAUSAL = {
    "trigger": "A caller supplies one unit",
    "base_behavior": "The operation adds one unit",
    "head_behavior": "The operation subtracts one unit",
    "impact": "The result is two units lower than callers expect",
}
CLAIM = {
    "file": "app.py",
    "line": 2,
    "severity": "warning",
    "category": "correctness",
    "message": "The total is now two units lower for the same input.",
}


def setup(frozen, path, mode="collaborative", **limits):
    policy = {
        "investigation_mode": mode,
        "max_requests": 48,
        "max_tokens": 400_000,
        "max_output_tokens": 2048,
        **limits,
    }
    return PiStore(str(path), frozen, policy)


@pytest.fixture
def team(frozen, tmp_path):
    host = setup(frozen, tmp_path / "team")
    try:
        for lane in (CONTRACT, CONSUMER):
            host.open_session(lane, "discovery")
        yield host
    finally:
        host.close()


def originals(host, session):
    results = [host.tool(session, side, "read_source", {"path": "app.py", "side": side}) for side in ("base", "head")]
    return {ref: data for result in results for ref, data in result["sources"].items()}


def record(id_, evidence, **extra):
    return {
        "work_id": id_,
        "reason": "Investigated arithmetic behavior",
        "observation": "The expression subtracts instead of adding",
        "outcome": "assessed",
        "evidence_ids": list(evidence),
        **extra,
    }


def checkpoint(host, identity, call="checkpoint"):
    return host.tool(identity, call, "finish_review", {"summary": "Saved this pass", "gaps": []})


def test_each_changed_file_is_stable_and_a_missing_side_or_tail_stays_partial(frozen, tmp_path):
    changes = [{"filename": f"six/items/part{i}.py", "status": "added"} for i in range(11)] + [
        {"filename": "app.py", "status": "modified"}
    ]
    manifest = {
        "version": 1,
        "repo": frozen.name,
        "base_sha": frozen.base,
        "head_sha": frozen.head,
        "file_list_complete": True,
        "files": changes,
    }
    state = GitSnapshot(str(frozen.root), frozen.base, frozen.head, frozen.name, manifest)
    host = setup(state, tmp_path / "team")
    try:
        host.open_session(CONTRACT, "discovery")
        host.open_session(CONSUMER, "discovery")
        items = host.investigation.items
        assert len(items) > 2
        assert set(path for changes in items.values() for path in changes) == set(state.changes)
        assert max(map(len, items.values())) <= 4
        id_ = host.investigation.by_path["app.py"]
        source = host.tool(CONTRACT, "head-only", "read_source", {"path": "app.py"})
        deliver(host, CONTRACT, source)
        with pytest.raises(ValueError, match="base:app.py"):
            host.tool(CONTRACT, "bad", "record_investigation", record(id_, source["sources"]))
        for lane in (CONTRACT, CONSUMER):
            checkpoint(host, lane)
        host.investigation.begin_closure()
        for lane in (CONTRACT, CONSUMER):
            checkpoint(host, lane, "finish")
        result = host.result()
        assert result["status"] == "partial"
        assert all(len(s["result"]["unassessed_items"]) == len(items) for s in result["sessions"])
    finally:
        host.close()
    restarted = setup(state, tmp_path / "team")
    try:
        assert restarted.investigation.items == items
        assert restarted.result() == result
    finally:
        restarted.close()


@pytest.mark.parametrize("mode", ["independent", "collaborative"])
def test_exchange_freezes_initial_facts_and_cannot_deliver_them_as_originals(frozen, tmp_path, mode):
    team = setup(frozen, tmp_path / "team", mode)
    try:
        for lane in (CONTRACT, CONSUMER):
            team.open_session(lane, "discovery")
        id_ = team.investigation.by_path["app.py"]
        old = originals(team, CONTRACT)
        deliver(team, CONTRACT, {"sources": old})
        fact = record(id_, old, observation="Independent contract fact")
        team.tool(CONTRACT, "record", "record_investigation", fact)
        args = {"view": "exchange", "work_id": id_}
        assert team.tool(CONSUMER, "early", "read_work", args)["peer_observations"] == []
        assert team.work_view(CONSUMER, view="sources")["total_sources"] == 0
        ref = next(iter(old))
        with pytest.raises(ValueError, match="unavailable to this session"):
            team.tool(CONSUMER, "foreign", "read_source", {"source_id": ref})
        team.tool(
            CONSUMER,
            "blocked",
            "record_investigation",
            record(id_, [], outcome="blocked", observation="", next_evidence="base contract"),
        )
        with pytest.raises(ValueError, match="both initial"):
            team.investigation.begin_closure()
        for lane in (CONTRACT, CONSUMER):
            checkpoint(team, lane)
        team.investigation.begin_closure()
        team.tool(CONTRACT, "post-barrier", "record_investigation", {**fact, "observation": "late fact"})
        page = team.tool(CONSUMER, "exchange", "read_work", args)
        observations = page["peer_observations"]
        if mode == "independent":
            assert not observations
            return
        assert len(observations) == 1 and observations[0]["observation"] == "Independent contract fact"
        assert {"reason", "outcome", "sources"}.isdisjoint(observations[0])
        read = team.tool(CONSUMER, "read-bound", "read_source", {"source_id": ref})
        deliver(team, CONSUMER, page)
        draft = {"candidate": CLAIM, "hypothesis": CAUSAL, "evidence_ids": [ref]}
        with pytest.raises(ValueError, match="not actually delivered"):
            team.tool(CONSUMER, "no-exposure", "submit_candidate", draft)
        echoed = {"messages": [{"role": "assistant", "content": [{"type": "text", "text": json.dumps(read)}]}]}
        req = team.reserve(CONSUMER, echoed, 1024)
        team.receipt(req["id"], {"stopReason": "stop"}, {"total_tokens": 500})
        with pytest.raises(ValueError, match="not actually delivered"):
            team.tool(CONSUMER, "copied-original", "submit_candidate", draft)
        deliver(team, CONSUMER, read)
        assert team.tool(CONSUMER, "candidate", "submit_candidate", draft)["saved"]
    finally:
        team.close()


def test_candidate_question_handoff_and_feedback_are_owned_by_work_item(team):
    id_ = team.investigation.by_path["app.py"]
    for lane in (CONTRACT, CONSUMER):
        team.tool(
            lane,
            "question",
            "save_question",
            {
                "key": "trigger",
                "work_id": id_,
                "question": f"{lane}: what input reaches this?",
                "next_evidence": "caller",
            },
        )
    source = originals(team, CONTRACT)
    deliver(team, CONTRACT, {"sources": source})
    proposal = team.tool(
        CONTRACT,
        "proposal",
        "submit_candidate",
        {"candidate": CLAIM, "hypothesis": CAUSAL, "evidence_ids": list(source), "question_key": "trigger"},
    )
    assert team.work_view(CONTRACT)["unresolved_questions"] == 0
    assert team.work_view(CONSUMER)["unresolved_questions"] == 1
    assert team.work_view(CONSUMER)["candidates"] == []
    id_candidate = proposal["candidate_id"]
    verifier = team.verification_identity(id_candidate)
    team.open_session(verifier, "verification", id_candidate)
    assert team.work_view(verifier)["note"].startswith("Independent verification")
    with pytest.raises(ValueError, match="only to its discovery"):
        team.tool(verifier, "foreign", "read_work", {"view": "exchange", "work_id": id_})
    deliver(team, verifier, {"sources": source})
    team.tool(
        verifier,
        "verdict",
        "record_verdict",
        {
            "outcome": "needs_evidence",
            "reason": "The entry input is unknown",
            "citations": [],
            "missing_evidence": ["actual caller constraint"],
        },
    )
    for lane in (CONTRACT, CONSUMER):
        checkpoint(team, lane)
    team.investigation.begin_closure()
    args = {"view": "feedback", "work_id": id_}
    assert team.tool(CONSUMER, "lookup", "read_work", args)["feedback"] == []
    feedback = team.tool(CONTRACT, "lookup", "read_work", args)["feedback"]
    assert feedback[0]["candidate_id"] == id_candidate
    assert feedback[0]["missing_evidence"] == ["actual caller constraint"]
    for lane in (CONTRACT, CONSUMER):
        checkpoint(team, lane, "finish")
    assert team.result()["status"] == "partial"
    assert team.result()["review_comments"] == []


def test_budget_preserves_both_perspectives_and_unknown_admission_stays_charged(team):
    def reserve(lane, n):
        return team.reserve(lane, {"messages": [{"role": "user", "content": f"request {n}"}]}, 1024)

    first = reserve(CONTRACT, 0)
    other = reserve(CONSUMER, 0)
    assert team.usage()["uncertain_requests"] == 2 and not team.orphaned_request()
    team.receipt(first["id"], {"stopReason": "stop"}, {"total_tokens": 1000})
    team.receipt(other["id"], {"stopReason": "stop"}, {"total_tokens": 1000})
    for index in range(1, 13):
        req = reserve(CONTRACT, index)
        team.receipt(req["id"], {"stopReason": "stop"}, {"total_tokens": 1000})
    assert "paused" in reserve(CONTRACT, 13)
    assert team.investigation.phase(CONTRACT) == "checkpoint"
    checkpoint(team, CONSUMER)
    team.investigation.begin_closure()
    resumed = reserve(CONTRACT, 13)
    team.abandon_request(resumed["id"])
    assert team.orphaned_request() and team.usage()["uncertain_requests"] == 1
    assert team.usage()["charged_tokens"] > team.usage()["known_tokens"]
    with pytest.raises(ValueError, match="unknown outcome"):
        reserve(CONSUMER, 1)


def test_repeated_reads_yield_a_durable_initial_checkpoint(team):
    for step in range(4):
        call_id = str(step)
        team.tool(CONTRACT, call_id, "read_source", {"path": "app.py"})
        result = team.after_turn(CONTRACT, [call_id])
        assert result == {"stopped": step == 3}
        assert team.after_turn(CONTRACT, [call_id]) == result
    result = team.investigation.initial_result(CONTRACT)
    assert "Three tool batches" in result["gaps"][0]
    assert result["unassessed_items"]
    assert not team.session(CONTRACT)["terminal"]


def test_empty_blob_counts_as_no_lines_but_an_unreadable_change_stays_unassessed(frozen, tmp_path):
    def git(*args):
        return subprocess.check_output(["git", "-c", "commit.gpgsign=false", *args], cwd=frozen.root).decode().strip()

    (frozen.root / "marker.py").write_bytes(b"")
    (frozen.root / "assets").mkdir()
    (frozen.root / "assets/payload.bin").write_bytes(b"A\x00B")
    git("add", "marker.py", "assets/payload.bin")
    git("commit", "-qm", "add marker and binary")
    state = GitSnapshot(str(frozen.root), frozen.head, git("rev-parse", "HEAD"), frozen.name)
    host = setup(state, tmp_path / "opaque-items")
    try:
        host.open_session(CONTRACT, "discovery")
        receipt = host.tool(CONTRACT, "marker", "read_source", {"path": "marker.py"})
        assert receipt["empty_blob"] == {"path": "marker.py", "side": "head"}
        assert "sources" not in receipt
        item = host.investigation.by_path["marker.py"]
        assessment = host.tool(CONTRACT, "marker-assessment", "record_investigation", record(item, []))
        assert assessment["empty_sides"] == [receipt["empty_blob"]]
        binary = host.investigation.by_path["assets/payload.bin"]
        with pytest.raises(ValueError, match="head:assets/payload.bin"):
            host.tool(CONTRACT, "binary-assessment", "record_investigation", record(binary, []))
        assert [gap["work_id"] for gap in host.investigation.gaps(CONTRACT)] == [binary]
    finally:
        host.close()
