"""Audit the two frozen thesis public8 runs offline, using recorded wave barriers and finding IDs."""

import argparse
import csv
import json
from pathlib import Path

RUNS = {"retest": "public8-optimized", "handoff": "public8-handoff-20261217"}
ROOT = Path(__file__).resolve().parents[2]


def read(path):
    return json.loads(path.read_bytes())


def reported_ids(result):
    remaining = {f["id"]: f for f in result["findings"] if f["status"] == "reported"}
    out = []
    for comment in result["comments"]:
        (fid,) = [
            fid
            for fid, f in remaining.items()
            if f["file"] == comment["file"]
            and f["line"] == comment["line"]
            and f["message"]
            and f["message"] in comment["body"]
        ]
        out.append(fid)
        del remaining[fid]
    if remaining:
        raise ValueError("Missing local comment")
    return out


def audit(root, label, row):
    slot = row["slot"]
    folders = [root / slot]
    if int(row["resumed"]):
        folders.append(root / f"resume-{slot}")
    folder = folders[-1]
    result = read(folder / "result.json")
    (event_file,) = (folder / "events").glob("*.jsonl")
    events = [json.loads(line) for line in event_file.read_bytes().splitlines()]
    # Event order disambiguates proposals logged in the same clock tick as a stage boundary.
    (begin_idx,) = [i for i, e in enumerate(events) if e["_event"] == "v3.coverage.started"]
    (end_idx,) = [i for i, e in enumerate(events) if e["_event"] == "v3.coverage.completed"]
    start, end = events[begin_idx]["_ts"], events[end_idx]["_ts"]
    indices = [
        i for i, e in enumerate(events) if e["_event"] in ("v3.coverage.cell_reviewed", "v3.coverage.cell_failed")
    ]
    cells = [events[i] for i in indices]
    n = int(row["selected"])
    keys = [(c["unit_id"], c["dimension"]) for c in cells]
    # In these runs the scheduler drains each wave before committing its results in selected order.
    if not (
        0 < n <= len(cells)
        and len(set(keys[:n])) == n
        and set(keys[n:]) <= set(keys[:n])
        and len(set(keys[n:])) == len(keys[n:])
        and all(start <= c["_ts"] <= end for c in cells)
    ):
        raise ValueError(f"Unexpected wave dispatch for {folder}")
    split = cells[n - 1]["_ts"]
    requests, first, repeat = [], [], []
    for directory in folders:
        for path in directory.glob("*.request.json"):
            began = read(path)["started"]
            reply = read(path.with_name(path.name.replace(".request", "")))
            finished = reply["finished"]
            if began > finished or any(began < boundary < finished for boundary in (start, split, end)):
                raise ValueError(f"Uncertain timing for {path}")
            tokens = reply["usage"]["total_tokens"] if reply["ok"] else 0
            requests.append(tokens)
            if start <= began < end:
                if not reply["ok"]:
                    raise ValueError(f"Unknown usage during closure for {path}")
                (first if began < split else repeat).append(tokens)
    if (len(requests), sum(requests)) != (int(row["calls"]), int(row["tokens"])):
        raise ValueError(f"Usage differs from published totals for {folder}")
    (snapshot,) = [e for e in events if e["_event"] == "finding.pipeline_snapshot" and e["phase"] == "verifier"]
    ids = [f["id"] for f in result["findings"]]
    if ids != [f["finding_id"] for f in snapshot["findings"]] or len(ids) != len(set(ids)):
        raise ValueError(f"Inconsistent order for {folder}")
    comments = reported_ids(result)
    hits = {comments[int(pair.split("-")[0]) - 1] for pair in row["comment_to_reference"].split()}
    if len(hits) != int(row["hits"]) or len(comments) != int(row["comments"]):
        raise ValueError(f"Inconsistent scoring for {folder}")
    merged = {k: v for e in events for k, v in e.get("absorbed_to_representative", {}).items()}
    offset = len(ids) - sum(c.get("findings", 0) for c in cells)
    if offset < 0 or len(ids) - offset != result["summary"]["v3_coverage"]["closure_findings"]:
        raise ValueError(f"Inconsistent closure counts for {folder}")
    for wave, group, usage, lo, hi in [
        ("first", cells[:n], first, begin_idx, indices[n - 1]),
        ("repeat", cells[n:], repeat, indices[n - 1], end_idx),
    ]:
        count = sum(c.get("findings", 0) for c in group)
        accepted = set(ids[offset : offset + count])
        offset += count
        proposed = {e["finding_id"] for e in events[lo + 1 : hi] if e["_event"] == "reviewer.finding_proposed"}
        if accepted != proposed.intersection(ids) or len(usage) < len(group):
            raise ValueError(f"Cannot attribute {wave} for {folder}")
        absorbed = 0
        for fid in accepted:
            seen = set()
            while fid in merged:
                if fid in seen:
                    raise ValueError("Cyclic merge")
                seen.add(fid)
                fid = merged[fid]
            absorbed += bool(seen and fid in comments)
        yield dict(
            run=label,
            slot=slot,
            wave=wave,
            tasks=len(group),
            failed=sum("findings" not in c for c in group),
            empty=sum(c.get("findings") == 0 for c in group),
            requests=len(usage),
            tokens=sum(usage),
            saved=count,
            reported=len(accepted.intersection(comments)),
            hits=len(accepted & hits),
            absorbed_into_report=absorbed,
        )


def rows(archive):
    tables = {}
    for label in RUNS:
        with (ROOT / "docs" / f"v5-thesis-public8-{label}.csv").open(encoding="utf-8") as handle:
            tables[label] = {r["slot"]: r for r in csv.DictReader(handle)}
    if tables["retest"].keys() != tables["handoff"].keys() or len(tables["retest"]) != 8:
        raise ValueError("Expected two matching eight-PR runs")
    for label, folder in RUNS.items():
        for slot, row in tables[label].items():
            if len({table[slot]["input_sha256"] for table in tables.values()}) != 1:
                raise ValueError(f"Input mismatch for {slot}")
            if all(table[slot]["selected"] for table in tables.values()):
                yield from audit(archive / folder, label, row)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=ROOT / ".reviewforge")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data = list(rows(args.archive))
    with args.output.open("x", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(data[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(data)
