"""Offline routing and evidence audit for the generated, label-free small PRs."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
from collections import Counter
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from langchain_core.messages import AIMessage

from reviewforge.core.specs import build_registry
from reviewforge.core.state import StateStore
from reviewforge.engine.context_engine import ContextEngine
from reviewforge.engine.planner import Planner
from reviewforge.engine.reviewers import CorrectnessReviewer
from scripts.audit_related_source import CacheGateway
from scripts.thesis_pairs import digest


async def audit(item, registry):
    if set(item) != {"pr_number", "input_sha256", "sources", "file_diffs"}:
        raise ValueError("unexpected input fields")
    sources, diffs = item["sources"], item["file_diffs"]
    if digest(dict(sources=sources, file_diffs=diffs)) != item["input_sha256"]:
        raise ValueError("input digest mismatch")
    patch = diffs["change.py"]
    lines = len(sources["change.py"].splitlines())
    state = StateStore(
        repo="demo/fixtures",
        pr_number=item["pr_number"],
        head_sha=item["input_sha256"],
        files_changed=["change.py"],
        file_diffs=diffs,
        diff_summary=f"--- change.py (+{lines} -0)\n{patch}",
    )
    gateway = CacheGateway(sources)
    await ContextEngine(gateway).build(state)
    planning = Mock()
    planning.ainvoke = AsyncMock(return_value=AIMessage(content='{"tasks":[]}'))
    tasks = await Planner(planning, registry).plan(state)
    model = Mock()
    model.ainvoke = AsyncMock(return_value=AIMessage(content='{"findings":[]}'))
    reviewer = CorrectnessReviewer(model, registry, gateway)
    selected = [task for task in tasks if task.reviewer == reviewer.name and "change.py" in task.files]
    if len(selected) > 1:
        raise ValueError("duplicate correctness task")
    has_patch = False
    has_helper = False
    if selected:
        await reviewer.execute(selected[0], state)
        model.ainvoke.assert_awaited_once()
        user = model.ainvoke.call_args.args[0][1].content
        diff = user.split("<<UNTRUSTED_DIFF>>\n", 1)[1].split("\n<<END_UNTRUSTED_DIFF>>", 1)[0]
        has_patch = f"### change.py\n{patch}" in diff
        context = (
            user.split("## Impact Manifest", 1)[1]
            .split("<<UNTRUSTED_DIFF>>\n", 1)[1]
            .split("\n<<END_UNTRUSTED_DIFF>>", 1)[0]
        )
        for pair in json.loads(context).get("related_source", []):
            if pair["head"] != state.head_sha or pair["call"]["path"] != "change.py":
                raise ValueError("unexpected evidence revision or caller")
            if pair["definition"]["path"] == "rules.py" and not pair["partial_definition"]:
                if pair["definition"]["text"] != sources["rules.py"].rstrip("\n"):
                    raise ValueError("inconsistent dependency excerpt")
                has_helper = True
    return dict(
        planning_requests=planning.ainvoke.await_count,
        correctness_requests=len(selected),
        full_patch=int(has_patch),
        external_dependency=int("rules.py" in sources),
        full_helper=int(has_helper),
    )


async def main(path, output):
    rows = []
    totals = Counter()
    registry = build_registry()
    for item in json.loads(path.read_bytes())["prs"]:
        stats = await audit(item, registry)
        rows.append(dict(pr_number=item["pr_number"], input_sha256=item["input_sha256"], **stats))
        totals.update(stats)
    if (
        len(rows) != 40
        or len({r["input_sha256"] for r in rows}) != 40
        or {r["pr_number"] for r in rows} != set(range(1, 41))
    ):
        raise ValueError("incomplete or duplicate inputs")
    with output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(dict(totals))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(main(args.inputs, args.output))
