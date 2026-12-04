import json
import subprocess

import pytest

from reviewforge.pi_host.__main__ import RunLock
from reviewforge.pi_host.snapshot import GitSnapshot
from reviewforge.pi_host.store import PiStore


@pytest.fixture
def frozen(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-c", "commit.gpgsign=false", *args], cwd=repo).decode().strip()

    git("init", "-q")
    git("config", "user.name", "ReviewForge fixture")
    git("config", "user.email", "fixture@example.test")
    (repo / "app.py").write_text("def total(value):\n    return value + 1\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "before")
    base = git("rev-parse", "HEAD")
    (repo / "app.py").write_text("def total(value):\n    return value - 1\n", encoding="utf-8")
    git("commit", "-qam", "after")
    head = git("rev-parse", "HEAD")
    return GitSnapshot(str(repo), base, head, "fixture/repo")


@pytest.fixture
def store(frozen, tmp_path):
    result = PiStore(
        str(tmp_path / "state"),
        frozen,
        {
            "model": "deepseek-v4.1-flash",
            "endpoint": "https://opencode.ai/inference/go/openai/v1",
            "max_requests": 48,
            "max_tokens": 320000,
            "max_output_tokens": 8192,
        },
    )
    result.open_session("discovery", "discovery")
    yield result
    result.close()


def deliver(store, session, payload):
    request = store.reserve(session, {"messages": [{"role": "toolResult", "content": json.dumps(payload)}]}, 1024)
    store.receipt(request["id"], {"stopReason": "toolUse", "content": []}, {"total_tokens": 1000, "prompt_tokens": 500})
    return request


def propose(store):
    source = store.tool("discovery", "read", "read_source", {"path": "app.py"})
    deliver(store, "discovery", source)
    refs = list(source["sources"])
    candidate = {
        "file": "app.py",
        "line": 2,
        "severity": "warning",
        "category": "correctness",
        "message": "Positive totals become negative.",
    }
    receipt = store.tool("discovery", "proposal", "submit_candidate", {"candidate": candidate, "evidence_ids": refs})
    return receipt["candidate_id"], refs


def test_snapshot_ignores_dirty_worktree_and_uses_fixed_objects(frozen):
    (frozen.root / "app.py").write_text("UNCOMMITTED AND UNTRUSTED", encoding="utf-8")
    assert "value - 1" in frozen.text("app.py")
    assert "value + 1" in frozen.text("app.py", "base")
    assert frozen.diff()["omitted_lines"] == 0
    assert frozen.search("total")["matches"][0]["path"] == "app.py"
    assert frozen.related("total", "What is the return contract?")["sources"]
    with pytest.raises(ValueError):
        frozen.read("../outside.py")
    with pytest.raises(ValueError):
        frozen.read("app.py", "working-tree")


def test_declared_pr_scope_excludes_base_branch_advances_but_retains_originals(frozen, tmp_path):
    repo = frozen.root
    subprocess.check_call(["git", "checkout", "--detach", frozen.base], cwd=repo)
    (repo / "unrelated.py").write_text("BASE_BRANCH_ONLY = True\n", encoding="utf-8")
    subprocess.check_call(["git", "add", "."], cwd=repo)
    subprocess.check_call(["git", "-c", "commit.gpgsign=false", "commit", "-qm", "advance base"], cwd=repo)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo).decode().strip()
    raw = GitSnapshot(str(repo), base, frozen.head, "fixture/repo")
    assert set(raw.changes) == {"app.py", "unrelated.py"}
    manifest = {
        "version": 1,
        "repo": "fixture/repo",
        "base_sha": base,
        "head_sha": frozen.head,
        "file_list_complete": True,
        "files": [
            {
                "filename": "app.py",
                "status": "modified",
                "patch": "@@ -2 +2 @@\n-    return value + 1\n+    return value - 1",
            }
        ],
    }
    scoped = GitSnapshot(str(repo), base, frozen.head, "fixture/repo", change_manifest=manifest)
    assert set(scoped.changes) == {"app.py"}
    assert "unrelated.py" not in scoped.diff()["diff"]
    assert "BASE_BRANCH_ONLY" in scoped.text("unrelated.py", "base")
    assert scoped.text("app.py", "head") == frozen.text("app.py", "head")
    assert scoped.manifest()["change_scope"]["kind"] == "declared-pr"
    original = PiStore(str(tmp_path / "bound"), scoped, {})
    original.close()
    modified = {**manifest, "files": [{**manifest["files"][0], "patch": "different navigation"}]}
    with pytest.raises(ValueError, match="changed"):
        PiStore(str(tmp_path / "bound"), GitSnapshot(str(repo), base, frozen.head, "fixture/repo", modified), {})


@pytest.mark.parametrize(
    "change",
    [
        {"base_sha": "f" * 40},
        {"file_list_complete": False},
        {"files": [{"filename": "../outside.py", "status": "modified"}]},
        {"files": [{"filename": "app.py", "status": "modified"}, {"filename": "app.py", "status": "modified"}]},
    ],
)
def test_declared_pr_scope_rejects_changed_identity_incomplete_or_invalid_paths(frozen, change):
    manifest = {
        "version": 1,
        "repo": "fixture/repo",
        "base_sha": frozen.base,
        "head_sha": frozen.head,
        "file_list_complete": True,
        "files": [{"filename": "app.py", "status": "modified"}],
    }
    with pytest.raises(ValueError):
        GitSnapshot(str(frozen.root), frozen.base, frozen.head, "fixture/repo", {**manifest, **change})


def test_same_batch_original_cannot_support_a_candidate(store):
    source = store.tool("discovery", "read", "read_source", {"path": "app.py"})
    args = {
        "candidate": {
            "file": "app.py",
            "line": 2,
            "message": "A concrete wrong result",
            "severity": "warning",
            "category": "correctness",
        },
        "evidence_ids": list(source["sources"]),
    }
    with pytest.raises(ValueError, match="actually delivered"):
        store.tool("discovery", "premature", "submit_candidate", args)
    deliver(store, "discovery", source)
    assert store.tool("discovery", "supported", "submit_candidate", args)["saved"]


def test_independent_verifier_needs_its_own_originals_and_approval_is_version_bound(store):
    identity, refs = propose(store)
    session = "verify-" + identity
    opened = store.open_session(session, "verification", identity)
    verdict = {
        "outcome": "confirmed",
        "approved_comment": store.finding(identity).message,
        "reason": "The changed expression reverses the required adjustment.",
        "citations": [{"source_id": refs[0], "start_line": 2, "end_line": 2}],
        "missing_evidence": [],
    }
    with pytest.raises(ValueError, match="actually delivered"):
        store.tool(session, "early", "record_verdict", verdict)
    deliver(store, session, opened["initial"])
    store.tool(session, "decision", "record_verdict", verdict)
    assert len(store.result()["review_comments"]) == 1
    finding = store.finding(identity)
    finding.message = "An unrelated expanded assertion"
    store._store_finding(finding)
    with pytest.raises(ValueError, match="same revision"):
        store.result()


def test_unknown_request_stays_reserved_and_complete_response_replays_without_writes(store):
    context = {"messages": [{"role": "user", "content": "check"}]}
    request = store.reserve("discovery", context, 1024)
    with pytest.raises(ValueError, match="unknown outcome"):
        store.reserve("discovery", context, 1024)
    with pytest.raises(ValueError, match="unknown outcome"):
        store.reserve("discovery", {"messages": ["a changed prompt cannot bypass uncertainty"]}, 1024)
    assert store.usage()["uncertain_requests"] == 1
    assert store.usage()["charged_tokens"] > 1024
    response = {"stopReason": "stop", "content": [{"type": "text", "text": "saved"}]}
    store.receipt(request["id"], response, {"total_tokens": 100})
    before = store.db.total_changes
    assert store.reserve("discovery", context, 1024)["response"] == response
    assert store.db.total_changes == before
    assert store.usage()["charged_tokens"] == 100


def test_roles_cannot_override_candidate_state_or_publish(store):
    with pytest.raises(ValueError, match="unavailable"):
        store.tool("discovery", "bad", "record_verdict", {})
    with pytest.raises(ValueError, match="unavailable"):
        store.tool("discovery", "bad2", "post_comment", {})
    source = store.tool("discovery", "read", "read_source", {"path": "app.py"})
    deliver(store, "discovery", source)
    with pytest.raises(ValueError, match="advertised schema"):
        store.tool(
            "discovery",
            "inject",
            "submit_candidate",
            {
                "candidate": {"file": "app.py", "line": 2, "message": "x", "status": "confirmed"},
                "evidence_ids": list(source["sources"]),
            },
        )


def test_tool_receipt_replays_without_reexecution_and_open_questions_keep_partial(store):
    args = {"key": "contract", "question": "Does the caller require positive totals?", "next_evidence": "caller.py"}
    result = store.tool("discovery", "question", "save_question", args)
    before = store.db.total_changes
    assert store.tool("discovery", "question", "save_question", args) == result
    assert store.db.total_changes == before
    with pytest.raises(ValueError, match="reused"):
        store.tool("discovery", "question", "save_question", {**args, "question": "different"})
    store.tool("discovery", "finish", "finish_review", {"summary": "Originals read; caller still missing.", "gaps": []})
    assert store.result()["status"] == "partial"


@pytest.mark.parametrize("outcome", ["confirmed", "refuted", "withheld"])
def test_completed_decisions_reject_unresolved_facts(store, outcome):
    identity, refs = propose(store)
    session = "verify-" + identity
    opened = store.open_session(session, "verification", identity)
    deliver(store, session, opened["initial"])
    with pytest.raises(ValueError, match="missing facts"):
        store.tool(
            session,
            "bad",
            "record_verdict",
            {"outcome": outcome, "reason": "Not decided", "missing_evidence": ["caller contract"], "citations": []},
        )


def test_changed_binding_is_rejected_and_actual_overrun_stops_next_request(store):
    context = {"messages": []}
    request = store.reserve("discovery", context, 1024)
    store.receipt(request["id"], {"stopReason": "stop"}, {"total_tokens": 400000})
    with pytest.raises(ValueError, match="budget"):
        store.reserve("discovery", {"messages": ["another"]}, 1024)
    with pytest.raises(ValueError, match="changed"):
        PiStore(str(store.directory), store.snapshot, {**store.policy, "max_requests": 100})


def test_snapshot_rename_and_deletion_preserve_both_fixed_paths(frozen):
    repo = frozen.root

    def git(*args):
        return subprocess.check_output(["git", "-c", "commit.gpgsign=false", *args], cwd=repo).decode().strip()

    (repo / "removed.py").write_text("def removed():\n    return 7\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "before rename")
    base = git("rev-parse", "HEAD")
    git("mv", "app.py", "renamed.py")
    git("rm", "removed.py")
    git("commit", "-qm", "rename and remove")
    snap = GitSnapshot(str(repo), base, git("rev-parse", "HEAD"))
    assert snap.changes["renamed.py"]["base_path"] == "app.py"
    assert snap.changes["removed.py"]["status"] == "D"
    assert snap.text("app.py", "base") == snap.text("renamed.py", "head")
    assert "return 7" in snap.text("removed.py", "base")
    with pytest.raises(ValueError):
        snap.text("removed.py", "head")
    assert "rename to renamed.py" in snap.diff("renamed.py")["diff"]


def test_source_windows_report_truncation_and_tail_is_readable(frozen):
    (frozen.root / "long.py").write_text("".join(f"row_{i} = {i}\n" for i in range(1, 602)), encoding="utf-8")
    subprocess.check_call(["git", "add", "."], cwd=frozen.root)
    subprocess.check_call(["git", "-c", "commit.gpgsign=false", "commit", "-qm", "long source"], cwd=frozen.root)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=frozen.root).decode().strip()
    snap = GitSnapshot(str(frozen.root), frozen.head, head)
    first = snap.read("long.py")
    assert first["read_scope"] == {"requested_end": 601, "file_end": 601, "delivered_end": 300, "complete": False}
    tail = snap.read("long.py", start=600)
    assert tail["read_scope"]["complete"] is True
    assert "row_601 = 601" in next(iter(tail["sources"].values()))["text"]
    assert snap.read("long.py", start=600, end=1000)["read_scope"]["complete"] is True


def test_related_preserves_successes_when_one_original_is_unreadable(frozen):
    (frozen.root / "bad.py").write_bytes(b"total = '\xff'\n")
    subprocess.check_call(["git", "add", "."], cwd=frozen.root)
    subprocess.check_call(["git", "-c", "commit.gpgsign=false", "commit", "-qm", "unreadable text"], cwd=frozen.root)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=frozen.root).decode().strip()
    result = GitSnapshot(str(frozen.root), frozen.head, head).related("total", "Which consumers use total?")
    assert len(result["sources"]) == 1
    assert result["read_scopes"][0]["complete"] is True
    assert result["failures"][0]["path"] == "bad.py"


def test_advertised_catalog_is_enforced_before_state_changes(store):
    tools = store.open_session("discovery", "discovery")["tools"]
    assert {t["name"] for t in tools} == {
        "read_source",
        "read_diff",
        "search_code",
        "read_related",
        "save_question",
        "resolve_question",
        "submit_candidate",
        "finish_review",
        "read_work",
        "read_dependency",
        "run_probe",
        "revise_candidate",
    }
    before = store.db.total_changes
    with pytest.raises(ValueError, match="advertised schema"):
        store.tool("discovery", "wrong-type", "read_source", {"path": "app.py", "start": "1"})
    assert store.db.total_changes == before


def test_scope_limitations_do_not_erase_gaps_or_open_questions(store):
    result = store.tool(
        "discovery",
        "scope",
        "finish_review",
        {
            "summary": "Changed behavior is decidable from fixed originals.",
            "gaps": [],
            "limitations": ["Unrelated files were not traversed."],
        },
    )
    assert result["completed"] is True
    assert result["limitations"]


def test_necessary_missing_facts_remain_partial(store):
    store.tool(
        "discovery",
        "scope",
        "finish_review",
        {
            "summary": "A caller contract is still needed.",
            "gaps": ["Read the applicable caller precondition."],
            "limitations": ["Tests were not run."],
        },
    )
    assert store.result()["status"] == "partial"


def test_identical_claim_reuses_identity_when_confidence_or_omitted_defaults_differ(store):
    identity, refs = propose(store)
    first = store.finding(identity)
    candidate = {key: first.to_dict()[key] for key in ("file", "line", "severity", "category", "message", "suggestion")}
    candidate["confidence"] = 0.01
    result = store.tool(
        "discovery",
        "same-claim",
        "submit_candidate",
        {
            "candidate": candidate,
            "evidence_ids": refs,
        },
    )
    assert result["candidate_id"] == identity
    assert len(store.result()["findings"]) == 1


def test_one_process_owns_a_run_directory(tmp_path):
    lock = RunLock(str(tmp_path))
    try:
        code = "from reviewforge.pi_host.__main__ import RunLock; import sys; RunLock(sys.argv[1])"
        import sys

        other = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True)
        assert other.returncode != 0
        assert "another Pi host owns" in other.stderr
    finally:
        lock.close()
    again = RunLock(str(tmp_path))
    again.close()
