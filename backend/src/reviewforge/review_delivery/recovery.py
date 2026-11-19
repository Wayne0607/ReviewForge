"""Local intake for immutable material supplied against a finding disposition."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from reviewforge.review_v42.integration import _process_lock

from .contracts import FindingRevisionConflictError as FindingRevisionConflictError
from .store import DeliveryStore


def supply_recovery_evidence(
    state_dir: str | Path,
    run_id: str,
    finding_id: str,
    *,
    finding_revision: int,
    gap_verdict_id: str,
    document_path: str | Path,
    source_url: str,
    source_revision: str,
    sha256: str,
    disputed_premise: str | None = None,
) -> dict[str, Any]:
    """Queue an independent re-verification, without starting a model or publication."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
        raise ValueError("invalid run ID")
    if type(finding_revision) is not int or finding_revision < 0:
        raise ValueError("invalid finding revision")
    if not re.fullmatch(r"[0-9A-Fa-f]{64}", sha256):
        raise ValueError("an expected SHA-256 digest is required")
    url = urlsplit(source_url)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or any(c.isspace() or ord(c) < 32 for c in source_url)
    ):
        raise ValueError("an HTTPS source URL without credentials is required")
    if not source_revision.strip() or not source_revision.isprintable():
        raise ValueError("the source's published revision is required")
    content = Path(document_path).read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if digest != sha256.lower():
        raise ValueError("supplemental document SHA-256 mismatch")
    if not content.decode("utf-8").strip():
        raise ValueError("the supplemental document must contain UTF-8 text")
    directory = Path(state_dir).resolve()
    database = directory / run_id / "review.sqlite"
    if not database.is_file():
        raise ValueError("existing delivery database is required")
    provenance = {
        "source_url": source_url,
        "revision": source_revision,
        "sha256": digest,
        "captured_at": datetime.now(UTC).isoformat(),
        "historical_head_time": False,
        "capture_method": "operator_supplied",
    }
    with _process_lock(directory / "locks" / (run_id + ".lock")):
        store = DeliveryStore.reopen(database)
        try:
            if store.binding.run_id != run_id:
                raise ValueError("recovery ledger differs from the requested run")
            return store._queue_recovery(
                finding_id, finding_revision, gap_verdict_id, content, provenance, disputed_premise=disputed_premise
            )
        finally:
            store.close()
