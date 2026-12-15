"""Check final verification with a supplied claim on two local snapshots using OpenCode Go."""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import httpx

from reviewforge.core.change_manifest import populate_file_changes
from reviewforge.core.specs import build_registry
from reviewforge.core.state import Finding, StateStore
from reviewforge.engine import model_router
from reviewforge.engine.context_engine import ContextEngine
from reviewforge.engine.escalation import PublicationGateReviewer
from reviewforge.tools.gateway import ToolGateway
from scripts.run_thesis_go import BASE, MODEL, FixtureGitHub, Receipts, block_sync, pipeline, settings, single, write


def fixture(variant):
    caller = "from totals import aggregate\ndef checkout(values):\n    return aggregate(values) + 1\n"
    body = ("return sum(values) if values else None", "return sum(values)")[variant]
    sources = {"change.py": caller, "totals.py": f"def aggregate(values):\n    {body}\n"}
    head = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()
    diffs = {"change.py": "@@ -0,0 +1,3 @@\n+" + caller.strip().replace("\n", "\n+")}
    return dict(sources=sources, input_sha256=head, file_diffs=diffs, pr_number=1)


async def prepare(variant, navigation):
    item = fixture(variant)
    head, diffs = item["input_sha256"], item["file_diffs"]
    body = item["sources"]["totals.py"].splitlines()[1].strip()
    github = FixtureGitHub(item)
    state = StateStore(repo="demo/fixtures", pr_number=1, head_sha=head, files_changed=["change.py"], file_diffs=diffs)
    populate_file_changes(state, github.files)
    gateway = ToolGateway(build_registry(), github, pipeline_mode="legacy")
    await ContextEngine(gateway).build(state)
    if len(state.related_source) != 1 or state.related_source[0]["definition"]["path"] != "totals.py":
        raise ValueError("Missing contract location")
    if not navigation:
        state.related_source = []
    finding = Finding(
        file="change.py",
        line=3,
        reviewer="correctness_reviewer",
        status="confirmed",
        category="bug",
        severity="warning",
        confidence=0.9,
        message="checkout([]) raises TypeError when adding 1 to None.",
        suggestion="Ensure the empty-cart subtotal is numeric.",
    )
    return gateway, state, finding, body


async def run(cfg, directory, variant, navigation, mode="gate"):
    item = fixture(variant)
    body = item["sources"]["totals.py"].splitlines()[1].strip()
    if mode == "gate":
        gateway, state, finding, body = await prepare(variant, navigation)
    directory.mkdir(parents=True, exist_ok=False)
    receipts = Receipts(directory, {"single": 1, "pipeline": 24, "gate": 4}[mode])
    router = model_router.ModelRouter(cfg.llm, max_retries=0)
    for name in {*model_router.ROLE_MAP, "reviewer"}:
        role = router.effective(name)
        if role["model"] != MODEL or role["base_url"].rstrip("/") != BASE or not role["api_key"]:
            raise ValueError("Unexpected role route: " + name)
    observations = []

    async def record(request):
        messages = json.loads(request.content)["messages"]
        observations.append(
            dict(
                navigation=any("跨文件静态线索" in (m.get("content") or "") for m in messages),
                source_in_prompt=any(body in (m.get("content") or "") for m in messages if m["role"] == "user"),
                definition=any(m["role"] == "tool" and body in m["content"] for m in messages),
                calls=[t["function"] for m in messages for t in m.get("tool_calls", [])],
            )
        )
        return await receipts.send(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
        with (
            httpx.Client(transport=httpx.MockTransport(block_sync)) as sync,
            patch.object(
                model_router, "client_options", return_value={"http_async_client": client, "http_client": sync}
            ),
        ):
            if mode == "gate":
                gate = PublicationGateReviewer(
                    router.get_llm("publication_gate"), gateway, max_steps=4, max_tokens=8192
                )
                result = await gate.escalate(finding, state)
                report = dict(finding=result.to_dict(), status=result.status)
            elif mode == "single":
                report = await single(item, router)
            else:
                report = await pipeline(item, router, cfg, directory)
    report.update(
        head=item["input_sha256"], observations=observations, requests=receipts.count, provider_stop=receipts.stopped
    )
    write(directory / "result.json", report)
    if receipts.stopped or not observations or (mode == "gate" and observations[0]["navigation"] != navigation):
        raise RuntimeError("Gate experiment interrupted or wrong prompt")
    print(directory.name, report["status"], observations[-1]["definition"], flush=True)


async def main(args):
    cfg = settings(args.settings)
    if args.end_to_end:
        # Both snapshots expose byte-identical diffs. Use the one single-shot response for both.
        await run(cfg, args.out / "single", 0, False, "single")
        for variant in (1, 0):
            await run(cfg, args.out / f"pipeline-{variant}", variant, True, "pipeline")
        return
    for variant, navigation in [(0, False), (1, True), (0, True), (1, False)]:
        await run(cfg, args.out / f"{variant}-{int(navigation)}", variant, navigation)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--end-to-end", action="store_true", help="Run the identical diff and both pipelines without a claim"
    )
    asyncio.run(main(parser.parse_args()))
