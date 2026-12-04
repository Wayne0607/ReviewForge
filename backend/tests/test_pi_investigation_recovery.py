import pytest
import test_pi_host as fixtures

from reviewforge.pi_host.dependencies import DependencySources
from reviewforge.pi_host.snapshot import GitSnapshot

frozen = fixtures.frozen
store = fixtures.store
deliver = fixtures.deliver


def test_partitioned_pip_pins_extras_markers_and_hash_continuations(frozen, tmp_path):
    import subprocess

    target = frozen.root / "requirements" / "base.txt"
    target.parent.mkdir()
    target.write_text(
        'Example_Package[fast]==2.3.4 ; python_version >= "3.10" \\\n    --hash=sha256:1234\n',
        encoding="utf-8",
    )
    subprocess.check_call(["git", "add", "."], cwd=frozen.root)
    subprocess.check_call(
        ["git", "-c", "commit.gpgsign=false", "commit", "-qm", "split requirements"],
        cwd=frozen.root,
    )
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=frozen.root).decode().strip()
    snap = GitSnapshot(str(frozen.root), frozen.head, head)
    result = DependencySources(tmp_path, snap).locked(
        "pypi", "example-package", "2.3.4", "head", "requirements/base.txt"
    )
    assert "Example_Package[fast]==2.3.4" in next(iter(result["sources"].values()))["text"]
    with pytest.raises(ValueError, match="exact dependency version"):
        DependencySources(tmp_path, snap).locked("pypi", "example-package", "9.9.9", "head", "requirements/base.txt")


def test_unfocused_queries_and_originals_are_recoverable_without_hypothesis_bookkeeping(
    store,
):
    result = store.tool("discovery", "read", "read_source", {"path": "app.py"})
    actions = store.tool("discovery", "index", "read_work", {"view": "actions"})
    assert actions["actions"][0]["query"] == {"path": "app.py"}
    assert actions["actions"][0]["source_ids"] == list(result["sources"])
    sources = store.tool("discovery", "originals", "read_work", {"view": "sources"})
    assert sources["originals"][0]["source_id"] in result["sources"]
    assert sources["navigation_only"] and "text" not in sources["originals"][0]


def test_correctable_tool_failures_are_durable_and_do_not_reexecute_on_replay(store, monkeypatch):
    with pytest.raises(ValueError, match="fixed change set"):
        store.tool("discovery", "bad-read", "read_diff", {"path": "unmodified.py"})
    rows = store.work_view("discovery", view="actions")
    assert rows["actions"][0]["error"] and not rows["actions"][0]["available"]
    before = store.db.total_changes
    monkeypatch.setattr(store, "_execute", lambda *args: pytest.fail("failed tool replay reexecuted"))
    with pytest.raises(ValueError, match="fixed change set"):
        store.tool("discovery", "bad-read", "read_diff", {"path": "unmodified.py"})
    assert store.db.total_changes == before


def test_verifier_navigation_is_limited_to_its_own_reads_and_candidate_packet(store):
    identity, refs = fixtures.propose(store)
    private = store.tool("discovery", "private-read", "read_source", {"path": "app.py", "side": "base"})
    name = store.verification_identity(identity)
    opened = store.open_session(name, "verification", identity)
    deliver(store, name, opened["initial"])
    catalog = store.tool(name, "own-index", "read_work", {"view": "sources"})
    assert {row["source_id"] for row in catalog["originals"]} == set(refs)
    original = store.tool(name, "own-read", "read_source", {"path": "app.py", "side": "base"})
    catalog = store.tool(name, "own-updated", "read_work", {"view": "sources"})
    assert {row["source_id"] for row in catalog["originals"]} == set(refs) | set(private["sources"])
    assert not next(row for row in catalog["originals"] if row["source_id"] in original["sources"])[
        "delivered_in_current_epoch"
    ]
    actions = store.tool(name, "own-actions", "read_work", {"view": "actions"})
    assert len(actions["actions"]) == 1 and actions["actions"][0]["query"]["side"] == "base"


def test_navigation_catalog_does_not_grant_source_exposure(store):
    original = store.tool("discovery", "read", "read_source", {"path": "app.py"})
    catalog = store.tool("discovery", "catalog", "read_work", {"view": "sources"})
    deliver(store, "discovery", catalog)
    with pytest.raises(ValueError, match="actually delivered"):
        store.tool(
            "discovery",
            "premature",
            "submit_candidate",
            {
                "candidate": {
                    "file": "app.py",
                    "line": 2,
                    "severity": "warning",
                    "category": "correctness",
                    "message": "A private testable failure",
                },
                "evidence_ids": list(original["sources"]),
            },
        )
