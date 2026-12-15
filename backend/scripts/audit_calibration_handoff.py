"""Offline, coordinate-only replay of the two calibration request builders."""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from unittest.mock import Mock

from langchain_core.messages import AIMessage

from reviewforge.core.specs import build_registry
from reviewforge.core.state import Finding, StateStore
from reviewforge.engine.calibrator import CalibrationContext, DynamicCalibrator
from reviewforge.engine.context_engine import ContextEngine
from reviewforge.engine.planner import Planner, _looks_like_cross_pr_wrapper
from scripts.audit_related_source import CacheGateway, cached_sources, recorded_groups


class Trace:
    def __init__(self):
        self.rows = []

    async def ainvoke(self, messages):
        system, user = (m.content for m in messages)
        judge = "最终裁决者" in system
        ids = re.findall(r"^- \[(probe_\d+)\] .+:\d+ \(", user, re.M)
        if not ids:
            raise ValueError("missing or invalid probe ids")
        text = ""
        if "<<UNTRUSTED_CONTEXT>>\n" in user:
            text = user.split("<<UNTRUSTED_CONTEXT>>\n", 1)[1].split("\n<<END_UNTRUSTED_CONTEXT>>", 1)[0]
        if len(text) > 3000:
            raise ValueError("context budget exceeded")
        self.rows.append((judge, ids, json.loads(text or "{}"), len(text)))
        fields = dict(confidence=0.1, reason="probe") if judge else dict(adjusted_confidence=0.1, challenge="probe")
        rows = [dict(finding_id=i, verdict="false_positive", **fields) for i in ids]
        return AIMessage(content=json.dumps(rows))


async def capture(probes, diff, evidence):
    trace = Trace()
    engine = DynamicCalibrator(trace, build_registry())
    # Force both stages on every coordinate, including those never sent to the
    # real calibrator. Do not replay historical messages, verdicts or scores.
    await engine._adversarial_round(probes, diff, evidence)
    await engine._judge_round(probes, diff, evidence)
    for stage in (False, True):
        seen = Counter(i for judge, ids, _, _ in trace.rows if judge == stage for i in ids)
        if seen != Counter(f.id for f in probes):
            raise ValueError("missing or duplicated request")
    return trace.rows


def check_relation(pair, probe, head, sources):
    if pair["head"] != head or probe.file not in pair["anchors"]:
        raise ValueError("wrong revision or file")
    call, definition = pair["call"], pair["definition"]
    at_call = (probe.file, probe.line) == (call["path"], call["start"])
    at_definition = probe.file == definition["path"] and definition["start"] <= probe.line <= (
        pair["definition_end"] or definition["start"]
    )
    if not (at_call or at_definition):
        raise ValueError("coordinate mismatch")
    for part in (call, definition):
        lines = part["text"].split("\n")
        start = part["start"] - 1
        if start < 0 or lines != sources[part["path"]].split("\n")[start : start + len(lines)]:
            raise ValueError("source mismatch")


def wiki_rows(payload):
    return {
        (page["source"]["sha"], page["source"]["path"], fact["line"], fact["evidence"])
        for page in payload.get("wiki_pages", [])
        for fact in page["facts"]
    }


async def measure(root, slot, data, workload):
    pr = data["pr"]
    head = pr["head"]["sha"]
    fork = (pr["head"]["repo"] or pr["base"]["repo"])["full_name"]
    patches = {f["filename"]: f.get("patch") or "" for f in data["files"]}
    recorded_groups(root, slot, pr, patches, workload)
    summary = "\n".join(
        f"--- {f['filename']} (+{f.get('additions', 0)} -{f.get('deletions', 0)})\n{f.get('patch') or ''}"
        for f in data["files"]
    )
    sources = cached_sources(root / "http-cache" / slot, fork, head)
    state = StateStore(
        repo=pr["base"]["repo"]["full_name"],
        pr_number=pr["number"],
        head_repo=fork,
        head_sha=head,
        file_diffs=patches,
        files_changed=list(patches),
        diff_summary=summary,
    )
    await ContextEngine(CacheGateway(sources)).build(state)
    wrapper = _looks_like_cross_pr_wrapper(state.files_changed, summary)
    tasks = await Planner(Mock(), build_registry()).plan(state) if wrapper else []
    raw = json.loads((root / "optimized" / "prs" / slot / "state.json").read_bytes())["findings"]
    probes = [
        Finding(
            id=f"probe_{i}",
            file=f["file"],
            line=f["line"],
            reviewer=f["reviewer"],
            category="bug",
            message="Coordinate probe",
            severity="warning",
            confidence=0.9,
        )
        for i, f in enumerate(raw)
        if f["reviewer"] == "correctness_reviewer"
    ]
    by_id = {f.id: f for f in probes}
    baseline = CalibrationContext.from_state(StateStore(impact_manifest=state.impact_manifest))
    old = await capture(probes, summary, baseline)
    new = await capture(probes, summary, CalibrationContext.from_state(state))
    linked = [set(), set()]
    complete = [set(), set()]
    pairs = 0
    changed = 0
    wiki_loss = 0
    wiki_before = 0
    wiki_after = 0
    for previous, current in zip(old, new, strict=True):
        judge, ids, payload, _ = current
        if previous[:2] != current[:2] or previous[2].get("related_source"):
            raise ValueError("batch or baseline mismatch")
        if previous != current:
            changed += 1
            if not payload.get("related_source"):
                raise ValueError("unrelated request changed")
        old_rows, new_rows = wiki_rows(previous[2]), wiki_rows(payload)
        wiki_loss += len(old_rows - new_rows)
        wiki_before += len(old_rows)
        wiki_after += len(new_rows)
        for item in payload.get("related_source", []):
            pairs += 1
            for ident in item["finding_ids"]:
                if ident not in ids:
                    raise ValueError("foreign probe")
                check_relation(item, by_id[ident], head, sources)
                linked[judge].add(ident)
                if not item["partial_definition"]:
                    complete[judge].add(ident)
    if linked[0] != linked[1] or complete[0] != complete[1]:
        raise ValueError("inconsistent handoff")
    return dict(
        prs=1,
        probes=len(probes),
        coordinates=len({(f.file, f.line) for f in probes}),
        requests=len(new),
        changed_requests=changed,
        linked_probes=len(linked[0]),
        linked_coordinates=len({(by_id[i].file, by_id[i].line) for i in linked[0]}),
        complete_probes=len(complete[0]),
        prs_with_pairs=int(bool(linked[0])),
        pair_occurrences=pairs,
        wiki_loss=wiki_loss,
        wiki_before=wiki_before,
        wiki_after=wiki_after,
        context_chars_before=sum(r[3] for r in old),
        context_chars_after=sum(r[3] for r in new),
        wrappers=int(wrapper),
        wrapper_tasks=len(tasks),
    )


async def main(root: Path, output: Path):
    frozen = json.loads((root / "input-audit.json").read_bytes())["inputs"]
    workload = {row["index"]: row for row in json.loads((root / "workload.json").read_bytes())}
    rows = []
    totals = Counter()
    for name, digest in sorted(frozen.items()):
        path = root / "inputs" / name
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != digest:
            raise ValueError("input digest mismatch")
        counts = await measure(root, path.stem, json.loads(body), workload)
        totals.update(counts)
        rows.append(dict(slot=path.stem, **counts))
    if len(rows) != len(workload) or not rows:
        raise ValueError("incomplete workload")
    with output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(dict(totals))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(main(args.root, args.output))
