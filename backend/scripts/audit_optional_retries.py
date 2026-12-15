"""Count optional repeat probes in the frozen legacy paired archive, without provider calls."""

import argparse
import csv
import json
import re
from collections import Counter
from pathlib import Path

FOCUS = re.compile(r"Targeted coverage closure\. Focus on: (.*?), dimension=(performance|compatibility)\.")
DIMENSIONS = ("performance", "compatibility")


def records(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def audit_slot(folder, *, replies=None):
    binding = json.loads((folder / "binding.json").read_bytes())
    if binding["pipeline"] != "legacy" or not binding["v3"]["enabled"] or binding["v3"]["coverage_max_attempts"] != 2:
        raise ValueError(f"Unexpected policy in {folder}")
    (log,) = (folder / "events").glob("*.jsonl")
    checks = Counter()
    matched = Counter()
    seen = set()
    for row in records(log):
        if row["_event"] != "v3.coverage.cell_reviewed" or row["dimension"] not in DIMENSIONS:
            continue
        dim = row["dimension"]
        key = (row["unit_id"], dim)
        checks[dim, key in seen] += 1
        if key in seen and row["unit_specific_findings"]:
            matched[dim] += 1
        seen.add(key)
    attempts = records(folder / "wire.jsonl")
    responses = {r["id"]: r for r in attempts if r["phase"] == "finished"}
    wire = Counter()
    tokens = Counter()
    focuses = set()
    for row in attempts:
        if row["phase"] != "started":
            continue
        request_id = row["id"]
        raw = (folder / "wire-bodies" / f"{request_id}-request.json").read_bytes()
        if b"Targeted coverage closure." not in raw:
            continue
        payload = json.loads(raw)
        focus = FOCUS.search(payload["messages"][1]["content"])
        if not focus:
            continue
        response = responses[request_id]
        if (
            not response["complete"]
            or response["actual_model"] != binding["model"]
            or payload["model"] != binding["model"]
        ):
            raise ValueError(f"Missing or inconsistent response in {folder}")
        # Broad passes count as attempts in the ledger. Only count *repeated targeted* prompts here.
        location, dim = focus.groups()
        key = (location, dim)
        if replies is not None:
            body = json.loads((folder / "wire-bodies" / f"{request_id}-response.json").read_bytes())
            replies.append((request_id, dim, key in focuses, body["choices"][0]["message"]["content"] or ""))
        wire[dim, key in focuses] += 1
        if key in focuses:
            tokens[dim] += response["usage"]["total_tokens"]
        focuses.add(key)
    if wire != checks:
        raise ValueError(f"Event/request counts disagree in {folder}: {wire} vs {checks}")
    for dim in DIMENSIONS:
        yield dict(
            slot=folder.name,
            dimension=dim,
            first=checks[dim, False],
            repeated=checks[dim, True],
            repeated_with_unit_findings=matched[dim],
            repeat_tokens=tokens[dim],
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = args.archive / "optimized" / "prs"
    rows = [row for i in range(1, 51) for row in audit_slot(root / f"{i:02}")]
    with args.output.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
