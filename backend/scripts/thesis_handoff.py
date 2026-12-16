"""Exercise the disputed-claim handoff or full legacy review on a local two-file PR."""

import argparse
import asyncio
import hashlib
import json
import logging
from pathlib import Path
from unittest.mock import patch

import httpx

from reviewforge.core.state import Finding, ReviewTask
from reviewforge.engine.calibrator import CalibrationContext, DynamicCalibrator
from reviewforge.engine.context_engine import ContextEngine
from reviewforge.engine.escalation import PublicationGateReviewer
from reviewforge.engine.reviewers import CorrectnessReviewer
from scripts import run_thesis_go as go


def fixture(fixed):
    sources = {
        "routes.py": (
            "class Directory:\n"
            "    def __init__(self, routes):\n"
            "        self.routes = routes\n\n"
            "    def stops(self, name):\n"
            "        return self.routes.get(name)\n"
        ),
        "change.py": (
            "from routes import Directory\n\n\n"
            "def stop_count(directory: Directory, name: str) -> int:\n"
            '    """Return zero for an unknown route."""\n'
            "    stops = directory.stops(name)\n"
            + ("    return len(stops) if stops is not None else 0\n" if fixed else "    return len(stops)\n")
        ),
    }
    head = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()
    diffs = {k: f"@@ -0,0 +1,{len(v.splitlines())} @@\n+" + v.rstrip().replace("\n", "\n+") for k, v in sources.items()}
    return dict(sources=sources, file_diffs=diffs, input_sha256=head, pr_number=1 + int(fixed))


def claims():
    return [
        Finding(
            id=key,
            file=path,
            line=line,
            reviewer="correctness_reviewer",
            severity="warning",
            confidence=0.8,
            category=category,
            message=message,
        )
        for key, path, line, category, message in (
            (
                "finding_7b089a12",
                "routes.py",
                6,
                "missing-default",
                "For an unknown route, stops returns None and its caller tries to measure the length of None, "
                "raising TypeError instead of returning zero.",
            ),
            (
                "finding_031fc081",
                "change.py",
                7,
                "null-length",
                "stop_count passes None from the route lookup to len on an unknown route, "
                "so it raises TypeError rather than returning zero.",
            ),
        )
    ]


def method_fixture(number):
    examples = [
        ("Warehouse", "bins", "def stock(store: Warehouse):\n    return sum(store.bins())", "None", "[]"),
        (
            "Planner",
            "bounds",
            "def span(store: Planner):\n    left, right = store.bounds()\n    return right - left",
            "(1, 4, 9)",
            "(1, 4)",
        ),
        (
            "Catalog",
            "metadata",
            'def caption(store: Catalog):\n    return store.metadata()["label"]',
            '{"title": "news"}',
            '{"label": "news"}',
        ),
    ]
    cls, method, function, bad, good = examples[(number - 1) // 2]
    caller = f"from service import {cls}\n\n{function}\n"
    service = (
        f"class Archive:\n    def {method}(self):\n        return {good}\n\n"
        f"class Preview:\n    def {method}(self):\n        return {bad}\n\n"
        f"class {cls}:\n    def {method}(self):\n        return {bad if number % 2 else good}\n"
    )
    sources = {"change.py": caller, "service.py": service}
    head = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()
    patch = f"@@ -0,0 +1,{len(caller.splitlines())} @@\n+" + caller.rstrip().replace("\n", "\n+")
    return dict(sources=sources, file_diffs={"change.py": patch}, input_sha256=head, pr_number=number)


async def prepare(item):
    github = go.FixtureGitHub(item)
    state = go.StateStore(
        repo="demo/fixtures",
        pr_number=item["pr_number"],
        head_sha=item["input_sha256"],
        files_changed=list(item["file_diffs"]),
        file_diffs=item["file_diffs"],
        diff_summary="\n".join(f"--- {f['filename']} (+{f['additions']} -0)\n{f['patch']}" for f in github.files),
    )
    go.populate_file_changes(state, github.files)
    registry = go.build_registry()
    gateway = go.ToolGateway(registry, github, pipeline_mode="legacy")
    await ContextEngine(gateway).build(state)
    return state, registry, gateway


async def discovery(item, router):
    state, registry, gateway = await prepare(item)
    reviewer = CorrectnessReviewer(router.get_llm("correctness_reviewer"), registry, gateway)
    reviewer._output_language = "en"
    findings = await reviewer.execute(ReviewTask(reviewer=reviewer.name, files=state.files_changed), state)
    return dict(findings=[f.to_dict() for f in findings], static_links=len(state.related_source))


async def disputed(item, router, cfg):
    state, registry, gateway = await prepare(item)
    judge = DynamicCalibrator(router.get_llm("verifier"), registry)
    findings = await judge._judge_round(claims(), state.diff_summary, CalibrationContext.from_state(state))
    result = dict(
        judgments=[f.to_dict() for f in findings],
        static_links=len(state.related_source),
        locations={key[1]: sites for key, sites in state.calibration_locations.items()},
        gates=[],
    )
    gate = PublicationGateReviewer(
        router.get_llm("publication_gate"),
        gateway,
        max_steps=cfg.publication_gate_max_steps,
        max_tokens=cfg.publication_gate_max_tokens,
    )
    for finding in findings:
        if finding.status == "confirmed":
            result["gates"].append((await gate.escalate(finding, state)).to_dict())
    return result


async def run(item, mode, directory, cfg):
    directory.mkdir(parents=True, exist_ok=False)
    receipts = go.Receipts.for_public_pr(directory)
    router = go.model_router.ModelRouter(cfg.llm)
    for name in {*go.model_router.ROLE_MAP, "reviewer"}:
        role = router.effective(name)
        if role["model"] != go.MODEL or role["base_url"].rstrip("/") != go.BASE or not role["api_key"]:
            raise ValueError("Unexpected route for " + name)
    go.write(directory / "input.json", item)
    observations = []

    async def send(request):
        messages = json.loads(request.content)["messages"]
        tools = "\n".join(m["content"] for m in messages if m["role"] == "tool")
        if mode == "discovery":
            body = "\n".join(item["sources"]["service.py"].splitlines()[-2:])
            observations.append(
                dict(
                    method_body=any(
                        body in m["content"].replace("\\n", "\n").replace('\\"', '"')
                        and '"related_source"' in m["content"]
                        for m in messages
                        if m["role"] == "user"
                    )
                )
            )
            return await receipts.send(request)
        observations.append(
            dict(
                navigation=any("同批候选涉及" in (m.get("content") or "") for m in messages),
                producer="return self.routes.get(name)" in tools,
                consumer="return len(stops)" in tools,
            )
        )
        return await receipts.send(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        with (
            httpx.Client(transport=httpx.MockTransport(go.block_sync)) as sync,
            patch.object(
                go.model_router, "client_options", return_value={"http_async_client": client, "http_client": sync}
            ),
        ):
            if mode == "discovery":
                result = await discovery(item, router)
            elif mode == "disputed":
                result = await disputed(item, router, cfg)
            else:
                result = await go.pipeline(item, router, cfg, directory)
    result.update(observations=observations, provider_stop=receipts.stopped)
    go.write(directory / "result.json", result)
    if receipts.stopped:
        raise RuntimeError("Provider stopped")


async def main(args):
    cfg = go.settings(args.settings)
    if args.mode == "discovery":
        for i in [1, 4, 5, 2, 3, 6]:
            await run(method_fixture(i), args.mode, args.out / f"{i:02}", cfg)
        return
    for fixed in (False, True):
        await run(fixture(fixed), args.mode, args.out / ("fixed" if fixed else "bug"), cfg)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--mode", choices=["disputed", "pipeline", "discovery"], required=True)
    logging.disable(logging.CRITICAL)
    asyncio.run(main(parser.parse_args()))
