"""Offline prompt replay on frozen PR metadata and a partial HTTP cache, with no remote fallback."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, unquote, urlsplit

from langchain_core.messages import AIMessage

from reviewforge.core.specs import build_registry
from reviewforge.core.state import ReviewTask, StateStore
from reviewforge.engine.context_engine import ContextEngine
from reviewforge.engine.detectors.unified_diff import iter_right_lines
from reviewforge.engine.orchestrator import Orchestrator
from reviewforge.engine.reviewers import CorrectnessReviewer


def cached_sources(directory: Path, repo: str, head: str) -> dict[str, str]:
    result = {}
    for path in sorted(directory.glob("*.json")):
        entry = json.loads(path.read_bytes())
        url = urlsplit(entry["url"])
        prefix = f"/repos/{repo}/contents/"
        if (
            entry["status"] != 200
            or url.hostname != "api.github.com"
            or not unquote(url.path).startswith(prefix)
            or parse_qs(url.query).get("ref") != [head]
        ):
            continue
        name = unquote(url.path)[len(prefix) :]
        try:
            text = bytes.fromhex(entry["body"]).decode("utf-8")
        except UnicodeDecodeError:
            continue
        if name in result and result[name] != text:
            raise ValueError("conflicting versions of the same source")
        result[name] = text
    return result


class CacheGateway:
    def __init__(self, sources):
        self.sources = sources
        self.reads = Counter()

    async def ensure_file_diffs(self, state):
        if state.file_diffs is None:
            raise ValueError("missing PR inputs")

    async def invoke(self, name, args, state, **kwargs):
        if name == "search_code":
            paths = sorted(path for path, source in self.sources.items() if args["pattern"] in source)
            return "[search scope: snapshot_complete=false]\n" + "\n".join(f"- {path}:1" for path in paths)
        path = args["file_path"]
        if name == "read_diff":
            return state.file_diffs[path]
        if name != "read_file":
            raise ValueError(name)
        self.reads[path] += 1
        return self.sources[path]


def fingerprint(path: str, line: int, text: str) -> str:
    value = json.dumps([path, line, " ".join(text.split())])
    return hashlib.sha256(value.encode()).hexdigest()


def recorded_groups(root: Path, slot: str, pr: dict, patches: dict, workload: dict) -> list[list[str]]:
    row = workload[int(slot)]
    # The frozen input digest binds the repository even when its display name changed.
    if (row["pr_number"], row["head_sha"], row["base_sha"]) != (
        pr["number"],
        pr["head"]["sha"],
        pr["base"]["sha"],
    ):
        raise ValueError(f"workload mismatch in {slot}")
    folder = root / "optimized" / "prs" / slot
    binding = json.loads((folder / "binding.json").read_bytes())
    if binding["pipeline"] != "legacy" or not binding["v3"]["enabled"]:
        raise ValueError(f"unexpected pipeline in {slot}")
    tasks = json.loads((folder / "state.json").read_bytes())["tasks"]
    groups = [t["files"] for t in tasks if t["reviewer"] == "correctness_reviewer"]
    if not groups or any(not files or not set(files) <= patches.keys() for files in groups):
        raise ValueError(f"invalid task paths in {slot}")
    return groups


def visible_lines(files: list[str], content: str, manifest: dict, head: str) -> set[str]:
    diff = content.split("<<UNTRUSTED_DIFF>>\n", 1)[1].split("\n<<END_UNTRUSTED_DIFF>>", 1)[0]
    visible = set()
    sections = re.split(r"^### (.+)$", diff, flags=re.MULTILINE)
    for path, patch in zip(sections[1::2], sections[2::2], strict=True):
        if path not in files:
            raise ValueError("unexpected diff path")
        visible.update(fingerprint(path, n, text) for n, text in iter_right_lines(patch))
    for page in manifest.get("wiki_pages", []):
        if page["source"]["sha"] == head:
            for fact in page["facts"]:
                visible.add(fingerprint(page["source"]["path"], fact["line"], fact["evidence"]))
    return visible


async def replay(root: Path, source: Path, record: dict | None, baseline: dict | None, workload: dict | None) -> dict:
    data = json.loads(source.read_bytes())
    pr = data["pr"]
    repo = pr["base"]["repo"]["full_name"]
    head = pr["head"]["sha"]
    fork = (pr["head"]["repo"] or pr["base"]["repo"])["full_name"]
    patches = {row["filename"]: row.get("patch") or "" for row in data["files"]}
    sources = cached_sources(root / "http-cache" / source.stem, fork, head)
    gateway = CacheGateway(sources)
    state = StateStore(
        repo=repo,
        head_repo=fork,
        head_sha=head,
        base_sha=pr["base"]["sha"],
        pr_number=pr["number"],
        files_changed=list(patches),
        file_diffs=patches,
    )
    await ContextEngine(gateway).build(state)
    extra = sum(count for path, count in gateway.reads.items() if path not in patches)
    if extra > 4:
        raise ValueError("reference budget exceeded")
    model = Mock()
    model.ainvoke = AsyncMock(return_value=AIMessage(content='{"findings":[]}'))
    registry = build_registry()
    if workload is not None:
        # The frozen legacy run used V3. Recreate the shared pre-planning summary,
        # without injecting recorded findings, task rationales, or later closure state.
        engine = Orchestrator(registry, gateway, Mock(), model, model, model, v3_enabled=True, v3_evidence_mode="off")
        await engine._v3_compile_and_build_ledger(state)
        if "v3" not in state.impact_manifest:
            raise ValueError("missing semantic summary")
    reviewer = CorrectnessReviewer(model, registry, gateway)
    delivered = 0
    full = 0
    prompts = 0
    lost_lines = 0
    tasks_lost = 0
    gained_lines = 0
    previous_pairs = 0
    previous_full = 0
    metadata = Counter()
    semantic_prompts = 0
    semantic_losses = 0
    task_units = 0
    lost_task_units = 0
    groups = (
        recorded_groups(root, source.stem, pr, patches, workload) if workload is not None else [[p] for p in patches]
    )
    multi_prompts = 0
    distinct = set()
    distinct_full = set()
    multi_pairs = 0
    multi_full = 0
    for number, files in enumerate(groups):
        model.ainvoke.reset_mock()
        await reviewer.execute(ReviewTask(reviewer=reviewer.name, files=files), state)
        model.ainvoke.assert_awaited_once()
        content = model.ainvoke.call_args.args[0][1].content
        block = (
            content.split("## Impact Manifest", 1)[1]
            .split("<<UNTRUSTED_DIFF>>\n", 1)[1]
            .split("\n<<END_UNTRUSTED_DIFF>>")[0]
        )
        if len(block) > 3500:
            raise ValueError("impact budget exceeded")
        manifest = json.loads(block)
        semantic_prompts += int("v3" in manifest)
        for section in ("files", "references", "risk_signals", "wiki_pages", "sibling_invariants"):
            metadata[section] += len(manifest.get(section, []))
        key = json.dumps([source.stem, fork, head, workload is not None, number, files])
        current = visible_lines(files, content, manifest, head)
        units = {u["id"] for u in manifest.get("v3", {}).get("semantic", {}).get("units", []) if u["path"] in files}
        task_units += len(units)
        if record is not None:
            record[key] = dict(lines=sorted(current), units=sorted(units), semantic="v3" in manifest)
        prior = set(baseline[key]["lines"]) if baseline is not None else set()
        if baseline is not None:
            semantic_losses += int(baseline[key]["semantic"] and "v3" not in manifest)
            lost_task_units += len(set(baseline[key]["units"]) - units)
        prompts += int(bool(manifest.get("related_source")))
        if len(files) > 1:
            multi_prompts += int(bool(manifest.get("related_source")))
            multi_pairs += len(manifest.get("related_source", []))
            multi_full += sum(not pair["partial_definition"] for pair in manifest.get("related_source", []))
        for pair in manifest.get("related_source", []):
            required = set()
            if not set(files).intersection(pair["anchors"]) or pair["head"] != head:
                raise ValueError("scope mismatch")
            for field in ("call", "definition"):
                part = pair[field]
                start = part["start"] - 1
                lines = part["text"].split("\n")
                required.update(
                    fingerprint(part["path"], start + i, line) for i, line in enumerate(lines, 1) if line.strip()
                )
                if start < 0 or lines != sources[part["path"]].split("\n")[start : start + len(lines)]:
                    raise ValueError("source mismatch")
            identity = json.dumps(pair, sort_keys=True)
            distinct.add(identity)
            if not pair["partial_definition"]:
                distinct_full.add(identity)
            current.update(required)
            previous_pairs += int(required <= prior)
            previous_full += int(required <= prior and not pair["partial_definition"])
            delivered += 1
            full += int(not pair["partial_definition"])
        if baseline is not None:
            lost_lines += len(prior - current)
            tasks_lost += int(bool(prior - current))
            gained_lines += len(current - prior)
    return dict(
        prs=1,
        **metadata,
        paths=len(patches),
        cached=len(sources),
        cached_changed=len(set(patches) & sources.keys()),
        inspected=sum(p in sources and p in patches for p in gateway.reads),
        external_reads=extra,
        links=len(getattr(state, "related_source", [])),
        **(
            {
                "also_in_baseline": previous_pairs,
                "full_also_in_baseline": previous_full,
                "lost_lines": lost_lines,
                "lost_task_units": lost_task_units,
                "semantic_losses": semantic_losses,
                "gained_lines": gained_lines,
                "tasks_with_loss": tasks_lost,
            }
            if baseline is not None
            else {}
        ),
        semantic_prompts=semantic_prompts,
        task_units=task_units,
        distinct_pairs=len(distinct),
        distinct_full=len(distinct_full),
        prompts=len(groups),
        multi_prompts=sum(len(files) > 1 for files in groups),
        multi_prompts_with_pairs=multi_prompts,
        multi_pairs=multi_pairs,
        multi_full=multi_full,
        prompts_with_pairs=prompts,
        pairs_in_prompts=delivered,
        full_definition_pairs=full,
        prs_with_pairs=int(delivered > 0),
    )


async def main(root: Path, output: Path, record_path: Path | None, compare_path: Path | None, grouped: bool):
    record = {} if record_path else None
    baseline = json.loads(compare_path.read_bytes()) if compare_path else None
    workload = None
    if grouped:
        workload = {row["index"]: row for row in json.loads((root / "workload.json").read_bytes())}
    frozen = json.loads((root / "input-audit.json").read_bytes())["inputs"]
    rows = {}
    total = Counter()
    for source in sorted((root / "inputs").glob("*.json")):
        if source.stem.isdecimal():
            if hashlib.sha256(source.read_bytes()).hexdigest() != frozen[source.name]:
                raise ValueError(f"input digest mismatch in {source.name}")
            rows[source.stem] = await replay(root, source, record, baseline, workload)
            total.update(rows[source.stem])
    if not rows or len(rows) != len(frozen):
        raise ValueError("incomplete PR inputs")
    if baseline is not None and len(baseline) != total["prompts"]:
        raise ValueError("baseline task count mismatch")
    if record_path:
        record_path.write_text(json.dumps(record), encoding="utf-8")
    output.write_text(json.dumps(dict(totals=total, rows=rows), indent=2) + "\n", encoding="utf-8")
    print(total)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--grouped", action="store_true", help="Use archived legacy correctness task file groups")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--record-baseline", type=Path, help="Save hashes of visible diff and wiki lines from the old build"
    )
    mode.add_argument("--compare-baseline", type=Path, help="Check delivered pairs against a saved old build")
    args = parser.parse_args()
    asyncio.run(main(args.root, args.output, args.record_baseline, args.compare_baseline, args.grouped))
