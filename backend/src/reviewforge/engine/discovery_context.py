"""V5.1 context selected by changed behavior, with explicit source provenance.

Names and search hits are navigation, not resolved call edges. Selection never
cuts a function in half or treats an omitted block as evidence of absence.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from reviewforge.engine.symbol_extractor import extract_calls, extract_definitions


@dataclass
class DiscoveryBundle:
    sources: dict[str, dict[str, Any]] = field(default_factory=dict)
    relations: list[dict[str, Any]] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    scope: dict[str, Any] = field(default_factory=dict)

    def render(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)


def changed_lines(patch: str, side: str) -> set[int]:
    """Return changed positions, keeping deletion-only changes on their own side."""
    result: set[int] = set()
    old = new = 0
    in_hunk = False
    for line in patch.splitlines():
        match = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if match:
            old, new = int(match[1]), int(match[2])
            in_hunk = True
        elif not in_hunk or line.startswith("\\"):
            continue
        elif line.startswith("-"):
            if side == "base":
                result.add(old)
            old += 1
        elif line.startswith("+"):
            if side == "head":
                result.add(new)
            new += 1
        elif line.startswith(" "):
            old += 1
            new += 1
    return result


def source_record(state: Any, path: str, side: str, start: int, end: int, text: str) -> tuple[str, dict[str, Any]]:
    repo = state.repo if side == "base" else (state.head_repo or state.repo)
    sha = state.base_sha if side == "base" else state.head_sha
    record = {"repo": repo, "sha": sha, "side": side, "path": path, "start": start, "end": end, "text": text}
    digest = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
    return "source_" + digest[:24], {**record, "sha256": digest, "complete": True}


class DiscoveryContextBuilder:
    def __init__(self, gateway: Any, *, max_chars: int = 24000, max_relations: int = 4) -> None:
        self.gateway = gateway
        self.max_chars = max_chars
        self.max_relations = max_relations

    async def build(self, task: Any, state: Any) -> DiscoveryBundle:
        bundle = DiscoveryBundle()
        bundle.scope = {
            "title": state.pr_title,
            "body": state.pr_body[:4000],
            "body_complete": len(state.pr_body) <= 4000,
            "files": list(task.files or state.files_changed),
            "changed_ranges": {},
            "source_paths": {},
            "unavailable_patches": [],
        }
        remaining = self.max_chars
        # These are temporary parsing inputs; only selected, numbered originals
        # go to the model. Never confuse this host cache with delivered evidence.
        files: dict[tuple[str, str], str] = {}
        selected: set[tuple[str, str, int, int]] = set()
        navigation: list[tuple[str, str]] = []

        async def read(path: str, side: str) -> str | None:
            key = (path, side)
            if key in files:
                return files[key]
            try:
                raw = await self.gateway.invoke(
                    "read_file", {"file_path": path, "side": side}, state, agent_name=task.reviewer
                )
                if not isinstance(raw, str):
                    raise ValueError("source unavailable")
            except Exception as error:
                bundle.gaps.append(f"{side}:{path}: source unavailable ({type(error).__name__})")
                return None
            files[key] = raw
            return raw

        def include(path: str, side: str, raw: str, start: int, end: int) -> None:
            nonlocal remaining
            key = (path, side, start, end)
            if key in selected:
                return
            selected.add(key)
            text = "\n".join(f"{i}: {line}" for i, line in enumerate(raw.splitlines(), 1) if start <= i <= end)
            if len(text) > remaining:
                bundle.gaps.append(f"{side}:{path}:{start}-{end}: original omitted by context budget; read on demand")
                return
            identity, record = source_record(state, path, side, start, end, text)
            bundle.sources[identity] = record
            remaining -= len(text)

        for path in task.files or state.files_changed:
            patch = await self.gateway.invoke("read_diff", {"file_path": path}, state, agent_name=task.reviewer) or ""
            if not patch:
                bundle.gaps.append(f"{path}: textual patch unavailable")
                bundle.scope["unavailable_patches"].append(path)
            bundle.scope["changed_ranges"][path] = {
                side: sorted(changed_lines(patch, side)) for side in ("base", "head")
            }
            change = state.file_changes.get(path)
            bundle.scope["source_paths"][path] = {"base": getattr(change, "previous_path", "") or path, "head": path}
            for side in ("base", "head"):
                status = getattr(change, "status", "")
                if (side == "base" and status == "added") or (side == "head" and status == "removed"):
                    continue
                actual_path = (getattr(change, "previous_path", "") or path) if side == "base" else path
                raw = await read(actual_path, side)
                if raw is None:
                    continue
                positions = changed_lines(patch, side)
                symbols = extract_definitions(raw, actual_path)
                relevant = [
                    s
                    for s in symbols
                    if s.end_line and positions.intersection(range(s.start_line or s.line, s.end_line + 1))
                ]
                # Prefer the smallest enclosing functions; class bodies would
                # otherwise displace their methods and unrelated declarations.
                functions = [s for s in relevant if s.symbol_type != "class"]
                relevant = functions or relevant
                covered: set[int] = set()
                for symbol in relevant:
                    start, end = symbol.start_line or symbol.line, symbol.end_line
                    include(actual_path, side, raw, start, end)
                    covered.update(range(start, end + 1))
                    body = "\n".join(raw.splitlines()[start - 1 : end])
                    calls = sorted({c.callee for c in extract_calls(body, actual_path) if c.callee != symbol.name})
                    bundle.relations.append(
                        {"path": path, "side": side, "symbol": symbol.name, "calls": calls, "resolved": False}
                    )
                    if side == "head":
                        navigation.extend((name, "callee") for name in calls)
                        navigation.append((symbol.name, "caller"))
                for line in sorted(positions - covered):
                    start, end = max(1, line - 8), min(len(raw.splitlines()), line + 8)
                    include(actual_path, side, raw, start, end)
                    bundle.gaps.append(f"{side}:{actual_path}:{line}: no complete enclosing declaration resolved")

        # A small, deterministic first hop. Unresolved names remain visible so
        # the agent can choose additional investigations instead of trusting a graph.
        names = sorted(set(navigation))
        if len(names) > self.max_relations:
            bundle.gaps.append(
                f"{len(names) - self.max_relations} named relationships deferred to on-demand investigation"
            )
        for name, direction in names[: self.max_relations]:
            try:
                hits = await self.gateway.invoke(
                    "search_code", {"pattern": r"\b" + re.escape(name) + r"\b"}, state, agent_name=task.reviewer
                )
            except Exception as error:
                bundle.gaps.append(f"{direction}:{name}: navigation unavailable ({type(error).__name__})")
                continue
            for path, line in re.findall(r"^- (.+?):(\d+)(?::.*)?$", hits or "", re.MULTILINE)[:2]:
                raw = await read(path, "head")
                if raw is None:
                    continue
                enclosing = [
                    s
                    for s in extract_definitions(raw, path)
                    if s.end_line and (s.start_line or s.line) <= int(line) <= s.end_line
                ]
                if enclosing:
                    symbol = min(enclosing, key=lambda s: s.end_line - (s.start_line or s.line))
                    include(path, "head", raw, symbol.start_line or symbol.line, symbol.end_line)
                else:
                    bundle.gaps.append(f"{direction}:{name}:{path}:{line}: no complete declaration; read on demand")
        return bundle
