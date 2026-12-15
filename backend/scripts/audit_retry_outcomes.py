"""Trace repeated optional checks through the frozen legacy archive, without new judgments."""

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

from scripts.audit_optional_retries import DIMENSIONS, audit_slot, records


def trace(events, findings, replies, comments, score):
    # The frozen orchestrator appends accepted findings in cell event order, after broad passes.
    # Check the pre-merge snapshot and independently locate each source message in a wire reply.
    snapshot = next(e for e in events if e["_event"] == "finding.pipeline_snapshot" and e["phase"] == "verifier")
    by_id = {f["id"]: f for f in findings}
    if len(by_id) != len(findings) or list(by_id) != [f["finding_id"] for f in snapshot["findings"]]:
        raise ValueError("Inconsistent finding order")
    cells = [e for e in events if e["_event"] == "v3.coverage.cell_reviewed"]
    start = len(findings) - sum(c["findings"] for c in cells)
    if start < 0:
        raise ValueError("More accepted findings than saved records")
    proposed = {e["finding_id"]: e["raw"]["message"] for e in events if e["_event"] == "reviewer.finding_proposed"}
    merged = {}
    for event in events:
        if event["_event"] == "root_cause_cluster.completed":
            merged.update(event.get("absorbed_to_representative", {}))
    hits = {t["candidate_index"]: t for t in score["true_positives"]}
    if (
        len(hits) != score["tp"]
        or score["total_candidates"] != len(comments)
        or any(
            not 0 <= idx < len(comments) or comments[idx]["body"] != hit["matched_candidate"]
            for idx, hit in hits.items()
        )
    ):
        raise ValueError("Inconsistent judged comments")
    seen = set()
    used = set()
    for cell in cells:
        dim = cell["dimension"]
        key = (cell["unit_id"], dim)
        accepted = findings[start : start + cell["findings"]]
        start += len(accepted)
        repeated = key in seen
        seen.add(key)
        if not repeated or dim not in DIMENSIONS:
            continue
        request_ids = set()
        for f in accepted:
            fid = f["id"]
            message = proposed[fid]
            escaped = json.dumps(message, ensure_ascii=False)[1:-1]
            matches = [(rid, kind, repeat) for rid, kind, repeat, text in replies if message in text or escaped in text]
            if not message or len(matches) != 1 or matches[0][1:] != (dim, True):
                raise ValueError(f"Ambiguous or inconsistent reply for {fid}")
            request_ids.add(matches[0][0])
            final = fid
            visited = set()
            while final in merged:
                if final in visited:
                    raise ValueError("Cyclic root cause merge")
                visited.add(final)
                final = merged[final]
            representative = by_id[final]
            index = None
            if representative["status"] == "reported":
                (index,) = [i for i, c in enumerate(comments) if representative["message"] in c["body"]]
            yield dict(
                dimension=dim,
                unit_id=key[0],
                unit_findings=cell["unit_specific_findings"],
                finding_id=fid,
                representative=final,
                absorbed_count=sum(v == final for v in merged.values()),
                final_status=representative["status"],
                comment_index=index,
                reference_index=hits.get(index, {}).get("golden_index"),
            )
        if len(request_ids) > 1 or used.intersection(request_ids):
            raise ValueError("Inconsistent cell-to-reply assignment")
        used.update(request_ids)


def audit(root):
    scores = json.loads((root / "judge/judged-strict.json").read_bytes())["completed"]
    for slot in range(1, 51):
        folder = root / "optimized/prs" / f"{slot:02}"
        replies = []
        counts = list(audit_slot(folder, replies=replies))
        (log,) = (folder / "events").glob("*.jsonl")
        result = json.loads((folder / "result.json").read_bytes())
        findings = json.loads((folder / "state.json").read_bytes())["findings"]
        score = scores["public173|" + result["golden_url"]]["optimized"]
        rows = list(trace(records(log), findings, replies, result["review_comments"], score))
        for count in counts:
            cells = {r["unit_id"] for r in rows if r["dimension"] == count["dimension"] and r["unit_findings"]}
            if len(cells) != count["repeated_with_unit_findings"]:
                raise ValueError(f"Inconsistent unit matches in {folder}")
        for row in rows:
            yield dict(slot=folder.name, **row)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rows = list(audit(args.archive))
    with args.output.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(Counter((r["dimension"], r["finding_id"] == r["representative"], r["final_status"]) for r in rows))
