"""Behavioral contracts for investigation, external evidence and revision delivery."""

import hashlib
import io
import json
import os
import subprocess
import tarfile

import pytest
import test_pi_host as fixtures

from reviewforge.core.candidate_evidence import EvidencePacket
from reviewforge.pi_host import dependencies
from reviewforge.pi_host.evidence import validate_packet
from reviewforge.pi_host.probes import ProbeRunner
from reviewforge.pi_host.snapshot import GitSnapshot
from reviewforge.pi_host.store import PiStore

frozen = fixtures.frozen
store = fixtures.store
deliver = fixtures.deliver
propose = fixtures.propose


def commit(snap, files):
    for name, text in files.items():
        target = snap.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    subprocess.check_call(["git", "add", "."], cwd=snap.root)
    subprocess.check_call(["git", "-c", "commit.gpgsign=false", "commit", "-qm", "fixture relations"], cwd=snap.root)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=snap.root).decode().strip()
    return GitSnapshot(str(snap.root), snap.head, head, snap.name)


def test_related_resolves_import_alias_and_distinguishes_callers_from_tests(frozen):
    snap = commit(
        frozen,
        {
            "logic.py": "def compute(x):\n    return x - 1\n",
            "consumer.py": "from logic import compute as adjust\n\ndef render():\n    return adjust(3)\n",
            "tests/test_logic.py": "from logic import compute\n\ndef test_compute():\n    assert compute(3) == 2\n",
        },
    )
    definition = snap.related(
        "adjust", "Which definition does the alias call?", relation="definition", anchor_path="consumer.py"
    )
    assert next(iter(definition["sources"].values()))["path"] == "logic.py"
    assert definition["relations"][0]["resolution"] == "named-definition"
    callers = snap.related("adjust", "What precondition does the caller establish?", relation="callers")
    assert {s["path"] for s in callers["sources"].values()} == {"consumer.py"}
    assert callers["relations"][0]["resolution"] == "approximate-reference"
    tests = snap.related("compute", "Which assertions constrain the return?", relation="tests")
    assert {s["path"] for s in tests["sources"].values()} == {"tests/test_logic.py"}
    assert not tests["complete"]


def test_relationship_reads_the_requested_side_and_exposes_dynamic_uncertainty(frozen):
    snap = commit(frozen, {"registry.py": "registry.register(total)\n"})
    base = snap.related("total", "What was its previous result?", side="base", relation="definition")
    assert all(s["side"] == "base" and s["sha"] == snap.base for s in base["sources"].values())
    registrations = snap.related("total", "Can a plugin reach this handler?", relation="registration")
    assert registrations["sources"]
    assert registrations["unresolved"]
    assert registrations["relations"][0]["resolution"] == "approximate-reference"


def test_search_modes_and_pagination_do_not_silently_turn_regex_into_absence(frozen):
    snap = commit(frozen, {f"files/part{i}.py": f"item_{i} = total\n" for i in range(45)})
    assert not snap.search("total|value")["matches"]
    assert snap.search("total|value", mode="regex")["matches"]
    first = snap.search("total")
    second = snap.search("total", offset=first["next_offset"])
    assert len(first["matches"]) == 40 and second["matches"]
    assert not (
        {(x["path"], x["line"]) for x in first["matches"]} & {(x["path"], x["line"]) for x in second["matches"]}
    )
    assert first["search_complete"] is False
    with pytest.raises(ValueError, match="regular expressions"):
        snap.search("[", mode="regex")


def test_question_focus_preserves_previous_work_and_reads_attach_without_bookkeeping(store):
    first = {
        "key": "result",
        "question": "Does the changed result violate the caller?",
        "next_evidence": "caller input",
        "next_action": "read caller",
    }
    store.tool("discovery", "q1", "save_question", first)
    read = store.tool("discovery", "source", "read_source", {"path": "app.py"})
    assert read["work"]["questions"][0]["action_count"] == 1
    store.tool(
        "discovery",
        "checkpoint",
        "save_question",
        {**first, "progress": "Expression changed; caller remains unknown", "next_evidence": "actual caller guard"},
    )
    store.tool(
        "discovery",
        "q2",
        "save_question",
        {"key": "other", "question": "What happens on an exceptional path?", "next_evidence": "exception consumer"},
    )
    view = store.work_view()
    assert view["active_question"] == "other" and view["unresolved_questions"] == 2
    assert view["questions"][0]["progress"].startswith("Expression changed")
    assert view["questions"][0]["recent_actions"][0]["source_ids"] == list(read["sources"])
    store.tool(
        "discovery",
        "blocked",
        "resolve_question",
        {
            "key": "other",
            "reason": "Consumer is in an unavailable external deployment",
            "outcome": "blocked",
            "evidence_ids": [],
            "next_evidence": "deployment caller source",
        },
    )
    assert store.work_view()["unresolved_questions"] == 2
    assert store.work_view()["questions"][1]["state"] == "blocked"
    store.tool(
        "discovery",
        "finish",
        "finish_review",
        {"summary": "Source read; two facts remain unavailable", "gaps": ["actual caller guards"]},
    )
    assert store.result()["status"] == "partial"


def test_compaction_summary_cannot_reuse_old_exposure_without_original_delivery(store):
    source = store.tool("discovery", "source", "read_source", {"path": "app.py"})
    deliver(store, "discovery", source)
    ref = next(iter(source["sources"]))
    context = {"messages": [{"role": "compactionSummary", "summary": json.dumps(source)}]}
    request = store.reserve("discovery", context, 1024, context_epoch="new-compaction")
    store.receipt(request["id"], {"stopReason": "toolUse"}, {"total_tokens": 100})
    candidate = {
        "candidate": {
            "file": "app.py",
            "line": 2,
            "severity": "warning",
            "category": "correctness",
            "message": "Changed result",
        },
        "evidence_ids": [ref],
    }
    with pytest.raises(ValueError, match="actually delivered"):
        store.tool("discovery", "stale", "submit_candidate", candidate)
    reread = store.tool("discovery", "reread", "read_source", {"source_id": ref})
    request = store.reserve(
        "discovery",
        {"messages": [{"role": "toolResult", "content": json.dumps(reread)}]},
        1024,
        context_epoch="new-compaction",
    )
    store.receipt(request["id"], {"stopReason": "toolUse"}, {"total_tokens": 100})
    assert store.tool("discovery", "supported", "submit_candidate", candidate)["saved"]


def test_verifier_cannot_read_discovery_work_notes(store):
    store.tool(
        "discovery",
        "q",
        "save_question",
        {"key": "secret-hypothesis", "question": "Private speculative reasoning", "next_evidence": "caller"},
    )
    candidate, _ = propose(store)
    name = store.verification_identity(candidate)
    opened = store.open_session(name, "verification", candidate)
    assert "Private speculative reasoning" not in json.dumps(opened)
    assert "Private speculative reasoning" not in json.dumps(store.work_view(name))
    assert "Private speculative reasoning" not in json.dumps(store.tool(name, "peek", "read_work", {}))


def test_corrected_comment_needs_new_revision_and_independent_approval(store):
    candidate, refs = propose(store)
    old_session = store.verification_identity(candidate)
    opened = store.open_session(old_session, "verification", candidate)
    deliver(store, old_session, opened["initial"])
    citation = {"source_id": refs[0], "start_line": 2, "end_line": 2}
    with pytest.raises(ValueError, match="current claim digest"):
        store.tool(
            old_session,
            "narrow-approval",
            "record_verdict",
            {
                "outcome": "confirmed",
                "reason": "Only input 1 is established",
                "approval": {**opened["initial"]["approval"], "claim_sha256": "0" * 64},
                "citations": [citation],
                "missing_evidence": [],
            },
        )
    store.tool(
        old_session,
        "correction",
        "record_verdict",
        {
            "outcome": "revise",
            "reason": "Use input one returning zero; do not assert all positive results are negative",
            "citations": [citation],
            "missing_evidence": [],
        },
    )
    assert store.result()["review_comments"] == []
    old = store.finding(candidate)
    raw = {k: old.to_dict()[k] for k in ("file", "line", "severity", "category", "message")}
    with pytest.raises(ValueError, match="unchanged claim"):
        store.tool(
            "discovery",
            "retry",
            "revise_candidate",
            {"candidate_id": candidate, "revision": 1, "reason": "Try again", "candidate": raw, "evidence_ids": refs},
        )
    raw["message"] = "Input one now returns zero instead of two."
    revised = store.tool(
        "discovery",
        "revise",
        "revise_candidate",
        {
            "candidate_id": candidate,
            "revision": 1,
            "reason": "Correct the overbroad example",
            "candidate": raw,
            "evidence_ids": refs,
        },
    )
    assert revised["revision"] == 2
    new_session = store.verification_identity(candidate)
    assert new_session != old_session
    opened = store.open_session(new_session, "verification", candidate)
    deliver(store, new_session, opened["initial"])
    with pytest.raises(ValueError, match="current claim digest"):
        store.tool(
            new_session,
            "stale-approval",
            "record_verdict",
            {
                "outcome": "confirmed",
                "approval": {**opened["initial"]["approval"], "revision": 1},
                "reason": "The previous draft was approved",
                "citations": [citation],
                "missing_evidence": [],
            },
        )
    store.tool(
        new_session,
        "approve",
        "record_verdict",
        {
            "outcome": "confirmed",
            "reason": "Exact input and result follow from the original",
            "approval": opened["initial"]["approval"],
            "citations": [citation],
            "missing_evidence": [],
        },
    )
    store.tool("discovery", "finish", "finish_review", {"summary": "Corrected draft approved", "gaps": []})
    assert store.result()["status"] == "completed"
    assert store.result()["review_comments"][0]["body"] == raw["message"]
    assert store.db.execute("SELECT count(*) FROM revision_history").fetchone()[0] == 1


def test_approval_reference_binds_public_wording_severity_and_suggestion(store):
    identity, refs = propose(store)
    session = store.verification_identity(identity)
    opened = store.open_session(session, "verification", identity)
    deliver(store, session, opened["initial"])
    reference = opened["initial"]["approval"]
    view = store.tool(session, "approval-index", "read_work", {"view": "approval"})
    assert view["approval"] == reference
    assert view["message"] == store.finding(identity).message
    assert "text" not in view and not store.sources_in(view)
    before = store.finding(identity)
    original = before.to_dict()
    for field, changed in [
        ("message", "Narrower replacement"),
        ("severity", "error"),
        ("suggestion", "Different proposed fix"),
    ]:
        altered = dict(original)
        altered[field] = changed
        store._store_finding(type(before)(**altered))
        with pytest.raises(ValueError, match="current claim digest"):
            store.tool(
                session,
                "changed-" + field,
                "record_verdict",
                {
                    "outcome": "confirmed",
                    "approval": reference,
                    "reason": "Approving the previous draft",
                    "citations": [{"source_id": refs[0], "start_line": 2, "end_line": 2}],
                    "missing_evidence": [],
                },
            )
        store._store_finding(type(before)(**original))


def source_archive(files):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for name, text in files.items():
            encoded = text.encode()
            item = tarfile.TarInfo(name)
            item.size = len(encoded)
            archive.addfile(item, io.BytesIO(encoded))
    return raw.getvalue()


def test_exact_dependency_artifact_is_independently_delivered_and_never_a_git_blob(frozen, tmp_path, monkeypatch):
    snap = commit(frozen, {"requirements.txt": "fixture-dep==1.2.3\n"})
    raw = source_archive({"fixture-dep-1.2.3/fixture_dep.py": "def clamp(x):\n    return max(0, x)\n"})
    calls = []

    def registry(url):
        calls.append(url)
        if url.endswith("/json"):
            return json.dumps(
                {
                    "urls": [
                        {
                            "packagetype": "sdist",
                            "url": "https://files.pythonhosted.org/fixture.tar.gz",
                            "digests": {"sha256": hashlib.sha256(raw).hexdigest()},
                        }
                    ]
                }
            ).encode()
        return raw

    monkeypatch.setattr(dependencies, "download", registry)
    with_store = PiStore(
        str(tmp_path / "external"), snap, {"max_requests": 40, "max_tokens": 320000, "max_output_tokens": 8192}
    )
    try:
        with_store.open_session("discovery", "discovery")
        evidence = with_store.tool(
            "discovery",
            "dep",
            "read_dependency",
            {"ecosystem": "pypi", "package": "fixture-dep", "version": "1.2.3", "path": "fixture_dep.py"},
        )
        assert len(calls) == 2
        deliver(with_store, "discovery", evidence)
        proposed = with_store.tool(
            "discovery",
            "candidate",
            "submit_candidate",
            {
                "candidate": {
                    "file": "requirements.txt",
                    "line": 1,
                    "severity": "warning",
                    "category": "correctness",
                    "message": "The caller passes a value outside the dependency contract",
                },
                "evidence_ids": list(evidence["sources"]),
            },
        )
        finding = with_store.finding(proposed["candidate_id"])
        validate_packet(finding.evidence, snap.state)
        assert any(s["repo"].startswith("artifact:dependency:") for s in finding.evidence["sources"].values())
        with pytest.raises(ValueError):
            EvidencePacket.model_validate(finding.evidence)
        independent = with_store.open_session(with_store.verification_identity(finding.id), "verification", finding.id)
        assert independent["initial"]["evidence"]["artifacts"]
        with pytest.raises(ValueError, match="exact dependency version"):
            with_store.dependencies.read("pypi", "fixture-dep", "9.9.9")
        with_store.dependencies.read("pypi", "fixture-dep", "1.2.3", "fixture_dep.py")
        assert len(calls) == 2
    finally:
        with_store.close()


def test_registry_integrity_and_archive_paths_are_enforced(tmp_path, frozen, monkeypatch):
    source = dependencies.DependencySources(tmp_path, frozen)
    monkeypatch.setattr(
        dependencies,
        "download",
        lambda url: (
            json.dumps(
                {
                    "urls": [
                        {
                            "packagetype": "sdist",
                            "url": "https://files.pythonhosted.org/f.tar.gz",
                            "digests": {"sha256": "0" * 64},
                        }
                    ]
                }
            ).encode()
            if url.endswith("json")
            else b"altered bytes"
        ),
    )
    with pytest.raises(ValueError, match="checksum mismatch"):
        source.fetch("pypi", "fixture", "1.0")
    with pytest.raises(ValueError, match="unsafe path"):
        dependencies.unpack(source_archive({"../escape.py": "bad"}), "tar")


def test_old_binding_rejection_does_not_add_tables_or_modify_database(store):
    store.db.execute("UPDATE run SET binding='old frozen runtime'")
    before = (store.directory / "review.sqlite").read_bytes()
    with pytest.raises(ValueError, match="changed"):
        PiStore(str(store.directory), store.snapshot, store.policy)
    assert (store.directory / "review.sqlite").read_bytes() == before


def test_work_pagination_recovers_original_queries_after_recent_history_is_gone(store):
    store.tool(
        "discovery",
        "q",
        "save_question",
        {"key": "contract", "question": "Which caller establishes the range?", "next_evidence": "caller guards"},
    )
    for number in range(10):
        store.tool(
            "discovery", f"read-{number}", "read_source", {"path": "app.py", "side": "base" if number % 2 else "head"}
        )
    assert len(store.work_view()["questions"][0]["recent_actions"]) == 3
    first = store.tool("discovery", "history", "read_work", {"question_key": "contract"})
    second = store.tool("discovery", "tail", "read_work", {"question_key": "contract", "offset": first["next_offset"]})
    assert first["total_actions"] == 10 and len(first["actions"]) == 8 and len(second["actions"]) == 2
    assert first["actions"][0]["query"] == {"path": "app.py", "side": "head"}
    assert {record["side"] for record in first["original_navigation"].values()} == {"base", "head"}
    assert first["navigation_only"]


def test_resolved_question_cannot_be_silently_replaced_or_marked_blocked(store):
    store.tool(
        "discovery",
        "q",
        "save_question",
        {"key": "return", "question": "Which expression is used?", "next_evidence": "app source"},
    )
    source = store.tool("discovery", "source", "read_source", {"path": "app.py"})
    deliver(store, "discovery", source)
    store.tool(
        "discovery",
        "done",
        "resolve_question",
        {"key": "return", "reason": "The source uses subtraction", "evidence_ids": list(source["sources"])},
    )
    with pytest.raises(ValueError, match="immutable"):
        store.tool(
            "discovery",
            "overwrite",
            "resolve_question",
            {
                "key": "return",
                "reason": "Actually unknown",
                "outcome": "blocked",
                "next_evidence": "other source",
                "evidence_ids": [],
            },
        )
    assert store.work_view()["unresolved_questions"] == 0


def test_lock_excerpt_selects_the_actual_package_block_in_a_nested_project(frozen, tmp_path):
    lock = (
        'version = 1\n\n[[package]]\nname = "other"\nversion = "0.1"\ndependencies = [{ name = "wanted" }]\n'
        + "\n# filler\n" * 30
        + '\n[[package]]\nname = "wanted"\nversion = "2.3.4"\n'
    )
    snap = commit(frozen, {"sub/uv.lock": lock})
    original = dependencies.DependencySources(tmp_path, snap).locked("pypi", "wanted", "2.3.4", "head", "sub/uv.lock")
    text = next(iter(original["sources"].values()))["text"]
    assert 'name = "wanted"' in text and 'version = "2.3.4"' in text
    with pytest.raises(ValueError, match="exact dependency version"):
        dependencies.DependencySources(tmp_path, snap).locked("pypi", "wanted", "0.1", "head", "sub/uv.lock")


def test_interrupted_probe_keeps_unknown_intent_and_never_reexecutes(frozen, tmp_path, monkeypatch):
    runner = ProbeRunner(tmp_path, frozen, {"python": "sha256:" + "a" * 64})
    frozen.text("app.py")  # Only interrupt container dispatch, after fixed Git inputs have been read.
    calls = []

    def interrupted(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("simulated host process loss after durable intent")

    monkeypatch.setattr(subprocess, "Popen", interrupted)
    with pytest.raises(RuntimeError, match="process loss"):
        runner.run("python", "print('observation')", ["app.py"])
    result = runner.run("python", "print('observation')", ["app.py"])
    assert len(calls) == 1 and result["available"] is False
    assert "unknown" in result["missing_fact"]


@pytest.mark.skipif(
    not os.environ.get("REVIEWFORGE_TEST_PROBE_IMAGE"), reason="immutable isolated runtime not configured"
)
def test_real_probe_is_offline_readonly_and_has_stable_receipts_across_both_sides(frozen, tmp_path, monkeypatch):
    runner = ProbeRunner(tmp_path, frozen, {"python": os.environ["REVIEWFORGE_TEST_PROBE_IMAGE"]})
    monkeypatch.setenv("REVIEWFORGE_PROBE_SENTINEL", "host-only-fixture")
    program = """import json, os, socket
from app import total
try:
    open('/work/repo/app.py', 'w').write('mutated')
    readonly = False
except OSError:
    readonly = True
s = socket.socket()
s.settimeout(0.25)
offline = s.connect_ex(('1.1.1.1', 80)) != 0
s.close()
print(json.dumps({'value': total(1), 'readonly': readonly, 'offline': offline,
 'no_host_env': 'REVIEWFORGE_PROBE_SENTINEL' not in os.environ,
 'no_docker_socket': not os.path.exists('/var/run/docker.sock')}))
"""
    for side, expected in [("base", 2), ("head", 0)]:
        result = runner.run("python", program, ["app.py"], side)
        receipt = json.loads(next(iter(result["sources"].values()))["text"])
        assert receipt["status"] == "exited" and receipt["exit_code"] == 0, receipt
        assert json.loads(receipt["output"]) == {
            "value": expected,
            "readonly": True,
            "offline": True,
            "no_host_env": True,
            "no_docker_socket": True,
        }
        path = tmp_path / "probe-artifacts" / result["probe_id"] / "result.json"
        before = path.stat().st_mtime_ns
        assert runner.run("python", program, ["app.py"], side) == result
        assert path.stat().st_mtime_ns == before
    limited = runner.run("python", "print('x' * 100000)")
    receipt = json.loads(next(iter(limited["sources"].values()))["text"])
    assert limited["status"] == "output_limit" and receipt["output_truncated"]
