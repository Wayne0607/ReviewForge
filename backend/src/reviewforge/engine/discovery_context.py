"""V5.1 context selected by changed behavior, with explicit source provenance.

Names and search hits are navigation, not resolved call edges. Selection never
cuts a function in half or treats an omitted block as evidence of absence.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from reviewforge.engine.symbol_extractor import extract_calls, extract_definitions
from reviewforge.tools.source_excerpt import project_read_file, project_tool_result


@dataclass
class DiscoveryBundle:
    sources: dict[str, dict[str, Any]] = field(default_factory=dict)
    relations: list[dict[str, Any]] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    scope: dict[str, Any] = field(default_factory=dict)
    projection_limit: int = 0

    def render(self) -> str:
        scope = dict(self.scope)
        scope["changed_ranges"] = {
            path: {side: compact_ranges(lines) for side, lines in sides.items()}
            for path, sides in scope.get("changed_ranges", {}).items()
        }
        relations = [
            {**row, "calls": row["calls"][:8], "calls_omitted": max(0, len(row["calls"]) - 8)}
            for row in self.relations[:8]
        ]
        projection = {
            "sources": self.sources,
            "scope": scope,
            "relations": relations,
            "relations_omitted": max(0, len(self.relations) - len(relations)),
            "gaps": self.gaps[:8],
            "gaps_omitted": max(0, len(self.gaps) - 8),
        }
        text = json.dumps(projection, ensure_ascii=False)
        if self.projection_limit and len(text) > self.projection_limit:
            # A pathological scope/very small configured budget cannot be
            # silently presented as complete. Full scope stays in SQLite.
            fallback = '{"incomplete":true,"next":"Read task diffs and source originals on demand"}'
            return fallback if len(fallback) <= self.projection_limit else ""
        return text

    def fit(self, max_chars: int) -> None:
        """Bound the entire initial projection, retaining only delivered IDs."""
        self.projection_limit = 0
        while len(self.render()) > max_chars and self.sources:
            identity = next(reversed(self.sources))
            source = self.sources.pop(identity)
            self.gaps.append(
                f"{source['side']}:{source['path']}:{source['start']}-{source['end']}: "
                "original deferred; read as needed"
            )
        if len(self.render()) > max_chars:
            self.sources.clear()
            self.gaps.append("Initial scope metadata exceeds projection budget; read scope on demand")
        self.projection_limit = max_chars


def compact_ranges(positions: list[int] | set[int]) -> list[list[int]]:
    result: list[list[int]] = []
    for line in sorted(set(positions)):
        if result and line <= result[-1][1] + 1:
            result[-1][1] = line
        else:
            result.append([line, line])
    return result


@lru_cache(maxsize=32)
def _definitions(raw: str, path: str):
    """Fixed-content cache; discovery only reads these symbol records."""
    return tuple(extract_definitions(raw, path))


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


def original_read_receipt(
    state: Any, args: dict[str, Any], raw: Any, *, limit: int = 12000
) -> tuple[str, dict[str, Any] | None, str]:
    """One provenance adapter for discovery and verification read_file results.

    A source ID binds the intact delivered range, while read_scope states which
    requested rows were omitted. A failed/empty/overlong-line read is navigation,
    never an original that can satisfy a citation or a coverage obligation.
    """
    excerpt = project_read_file(args, raw, limit=limit)
    if excerpt is None:
        return "", None, project_tool_result("read_file", args, raw, limit=limit)
    identity, original = source_record(
        state, args["file_path"], args.get("side", "head"), excerpt.start, excerpt.end, excerpt.text
    )
    payload = {
        "source_id": identity,
        **original,
        "read_scope": {
            "requested_start": excerpt.requested_start,
            "requested_end": excerpt.requested_end,
            "request_complete": excerpt.request_complete,
            "note": "Only the delivered source range is evidence; omitted code cannot prove absence.",
        },
    }
    return identity, original, json.dumps(payload, ensure_ascii=False)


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
        pending_sources: dict[str, dict[str, Any]] = {}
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
            key = (path, side, start, end)
            if key in selected:
                return
            selected.add(key)
            text = "\n".join(f"{i}: {line}" for i, line in enumerate(raw.splitlines(), 1) if start <= i <= end)
            identity, record = source_record(state, path, side, start, end, text)
            pending_sources[identity] = record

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
                symbols = await asyncio.to_thread(_definitions, raw, actual_path)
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
                    calls = sorted(
                        {
                            c.callee
                            for c in await asyncio.to_thread(extract_calls, body, actual_path)
                            if c.callee != symbol.name
                        }
                    )
                    bundle.relations.append(
                        {"path": path, "side": side, "symbol": symbol.name, "calls": calls, "resolved": False}
                    )
                    if side == "head":
                        navigation.append((symbol.name, "caller"))
                        navigation.extend((name, "callee") for name in calls)
                windows = set()
                for first, last in compact_ranges(positions - covered):
                    windows.update(range(max(1, first - 8), min(len(raw.splitlines()), last + 8) + 1))
                for start, end in compact_ranges(windows):
                    include(actual_path, side, raw, start, end)
                    bundle.gaps.append(
                        f"{side}:{actual_path}:{start}-{end}: no complete enclosing declaration resolved"
                    )

        # A small, deterministic first hop. Unresolved names remain visible so
        # the agent can choose additional investigations instead of trusting a graph.
        # Changed API consumers come before alphabetical helper names. Names
        # remain approximate navigation, never a resolved dependency graph.
        names = list(dict.fromkeys(sorted(navigation, key=lambda row: row[1] != "caller")))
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
            matches = re.findall(r"^- (.+?):(\d+)(?::.*)?$", hits or "", re.MULTILINE)
            # The declaration itself commonly occupies the first hit. Prefer
            # other files when choosing caller/consumer originals.
            matches.sort(key=lambda row: row[0] in task.files)
            for path, line in matches[:2]:
                raw = await read(path, "head")
                if raw is None:
                    continue
                enclosing = [
                    s
                    for s in await asyncio.to_thread(_definitions, raw, path)
                    if s.end_line and (s.start_line or s.line) <= int(line) <= s.end_line
                ]
                if enclosing:
                    symbol = min(enclosing, key=lambda s: s.end_line - (s.start_line or s.line))
                    include(path, "head", raw, symbol.start_line or symbol.line, symbol.end_line)
                else:
                    bundle.gaps.append(f"{direction}:{name}:{path}:{line}: no complete declaration; read on demand")
        # Round-robin changed paths and pair their sides before adding first-hop
        # dependencies. A large first file must not silently starve the tail.
        queues: dict[str, list[tuple[str, dict[str, Any]]]] = {path: [] for path in task.files or state.files_changed}
        dependencies = []
        for identity, record in pending_sources.items():
            anchor = next(
                (p for p, sides in bundle.scope["source_paths"].items() if record["path"] in sides.values()), None
            )
            (queues[anchor] if anchor is not None else dependencies).append((identity, record))
        for queue in queues.values():
            queue.sort(key=lambda row: (row[1]["start"], row[1]["side"] != "base"))
        ordered = []
        while any(queues.values()):
            for queue in queues.values():
                if queue:
                    ordered.append(queue.pop(0))
        ordered.extend(dependencies)
        fair_limit = self.max_chars // max(1, len(queues))
        used_by_path: dict[str, int] = {}
        deferred = []

        def admit(identity: str, record: dict[str, Any]) -> bool:
            bundle.sources[identity] = record
            if len(bundle.render()) > self.max_chars:
                bundle.sources.pop(identity)
                return False
            return True

        for identity, record in ordered:
            anchor = next(
                (p for p, sides in bundle.scope["source_paths"].items() if record["path"] in sides.values()), None
            )
            cost = len(json.dumps(record, ensure_ascii=False))
            if anchor is None or used_by_path.get(anchor, 0) + cost > fair_limit:
                deferred.append((identity, record))
            elif admit(identity, record):
                used_by_path[anchor] = used_by_path.get(anchor, 0) + cost
            else:
                deferred.append((identity, record))
        # Reuse unspent space after every changed path had a fair opportunity.
        for identity, record in deferred:
            if not admit(identity, record):
                bundle.gaps.append(
                    f"{record['side']}:{record['path']}:{record['start']}-{record['end']}: "
                    "original deferred; read as needed"
                )
        bundle.fit(self.max_chars)
        return bundle
