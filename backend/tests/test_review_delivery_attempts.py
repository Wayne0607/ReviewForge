import hashlib

import pytest

from reviewforge.review_delivery.attempts import attempted_sources
from reviewforge.review_delivery.contracts import AMENDMENT_PUBLIC_TEXT_CONTRACT, Binding
from reviewforge.review_delivery.evidence import manifest_digest
from reviewforge.review_delivery.receipts import PAGED_EVIDENCE
from reviewforge.review_delivery.runtime import DeliveryRuntime
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_absence import gateway
from tests.test_review_delivery_receipts import invoke


@pytest.mark.parametrize("receipts", [{}, {"evidence_receipt_contract": PAGED_EVIDENCE}])
async def test_gap_records_only_the_verifiers_delivered_scope_and_side(tmp_path, receipts):
    files = {"docs/policy.md": b"Loader\n", "src/Startup.java": b"Loader\n"}
    manifest = {path: hashlib.sha256(content).hexdigest() for path, content in files.items()}
    binding = Binding(
        "run",
        "org/repo",
        1,
        "base",
        "head",
        {"head": manifest_digest(manifest)},
        {"verdict_text_contract": AMENDMENT_PUBLIC_TEXT_CONTRACT, **receipts},
    )
    store = DeliveryStore(tmp_path / "amended.sqlite", binding)
    try:
        runtime = DeliveryRuntime(store, gateway(files), None, None)
        lead = store.create_session("lead")["id"]
        verifier = store.create_session("verifier")["id"]
        finding = store.create_finding({"body": "Old binary providers are guaranteed to load."}, [], lead)
        task = store.create_verification(finding["id"], verifier)
        _, docs, _ = await invoke(runtime, verifier, "check_text", {"glob": "**/*.md", "literal": "binary"})
        _, all_files, _ = await invoke(runtime, lead, "check_text", {"glob": "**/*", "literal": "binary"})
        meta = {"path": "src/Startup.java", "start_line": 1, "end_line": 1}
        head = store.put_source("original", "head", b"Loader\n", {**meta, "revision": "head"})["id"]
        base = store.put_source("original", "base", b"Loader\n", {**meta, "revision": "base"})["id"]
        store.record_delivery(lead, [*all_files, base])
        store.record_delivery(verifier, [*docs, head])
        verdict = store.record_verdict(
            task["id"],
            "needs_evidence",
            [head],
            missing_fact="The provider compatibility contract.",
            attempted=["Searched every file and read base and head."],
            recovery_condition="Supply the release contract.",
        )
        attempts = verdict["attempted"]
        assert attempts == attempted_sources(store, verifier)
        assert attempts["originals_received"] == [{"source_id": head, "side": "head", **meta}]
        assert attempts["literal_checks"] == [
            {
                "source_id": docs[0],
                "side": "head",
                "glob": "**/*.md",
                "literal": "binary",
                "case_sensitive": True,
                "complete": True,
                "files_recorded": 1,
                "matches": 0,
                "gaps": 0,
            }
        ]
    finally:
        store.close()
