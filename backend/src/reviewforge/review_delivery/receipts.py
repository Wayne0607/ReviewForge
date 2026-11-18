"""Immutable full artifacts and compact, model-visible evidence receipts."""

from __future__ import annotations

import fnmatch
import json

from .evidence import check_manifest

PAGED_EVIDENCE = "paged-evidence-1"
EVIDENCE_RECEIPT_ENV = "REVIEWFORGE_DELIVERY_EVIDENCE_RECEIPTS"
_PREVIEW_SIZE = 8
_PAGE_SIZE = 50


class ReceiptPageError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def is_receipt_source(source):
    return source["kind"] == "machine_check" or bool(source["metadata"].get("metadata", {}).get("receipt_type"))


def _artifact(source, store):
    meta = source["metadata"]
    details = meta.get("metadata", {})
    side = source["snapshot_side"]
    config = store.binding.source_environment
    receipt_type = details.get("receipt_type")
    if source["kind"] == "machine_check":
        receipt_type = "machine_check"
    if receipt_type not in {"machine_check", "search_navigation", "scope_gap"}:
        raise ReceiptPageError("receipt_not_pageable", "source has no pageable receipt artifact")
    if side not in {"head", "base"} or meta.get("revision") != getattr(store.binding, side + "_sha"):
        raise ReceiptPageError("receipt_snapshot_mismatch", "artifact revision differs from the frozen binding")
    try:
        data = json.loads(source["content"])
        bound_digest = config.get(side)
        digest = details.get("workspace_digest") if receipt_type == "search_navigation" else data.get("snapshot_digest")
        if not bound_digest or digest != bound_digest:
            raise ReceiptPageError("receipt_snapshot_mismatch", "artifact snapshot differs from the frozen binding")
        if receipt_type == "machine_check":
            try:
                manifest = store.snapshot_manifest(side)
            except ValueError as exc:
                raise ReceiptPageError("receipt_snapshot_mismatch", str(exc)) from exc
            check_manifest(data, manifest, side, meta["revision"])
            if data["complete"] is not details.get("complete"):
                raise ValueError("literal check completion differs from saved provenance")
            sections = {key: data[key] for key in ("files", "matches", "gaps")}
        elif receipt_type == "search_navigation":
            skipped = data["skipped_paths"]
            if not isinstance(skipped, list) or any(not isinstance(path, str) for path in skipped):
                raise ValueError("invalid skipped paths")
            if details.get("complete") is not (not skipped and data["next_offset"] is None):
                raise ValueError("search completion differs from saved provenance")
            sections = {"skipped_paths": skipped}
        else:
            try:
                manifest = store.snapshot_manifest(side)
            except ValueError as exc:
                raise ReceiptPageError("receipt_snapshot_mismatch", str(exc)) from exc
            scope, missing = data["scope"], data["missing_paths"]
            if (
                scope["side"] != side
                or not missing
                or missing != sorted(set(missing))
                or any(path not in manifest or not fnmatch.fnmatchcase(path, scope["glob"]) for path in missing)
            ):
                raise ValueError("invalid scope gap membership")
            sections = {"missing_paths": missing}
    except ReceiptPageError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise ReceiptPageError("receipt_invalid_manifest", str(exc)) from exc
    header = {
        "receipt_type": receipt_type,
        "source_id": source["id"],
        "artifact_sha256": source["sha256"],
        "side": side,
        "revision": meta["revision"],
        "snapshot_digest": bound_digest,
    }
    return header, data, sections


def project_receipt(source, store):
    """Project only verified machine and navigation lists before saving a tool reply."""
    header, data, sections = _artifact(source, store)
    header["sections"] = {
        name: {
            "count": len(items),
            "preview": items[:_PREVIEW_SIZE],
            "next_offset": _PREVIEW_SIZE if len(items) > _PREVIEW_SIZE else None,
        }
        for name, items in sections.items()
    }
    if header["receipt_type"] == "machine_check":
        header.update({key: data[key] for key in ("schema", "glob", "literal", "case_sensitive", "complete")})
    elif header["receipt_type"] == "search_navigation":
        # Preserve hits and their original pagination. Only skips are summarized.
        header.update({key: value for key, value in data.items() if key != "skipped_paths"})
        header["complete"] = source["metadata"]["metadata"]["complete"]
    else:
        header.update(scope=data["scope"], complete=False)
    return header


def read_receipt_page(store, source_id, artifact_sha256, section, offset):
    try:
        source = store.get_source(source_id)
    except ValueError as exc:
        if "hash mismatch" in str(exc) or "provenance mismatch" in str(exc):
            code = "receipt_hash_mismatch"
        else:
            code = "receipt_unavailable"
        raise ReceiptPageError(code, str(exc)) from exc
    if source["sha256"] != artifact_sha256:
        raise ReceiptPageError("receipt_hash_mismatch", "artifact hash differs from the requested receipt")
    header, _, sections = _artifact(source, store)
    if section not in sections:
        raise ReceiptPageError("receipt_invalid_page", "unknown artifact section")
    items = sections[section]
    if type(offset) is not int or offset < 0 or offset >= max(len(items), 1):
        raise ReceiptPageError("receipt_invalid_page", "offset is outside the artifact section")
    stop = offset + _PAGE_SIZE
    return {
        **header,
        "section": section,
        "count": len(items),
        "items": items[offset:stop],
        "offset": offset,
        "next_offset": stop if stop < len(items) else None,
    }
