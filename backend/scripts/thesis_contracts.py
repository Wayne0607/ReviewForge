"""Frozen Python development pairs. The reviewer receives only the snapshot and its diff."""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import httpx

from scripts import run_thesis_go as go

# Same changed code within each pair, only an unchanged dependency differs.
CASES = (
    (
        "from rates import estimate\ndef receipt(items):\n    return round(estimate(items), 2)",
        "rates",
        "from tariff import quote\ndef estimate(items):\n    return quote(items)",
        "tariff",
        "def quote(items):\n    return sum(items) if items else None",
        "def quote(items):\n    return sum(items)",
    ),
    (
        "from catalog import lookup\ndef display(code):\n    return lookup(code)['title']",
        "catalog",
        "from records import fetch as read_row\ndef lookup(code):\n    return read_row(code)",
        "records",
        "def fetch(code):\n    return {'name': str(code)}",
        "def fetch(code):\n    return {'title': str(code)}",
    ),
    (
        "from periods import span as bounds\ndef width(day):\n    first, last = bounds(day)\n    return last - first",
        "periods",
        "from calendar_math import interval\ndef span(day):\n    return interval(day)",
        "calendar_math",
        "def interval(day):\n    return day, day + 1, day + 2",
        "def interval(day):\n    return day, day + 2",
    ),
    (
        "from directory import label\ndef heading(key):\n    return label(key).upper()",
        "directory",
        "from store import resolve\ndef label(key):\n    return resolve(key)",
        "store",
        "def resolve(key):\n    return (str(key), True)",
        "def resolve(key):\n    return str(key)",
    ),
    (
        "from invoices import subtotal\ndef payable(lines):\n    return subtotal(lines) + 5",
        "",
        "",
        "invoices",
        "def subtotal(lines):\n    return str(sum(lines))",
        "def subtotal(lines):\n    return sum(lines)",
    ),
)


def snapshot(number):
    if not 1 <= number <= 10:
        raise ValueError("invalid sample")
    caller, module, wrapper, dep, left, right = CASES[(number - 1) // 2]
    sources = {"change.py": caller + "\n"}
    if module:
        sources[module + ".py"] = wrapper + "\n"
    changed = list(sources) if number in (7, 8) else ["change.py"]
    sources[dep + ".py"] = (left if number % 2 else right) + "\n"
    patches = {
        p: f"@@ -0,0 +1,{len(sources[p].splitlines())} @@\n+" + sources[p].rstrip("\n").replace("\n", "\n+")
        for p in changed
    }
    data = dict(sources=sources, file_diffs=patches, pr_number=1)
    data["input_sha256"] = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return data


async def run(number, cfg, out):
    item = snapshot(number)
    directory = out / f"{number:02}"
    directory.mkdir(parents=True, exist_ok=False)
    receipts = go.Receipts(directory, 32)
    router = go.model_router.ModelRouter(cfg.llm, max_retries=0)
    for name in {*go.model_router.ROLE_MAP, "reviewer"}:
        role = router.effective(name)
        if role["model"] != go.MODEL or role["base_url"].rstrip("/") != go.BASE or not role["api_key"]:
            raise ValueError("Unexpected route")
    evidence = list(item["sources"].values())[-1].splitlines()[-1].strip()
    observations = []

    async def record(request):
        messages = json.loads(request.content)["messages"]
        observations.append(
            dict(
                prompt=any(m["role"] == "user" and evidence in (m.get("content") or "") for m in messages),
                tool=any(m["role"] == "tool" and evidence in (m.get("content") or "") for m in messages),
                gate=any("最终发布仲裁器" in (m.get("content") or "") for m in messages),
                calls=[t["function"] for m in messages for t in m.get("tool_calls", [])],
            )
        )
        return await receipts.send(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
        with (
            httpx.Client(transport=httpx.MockTransport(go.block_sync)) as sync,
            patch.object(
                go.model_router, "client_options", return_value={"http_async_client": client, "http_client": sync}
            ),
        ):
            result = await go.pipeline(item, router, cfg, directory)
    result.update(
        head=item["input_sha256"],
        observations=observations,
        requests=receipts.count,
        source=str(Path(go.model_router.__file__).resolve()),
        provider_stop=receipts.stopped,
    )
    go.write(directory / "result.json", result)
    print(number, result["status"], len(result["comments"]), flush=True)
    if receipts.stopped or not observations:
        raise RuntimeError("Stop after provider error")


async def main(args):
    cfg = go.settings(args.settings)
    if len(set(args.pr)) != len(args.pr):
        raise ValueError("Repeated sample")
    for number in args.pr:
        await run(number, cfg, args.out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--pr", nargs="+", type=int, choices=range(1, 11), required=True)
    asyncio.run(main(parser.parse_args()))
