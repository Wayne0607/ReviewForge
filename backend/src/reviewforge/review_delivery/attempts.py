"""The scope of evidence actually delivered to an independent verifier."""

import json


def attempted_sources(store, session_id: str) -> dict:
    originals = []
    literal_checks = []
    other_receipts = []
    for source_id in store.delivered_sources(session_id):
        source = store.get_source(source_id)
        reference = {"source_id": source_id, "side": source["snapshot_side"]}
        if source["kind"] == "machine_check" or (
            source["kind"] == "original" and source["metadata"].get("metadata", {}).get("check_type") == "closed-text-1"
        ):
            # Describe the captured check, including any gaps. A formal absence
            # claim is independently validated against the bound manifest.
            receipt = json.loads(source["content"])
            if (
                receipt["schema"] != "closed-text-1"
                or receipt["side"] != source["snapshot_side"]
                or receipt["revision"] != source["metadata"]["revision"]
            ):
                raise ValueError("literal check differs from its delivered source")
            literal_checks.append(
                {
                    **reference,
                    "glob": receipt["glob"],
                    "literal": receipt["literal"],
                    "case_sensitive": receipt["case_sensitive"],
                    "complete": receipt["complete"],
                    "files_recorded": len(receipt["files"]),
                    "matches": len(receipt["matches"]),
                    "gaps": len(receipt["gaps"]),
                }
            )
        elif source["kind"] == "original":
            meta = source["metadata"]
            originals.append(
                {
                    **reference,
                    **{key: meta[key] for key in ("path", "start_line", "end_line") if meta.get(key) is not None},
                }
            )
        else:
            other_receipts.append(source_id)
    return {"originals_received": originals, "literal_checks": literal_checks, "other_receipt_ids": other_receipts}
