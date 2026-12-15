"""Audit a complete three-arm Go pilot offline. Root-cause grading stays separate."""

import argparse
import csv
import hashlib
import json
from decimal import Decimal
from pathlib import Path

from scripts.run_thesis_go import MODEL

MANIFEST = "aaf21ccf1041de9827359f9525530a41172616e25df89b4ea15e0781934c9f36"


def read(path):
    return json.loads(path.read_bytes(), parse_float=Decimal)


def verify_usage(directory, count):
    expected = {f"{i:02}" for i in range(1, count + 1)}
    if (
        not expected
        or {p.stem for p in directory.glob("??.json")} != expected
        or {p.name.split(".")[0] for p in directory.glob("*.request.json")} != expected
    ):
        raise ValueError(f"Unmatched physical request or response: {directory}")
    tokens, allowance = 0, Decimal(0)
    for index in sorted(expected):
        response = read(directory / f"{index}.json")
        request = read(directory / f"{index}.request.json")
        usage = response.get("usage", {})
        billing = usage.get("opencode", {})
        if (
            not response.get("ok")
            or response.get("status") != 200
            or response.get("model") != MODEL
            or request["model"] != MODEL
            or billing.get("billing_source") != "go"
            or usage.get("cost") != 0
            or usage["total_tokens"] != usage["prompt_tokens"] + usage["completion_tokens"]
        ):
            raise ValueError(f"Unverified provider receipt: {directory}/{index}")
        tokens += usage["total_tokens"]
        allowance += billing["allowance"]
    return tokens, allowance


def audit(directory, arm, answer):
    result = read(directory / "result.json")
    if result["input_sha256"] != answer["input_sha256"] or result["provider_stop"]:
        raise ValueError(f"Mismatched fixture or stopped run: {directory}")
    count = result["requests"]
    tokens, allowance = verify_usage(directory, count)
    status = result["status"]
    initial = coverage = candidates = ""
    if arm != "single":
        (log,) = (directory / "events").glob("*.jsonl")
        events = [json.loads(line) for line in log.read_bytes().splitlines()]
        (telemetry,) = [r for r in events if r["_event"] == "evaluation.telemetry"]
        (initial,) = [r["task_count"] for r in events if r["_event"] == "planner.completed" and r["round"] == 0]
        coverage = telemetry["coverage"]["status"]
        candidates = len(result["findings"])
        # Legacy success summaries omit status. Require terminal corroboration for the pilot's early 'unknown' rows.
        derived = "partial" if telemetry["failures"]["operationally_incomplete"] else "completed"
        if (
            events[-1]["_event"] != "review.completed"
            or result["summary"].get("status", "completed") != derived
            or status not in {derived, "unknown"}
            or result["summary"]["total_findings"] != candidates
        ):
            raise ValueError(f"Inconsistent terminal state: {directory}")
        status = derived
    elif count != 1:
        raise ValueError("Unexpected single-shot request count")
    return dict(
        arm=arm,
        pr_number=answer["pr_number"],
        case=answer["name"],
        variant="repair" if answer["repaired"] else "defect",
        status=status,
        v3_coverage=coverage,
        initial_tasks=initial,
        findings=candidates,
        comments=len(result["comments"]),
        lines="|".join(str(c["line"]) for c in result["comments"]),
        requests=count,
        tokens=tokens,
        go_allowance_usd=f"{allowance:.8f}",
        seconds=f"{result['seconds']:.3f}",
    )


def retry_comparison(previous, current, answer):
    """Pair the same input, but distinguish identical request prefixes from model drift."""
    if read(previous / "result.json").get("limit_optional_retries", False) is not False:
        raise ValueError("Expected the original full-budget run")
    if read(current / "result.json").get("limit_optional_retries") is not True:
        raise ValueError("Expected the optional retry limit to be enabled")
    old = audit(previous, "thesis", answer)
    new = audit(current, "limited", answer)
    (log,) = (current / "events").glob("*.jsonl")
    events = [json.loads(line) for line in log.read_bytes().splitlines()]
    skipped = [e for e in events if e["_event"] == "v3.coverage.optional_retry_skipped"]
    for skip in skipped:
        checks = [
            e
            for e in events
            if e["_event"] == "v3.coverage.cell_reviewed"
            and (e["unit_id"], e["dimension"]) == (skip["unit_id"], skip["dimension"])
        ]
        if (
            skip["dimension"] not in {"performance", "compatibility"}
            or skip["wave"] != 1
            or len(checks) != 1
            or checks[0]["unit_specific_findings"]
            or new["findings"]
        ):
            raise ValueError(f"Inconsistent optional retry skip: {current}")
    prefix = 0
    for i in range(1, min(old["requests"], new["requests"]) + 1):
        filename = f"{i:02}.request.json"
        if read(previous / filename)["sha256"] != read(current / filename)["sha256"]:
            break
        prefix += 1
    return dict(
        **new,
        skipped="|".join(e["dimension"] for e in skipped),
        identical_prefix=prefix,
        previous_requests=old["requests"],
        previous_tokens=old["tokens"],
        previous_comments=old["comments"],
        previous_coverage=old["v3_coverage"],
    )


def rows(root, manifest, limited=None):
    raw = manifest.read_bytes()
    if hashlib.sha256(raw).hexdigest() != MANIFEST:
        raise ValueError("Unexpected scoring manifest")
    answers = json.loads(raw)["prs"]
    # The manifest follows the input-digest order. Take both variants of the first pair per group.
    first = {}
    for answer in answers:
        first.setdefault(answer["group"], answer["name"])
    selected = set(first.values())
    if limited is not None:
        for answer in answers:
            if answer["name"] in selected:
                label = f"pipeline-{answer['pr_number']:02}"
                yield retry_comparison(root / "thesis" / label, limited / label, answer)
        return
    for arm in ("single", "v500", "thesis"):
        mode = "single" if arm == "single" else "pipeline"
        for answer in answers:
            if answer["name"] in selected:
                yield audit(root / arm / f"{mode}-{answer['pr_number']:02}", arm, answer)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--limited", type=Path, help="Compare a limited-retry run with the original thesis arm")
    args = parser.parse_args()
    records = list(rows(args.root, args.manifest, args.limited))
    with args.output.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(records[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(records)
