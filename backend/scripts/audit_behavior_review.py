"""Offline replay of behavior scheduling against the archived public8 first wave. No provider client."""

import argparse
import asyncio
import csv
import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from langchain_core.messages import AIMessage

from reviewforge.core.specs import build_registry
from reviewforge.core.state import Finding, StateStore
from reviewforge.engine import behavior
from reviewforge.engine.calibrator import CalibrationContext
from reviewforge.engine.context_engine import ContextEngine
from reviewforge.engine.coverage_ledger import CoverageStatus
from reviewforge.engine.escalation import PublicationGateReviewer
from reviewforge.engine.orchestrator import Orchestrator
from scripts.audit_related_source import CacheGateway


async def audit(inputs, archive, item):
    slot = item["slot"]
    raw = (inputs / f"{slot}.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != item["sha256"]:
        raise ValueError("Unexpected PR input")
    data = json.loads(raw)
    sources = (archive / "public8" / f"{slot}.sources.json").read_bytes()
    patches = {f["filename"]: f.get("patch") or "" for f in data["files"]}
    if (data["pr"]["head"]["sha"], data["pr"]["base"]["sha"]) != (item["head"], item["base"]):
        raise ValueError("Wrong revision")
    state = StateStore(
        repo=item["repo"],
        pr_number=item["number"],
        head_sha=item["head"],
        base_sha=item["base"],
        files_changed=list(patches),
        file_diffs=patches,
    )
    gateway = CacheGateway(json.loads(sources))
    await ContextEngine(gateway, behavior_review=True).build(state)
    model = Mock()
    model.ainvoke = AsyncMock(return_value=AIMessage(content='{"findings":[]}'))
    runtime = Orchestrator(
        build_registry(),
        gateway,
        Mock(),
        model,
        model,
        model,
        v3_enabled=True,
        v3_behavior_review=True,
        v3_evidence_mode="off",
    )
    await runtime._v3_compile_and_build_ledger(state)
    directory = archive / "public8-handoff-20261217" / slot
    run = json.loads((directory / "result.json").read_bytes())
    cov = run["summary"].get("v3_coverage")
    events = [json.loads(line) for p in (directory / "events").glob("*.jsonl") for line in p.read_bytes().splitlines()]
    cells = [e for e in events if e["_event"] in ("v3.coverage.cell_reviewed", "v3.coverage.cell_failed")]
    slots = []
    # Replay only actual second-wave slots. Keep first-wave failures, mandatory checks and unrelated work.
    if cov:
        first = {(e["unit_id"], e["dimension"]): e for e in cells[: cov["selected"]]}
        for event in cells[cov["selected"] :]:
            key = event["unit_id"], event["dimension"]
            (cell,) = [c for c in runtime._v3_ledger.cells if (c.unit_id, c.dimension.value) == key]
            cell.status = CoverageStatus.FAILED if first[key]["_event"].endswith("failed") else CoverageStatus.ABSTAINED
            cell.assigned_task_ids = ["historical-first"]
            slots.append(cell)
    kept = await runtime._route_behavior_reviews(state, "offline", slots, {}, set())
    routed = [q for q in state.behavior_questions if any(r["key"] == q.key for r in state.behavior_receipts.values())]
    prompts = [c.args[0][1].content for c in model.ainvoke.await_args_list]
    if (
        len(prompts) != len(routed)
        or len(routed) != len(slots) - len(kept)
        or any(sum(q.prompt() in text for text in prompts) != 1 for q in routed)
        or any(t.status != "completed" for t in state.list_tasks())
    ):
        raise ValueError(f"Prompt delivery mismatch for {slot}")
    # A fixture anchored at each first site measures downstream projection only.
    # Do not insert it into review state or attribute a finding to the model.
    excerpts = complete = locations = 0
    for q in routed:
        anchor = q.sites[0]
        probe = Finding(file=anchor.path, line=anchor.start, message="Offline navigation fixture")
        behavior.bind(state, q, [probe.id])
        rendered = CalibrationContext.from_state(state).render([probe])
        packets = json.loads(rendered or "{}").get("behavior_source", [])
        for packet in packets:
            if packet["head"] != state.head_sha or packet["finding_id"] != probe.id:
                raise ValueError("Calibration binding mismatch")
            for site, original in zip(packet["sites"], q.sites, strict=True):
                if site["path"] != original.path or site["start"] != original.start:
                    raise ValueError("Calibration location mismatch")
                text = site.get("text", "")
                if not text:
                    continue
                if (text != original.text and not original.text.startswith(text + "\n")) or (
                    not site["partial"] and (original.partial or text != original.text)
                ):
                    raise ValueError("Calibration changed an excerpt")
                excerpts += 1
                complete += int(not site["partial"])
        message = PublicationGateReviewer._build_prompt(None, probe, state)[1].content
        locations += int(all(site.path in message for site in q.sites))
    return dict(
        slot=slot,
        sources_sha256=hashlib.sha256(sources).hexdigest(),
        available=len(state.behavior_questions),
        repeat_slots=len(slots) if cov else "",
        delivered=len(routed),
        sites=sum(len(q.sites) for q in routed),
        kinds="|".join(q.kind for q in routed),
        routes="|".join(q.route for q in routed),
        remaining=len(kept) if cov else "",
        probe_excerpts=excerpts,
        probe_nonpartial=complete,
        probe_gate_paths=locations,
    )


async def main(args):
    items = json.loads((args.archive / "public8" / "selection.json").read_bytes())
    rows = [await audit(args.inputs, args.archive, item) for item in items]
    with args.output.open("x", encoding="utf8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, required=True)
    parser.add_argument("--archive", type=Path, default=Path(__file__).resolve().parents[2] / ".reviewforge")
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(main(parser.parse_args()))
