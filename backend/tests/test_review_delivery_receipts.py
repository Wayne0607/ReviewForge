import hashlib
import json

import pytest
from langchain_core.messages import AIMessage, messages_to_dict

from reviewforge.review_delivery.contracts import Binding
from reviewforge.review_delivery.evidence import check_text, manifest_digest
from reviewforge.review_delivery.receipts import PAGED_EVIDENCE, ReceiptPageError
from reviewforge.review_delivery.runtime import DeliveryRuntime
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_absence import gateway


def make_store(tmp_path, files):
    manifest = {path: hashlib.sha256(raw).hexdigest() for path, raw in files.items()}
    return DeliveryStore(
        tmp_path / "review.db",
        Binding(
            "run",
            "org/repo",
            1,
            "base",
            "head",
            {"head": manifest_digest(manifest)},
            {"evidence_receipt_contract": PAGED_EVIDENCE},
        ),
    )


async def invoke(runtime, session, name, args, task_id=None):
    return await runtime._tool("verifier", session, task_id, name, args, name)


def page_args(receipt, section, offset=0):
    return {
        "source_id": receipt["source_id"],
        "artifact_sha256": receipt["artifact_sha256"],
        "section": section,
        "offset": offset,
    }


async def read_section(runtime, session, receipt, section):
    preview = receipt["sections"][section]
    items, offset = preview["preview"][:], preview["next_offset"]
    while offset is not None:
        page, page_sources, done = await invoke(
            runtime, session, "read_receipt_page", page_args(receipt, section, offset)
        )
        assert not page_sources and not done
        assert page["count"] == preview["count"] and page["offset"] == offset
        items.extend(page["items"])
        offset = page["next_offset"]
    assert len(items) == preview["count"]
    return items


async def test_check_artifact_pages_reconstruct_frozen_protocol_bytes(tmp_path):
    files = {f"catalog/a{i:03}.txt": b"AAAA\n" for i in range(82)}
    files.update({f"catalog/b{i:03}.txt": b"\x00" for i in range(63)})
    store = make_store(tmp_path, files)
    tool = gateway(files)
    runtime = DeliveryRuntime(store, tool, None, None)
    session = store.create_session("verifier")["id"]
    args = {"glob": "catalog/*.txt", "literal": "AAA"}
    reference = await check_text(tool, args)
    receipt, ids, _ = await invoke(runtime, session, "check_text", args)
    artifact = store.get_source(ids[0])
    assert artifact["kind"] == receipt["receipt_type"] == "machine_check"
    assert artifact["content"] == reference["content"].encode()
    assert hashlib.sha256(artifact["content"]).hexdigest() == receipt["artifact_sha256"]
    assert len(json.dumps(receipt)) < len(artifact["content"]) / 3
    assert receipt["glob"] == args["glob"] and receipt["literal"] == "AAA"
    assert receipt["case_sensitive"] is True and receipt["complete"] is False
    assert receipt["snapshot_digest"] == store.binding.source_environment["head"]
    assert not store.delivered_sources(session)
    full = json.loads(artifact["content"])
    assert full["matches"][:3] == [
        {"path": "catalog/a000.txt", "line": 1},
        {"path": "catalog/a000.txt", "line": 1},
        {"path": "catalog/a001.txt", "line": 1},
    ]
    store.close()

    store = DeliveryStore.reopen(tmp_path / "review.db")
    runtime = DeliveryRuntime(store, tool, None, None)
    read, read_ids, _ = await invoke(runtime, session, "read_saved_source", {"source_id": ids[0]})
    assert read == receipt and read_ids == ids
    for section in ("files", "matches", "gaps"):
        assert await read_section(runtime, session, receipt, section) == full[section]
    assert not store.delivered_sources(session)
    store.close()


async def test_navigation_preserves_exact_hits_and_rejects_stale_page_identity(tmp_path):
    files = {"matches.txt": b"target\n" * 102, **{f"skipped-{i:03}.bin": b"\x00" for i in range(74)}}
    store = make_store(tmp_path, files)
    tool = gateway(files)
    runtime = DeliveryRuntime(store, tool, None, None)
    session = store.create_session("verifier")["id"]
    args = {"query": "target"}
    original = await tool("search_code", args)
    receipt, ids, _ = await invoke(runtime, session, "search_code", args)
    full = json.loads(original["content"])
    assert receipt["receipt_type"] == "search_navigation" and receipt["complete"] is False
    assert receipt["matches"] == full["matches"] and receipt["next_offset"] == 100 and receipt["total_matches"] == 102
    assert store.get_source(ids[0])["content"] == original["content"].encode()
    assert await read_section(runtime, session, receipt, "skipped_paths") == full["skipped_paths"]
    store.record_delivery(session, ids)
    with pytest.raises(ValueError, match="evidence must be original"):
        store._sources(ids)
    for changed, code in [
        ({"artifact_sha256": "wrong"}, "receipt_hash_mismatch"),
        ({"source_id": "missing"}, "receipt_unavailable"),
        ({"offset": 74}, "receipt_invalid_page"),
        ({"section": "matches"}, "receipt_invalid_page"),
    ]:
        with pytest.raises(ReceiptPageError) as error:
            await invoke(runtime, session, "read_receipt_page", {**page_args(receipt, "skipped_paths"), **changed})
        assert error.value.code == code
    source = store.get_source(ids[0])
    metadata = source["metadata"]
    metadata["metadata"]["workspace_digest"] = "sha256:wrong"
    forged = store.put_source("navigation", "head", source["content"], metadata)
    with pytest.raises(ReceiptPageError) as error:
        await invoke(
            runtime, session, "read_receipt_page", {**page_args(receipt, "skipped_paths"), "source_id": forged["id"]}
        )
    assert error.value.code == "receipt_snapshot_mismatch"
    store.db.execute("UPDATE sources SET content=? WHERE id=?", (b"{}", ids[0]))
    with pytest.raises(ReceiptPageError) as error:
        await invoke(runtime, session, "read_receipt_page", page_args(receipt, "skipped_paths"))
    assert error.value.code == "receipt_hash_mismatch"
    store.close()


def call(name, args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])


class RecordingModel:
    def __init__(self, steps, previous=None):
        self.steps = iter(steps)
        self.previous = previous
        self.calls = 0

    def bind_tools(self, *_args, **_kwargs):
        return self

    async def ainvoke(self, messages):
        self.calls += 1
        previous, self.previous = self.previous, messages_to_dict(messages)
        if previous:
            assert self.previous[: len(previous)] == previous
        step = next(self.steps)
        return step(messages) if callable(step) else step


def result_of(messages, call_name):
    message = next(m for m in reversed(messages) if getattr(m, "tool_call_id", None) == call_name)
    return json.loads(message.content)


async def test_scope_gap_paging_and_independent_delivery_survive_native_restart(tmp_path):
    files = {
        "trigger.py": b"if absent: fail()  # EXACT TRIGGER\n",
        **{f"locales/{i:03}.txt": b"empty\n" for i in range(74)},
    }
    store = make_store(tmp_path, files)
    tool = gateway(files)
    roles = {"verifier": {"native_history": True}}
    runtime = DeliveryRuntime(store, tool, None, None, conversation_protocols=roles)
    lead = store.create_session("lead")["id"]
    verifier = store.create_session("verifier")["id"]
    _, trigger_ids, _ = await runtime._tool("lead", lead, None, "read_source", {"path": "trigger.py"}, "original")
    finding = store.create_finding(
        {"title": "Missing key", "body": "The missing key triggers fail()."}, trigger_ids, lead
    )
    task = store.create_verification(finding["id"], verifier)
    scope = {"side": "head", "glob": "locales/*.txt"}

    def accept(ids):
        return call(
            "submit_verdict",
            {
                "verdict": "accept",
                "reason": "Independent refutation confirmed scope and trigger",
                "source_ids": list(dict.fromkeys([*trigger_ids, *ids])),
                "absence_claims": [{"fact": "target absent", "scope": scope, "source_ids": ids}],
            },
        )

    def inspect_gap(messages):
        gap = result_of(messages, "submit_verdict")
        detail = gap["sections"]["missing_paths"]
        assert gap["error_code"] == "incomplete_absence_scope" and gap["scope"] == scope
        assert detail["count"] == 74 and detail["next_offset"] == 8
        assert not store.list_verdicts() and not store.list_outbox()
        assert "locales/073.txt" not in json.dumps(gap)
        assert json.loads(store.get_source(gap["source_id"])["content"])["missing_paths"] == sorted(
            set(files) - {"trigger.py"}
        )
        return call("read_receipt_page", page_args(gap, "missing_paths", 58))

    def check_after_page(messages):
        page = result_of(messages, "read_receipt_page")
        assert page["items"][-1] == "locales/073.txt" and page["next_offset"] is None
        return call("check_text", {**scope, "literal": "target"})

    def interrupted(messages):
        receipt = result_of(messages, "check_text")
        assert receipt["complete"] and receipt["sections"]["matches"]["count"] == 0
        assert receipt["source_id"] not in store.delivered_sources(verifier)
        raise RuntimeError("interrupted before response")

    model = RecordingModel(
        [
            call("read_saved_source", {"source_id": trigger_ids[0]}),
            accept(trigger_ids),
            inspect_gap,
            check_after_page,
            interrupted,
        ]
    )
    runtime = DeliveryRuntime(store, tool, None, model, conversation_protocols=roles)
    with pytest.raises(RuntimeError, match="interrupted"):
        await runtime._session(verifier, "verifier", "Inspect trigger", task["id"])
    assert store.delivered_sources(verifier) == trigger_ids
    store.close()
    store = DeliveryStore.reopen(tmp_path / "review.db")

    def decide_after_reopen(messages):
        assert messages_to_dict(messages) == model.previous
        receipt = result_of(messages, "check_text")
        assert sum("EXACT TRIGGER" in str(m.content) for m in messages) == 1
        return accept([receipt["source_id"]])

    resumed = RecordingModel([decide_after_reopen])
    runtime = DeliveryRuntime(store, tool, None, resumed, conversation_protocols=roles)
    verdict = await runtime._session(verifier, "verifier", "Inspect trigger", task["id"])
    assert verdict["verdict"] == "accept" and len(store.list_outbox()) == 1
    requests = [row["payload"] for row in store.list_turns(verifier) if row["payload"]["type"] == "request"]
    machine_ids = [source_id for source_id in verdict["source_ids"] if source_id not in trigger_ids]
    assert requests[-1]["source_ids"] == trigger_ids and requests[-1]["receipt_source_ids"] == machine_ids
    assert set(store.delivered_sources(verifier)) == set(verdict["source_ids"])
    assert not store.delivered_sources(lead)
    assert (await runtime._session(verifier, "verifier", "Inspect trigger", task["id"]))["id"] == verdict["id"]
    assert resumed.calls == 1 and len(store.list_outbox()) == 1
    store.close()
