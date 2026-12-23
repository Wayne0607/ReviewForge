"""Build bounded, repository-aware context for a pull-request review.

The existing cross-PR graph is intentionally conservative and is populated at
the end of a review.  This module complements it by producing an Impact
Manifest *before* planning, so both the Planner and Reviewers can reason about
changed symbols, callers, imports and likely tests while decisions are made.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
from typing import Any

from reviewforge.core.database import Database
from reviewforge.core.state import StateStore
from reviewforge.engine.behavior import questions
from reviewforge.engine.declarations_v4 import extract_code_definitions
from reviewforge.engine.detectors.unified_diff import iter_added_lines
from reviewforge.engine.related_source import (
    IndexedSource,
    collect_links,
    forwarded_definition,
    forwarded_import,
    matches_module,
)
from reviewforge.engine.sibling_invariants import analyze_sibling_invariants
from reviewforge.engine.symbol_extractor import (
    CallInfo,
    ImportInfo,
    SymbolInfo,
    detect_language,
    extract_calls,
    extract_definitions,
    extract_diff_calls,
    extract_diff_symbols,
    extract_imports,
)
from reviewforge.engine.wiki_compiler import compile_symbol_pages, render_wiki_pages
from reviewforge.tools.gateway import ToolGateway

_MAX_FILES = 16
_MAX_SYMBOLS_PER_FILE = 12
_MAX_SEARCH_SYMBOLS = 4
_MAX_REFERENCE_PATHS = 8
_MAX_REFERENCE_READS = 4
_MAX_GRAPH_ROWS = 12
_MAX_FILE_CHARS = 300_000
_MAX_WIKI_PAGES = 8
_MAX_RESOURCE_FILES = 32
_SUPPORTED_LANGUAGES = {"python", "go", "java", "rust", "ruby", "javascript", "typescript"}
_LOW_SIGNAL_NAMES = {
    "append",
    "close",
    "error",
    "get",
    "len",
    "log",
    "main",
    "map",
    "new",
    "open",
    "print",
    "read",
    "run",
    "set",
    "string",
    "write",
}
_SENSITIVE_NAME = re.compile(
    r"(?:auth|admin|permission|token|secret|password|encrypt|decrypt|query|execute|upload|download|redirect|deserialize)",
    re.IGNORECASE,
)


@dataclass
class ImpactFile:
    path: str
    language: str
    added_lines: list[int] = field(default_factory=list)
    changed_symbols: list[dict[str, Any]] = field(default_factory=list)
    imports: list[dict[str, Any]] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    sibling_invariants: list[dict[str, Any]] = field(default_factory=list)
    content_available: bool = False
    wiki_pages: list[dict[str, Any]] = field(default_factory=list, repr=False)


class ContextEngine:
    """Create a small, evidence-oriented Impact Manifest for one PR."""

    def __init__(
        self,
        gateway: ToolGateway,
        db: Database | None = None,
        *,
        v4_declarations: bool = False,
        behavior_review: bool = False,
    ) -> None:
        self._gateway = gateway
        self._db = db
        self._v4_declarations = v4_declarations
        self._behavior_review = behavior_review

    def _definitions(self, content: str, path: str) -> list[SymbolInfo]:
        return extract_code_definitions(content, path) if self._v4_declarations else extract_definitions(content, path)

    async def build(self, state: StateStore) -> dict[str, Any]:
        state.related_source = []
        state.behavior_questions.clear()
        state.behavior_bindings.clear()
        state.behavior_receipts.clear()
        index: dict[str, IndexedSource] = {}
        await self._gateway.ensure_file_diffs(state)
        selected = [path for path in state.files_changed if detect_language(path) in _SUPPORTED_LANGUAGES][:_MAX_FILES]

        semaphore = asyncio.Semaphore(4)

        async def inspect(path: str) -> ImpactFile:
            async with semaphore:
                return await self._inspect_file(path, state, index)

        files = await asyncio.gather(*(inspect(path) for path in selected))
        symbols = self._rank_search_symbols(files, None if self._v4_declarations else index)
        references = await self._find_references(symbols, state)
        known_paths = {
            *state.files_changed,
            *(path for item in references for path in item["paths"]),
        }
        graph_context = await self._load_graph_context(symbols, known_paths)
        direct_reads = self._reference_requests(references, index) if not self._v4_declarations else []
        wiki_context = await self._load_wiki_context(files, references, state, index)
        resource_context = _resource_context(state.files_changed, state.file_diffs or {})

        test_paths = sorted({path for item in references for path in item["paths"] if _is_test_path(path)})[
            :_MAX_REFERENCE_PATHS
        ]
        risk_signals = self._risk_signals(files, references, test_paths)

        file_payloads: list[dict[str, Any]] = []
        for item in files:
            payload = asdict(item)
            payload.pop("wiki_pages", None)
            file_payloads.append(payload)
        sibling_invariants = [invariant for item in file_payloads for invariant in item.pop("sibling_invariants", [])][
            :24
        ]
        manifest: dict[str, Any] = {
            "version": 2,
            "files": file_payloads,
            "references": references,
            "candidate_tests": test_paths,
            "historical_graph": graph_context,
            "wiki_pages": wiki_context,
            "resource_files": resource_context,
            "risk_signals": risk_signals,
            "sibling_invariants": sibling_invariants,
            "coverage": {
                "changed_files": len(state.files_changed),
                "indexed_files": len(files),
                "indexed_resource_files": len(resource_context),
                "truncated": len(selected)
                < len([path for path in state.files_changed if detect_language(path) in _SUPPORTED_LANGUAGES]),
            },
        }
        if not self._v4_declarations:
            state.related_source = collect_links(index, state.head_sha)
            await self._follow_returns(state, index, references, {p for p, _ in direct_reads})
            if self._behavior_review:
                state.behavior_questions = questions(index, state.related_source, state.head_sha, state.files_changed)
        state.impact_manifest = manifest
        return manifest

    async def _inspect_file(
        self, path: str, state: StateStore, index: dict[str, IndexedSource] | None = None
    ) -> ImpactFile:
        diff = (state.file_diffs or {}).get(path, "")
        added_lines = sorted({line for line, _content in iter_added_lines(diff)})
        content = ""
        try:
            content = await self._gateway.invoke("read_file", {"file_path": path}, state)
            if len(content) > _MAX_FILE_CHARS:
                content = ""
        except Exception:
            # Deleted, binary and inaccessible files remain represented by their diff.
            content = ""

        definitions: list[SymbolInfo]
        imports: list[ImportInfo]
        calls: list[CallInfo]
        if content:
            definitions = self._definitions(content, path)
            imports = extract_imports(content, path)
            calls = extract_calls(content, path)
            if index is not None and not self._v4_declarations:
                index[path] = IndexedSource(content, definitions, imports, calls, set(added_lines))
            changed = [symbol for symbol in definitions if _touches_changed_line(symbol, added_lines)]
        else:
            changed, imports = extract_diff_symbols(diff, path)
            calls = extract_diff_calls(diff, path)

        # A hunk may modify module-level code without touching a declaration.
        # Keep diff-level definitions as a fallback for incomplete/truncated file reads.
        if not changed and (not self._v4_declarations or not content):
            changed, _diff_imports = extract_diff_symbols(diff, path)

        changed_names = {item.name for item in changed}
        relevant_calls = [
            call
            for call in calls
            if call.caller in changed_names or call.line in added_lines or call.caller == "<module>"
        ]
        changed_payload = [
            {
                "name": item.name,
                "type": item.symbol_type,
                "line": item.line,
                "start_line": item.start_line or item.line,
                "end_line": item.end_line,
                "added_lines": [
                    line
                    for line in added_lines
                    if (item.start_line or item.line) <= line <= (item.end_line or item.line)
                ][:12],
            }
            for item in changed[:_MAX_SYMBOLS_PER_FILE]
        ]
        wiki_pages = [
            page.to_dict()
            for page in compile_symbol_pages(
                path=path,
                language=detect_language(path),
                content=content,
                changed_symbols=changed_payload,
                source_sha=state.head_sha,
            )
        ]
        sibling_invariants = (
            [
                invariant.to_dict()
                for invariant in analyze_sibling_invariants(
                    content,
                    path,
                    diff,
                )
            ]
            if content
            else []
        )
        return ImpactFile(
            path=path,
            language=detect_language(path),
            added_lines=added_lines[:40],
            changed_symbols=changed_payload,
            imports=[
                {"source": item.source, "name": item.name, "local_name": item.local_name, "line": item.line}
                for item in imports[:_MAX_SYMBOLS_PER_FILE]
            ],
            calls=[
                {
                    "caller": item.caller,
                    "callee": item.callee,
                    "line": item.line,
                    **(
                        {"column": item.column, "receiver": item.receiver, "receiver_type": item.receiver_type}
                        if self._v4_declarations
                        else {}
                    ),
                }
                for item in relevant_calls[:_MAX_SYMBOLS_PER_FILE]
            ],
            sibling_invariants=sibling_invariants,
            content_available=bool(content),
            wiki_pages=wiki_pages,
        )

    @staticmethod
    def _rank_search_symbols(files: list[ImpactFile], index: dict[str, IndexedSource] | None = None) -> list[str]:
        ranked: list[tuple[int, str]] = []
        for item in files:
            if index and item.path in index:
                source = index[item.path]
                # Search the exported name, even if the changed call uses a local alias.
                changed_calls = {c.callee for c in source.calls if c.line in source.added and not c.receiver}
                for imp in source.imports:
                    if imp.import_type in ("named", "destructured") and (imp.local_name or imp.name) in changed_calls:
                        ranked.append((5, imp.name))
            for symbol in item.changed_symbols:
                name = str(symbol["name"])
                score = 4 + int(not name.startswith("_")) + int(bool(_SENSITIVE_NAME.search(name)))
                ranked.append((score, name))
            for call in item.calls:
                name = str(call["callee"])
                ranked.append((2 + int(bool(_SENSITIVE_NAME.search(name))), name))
        result: list[str] = []
        for _score, name in sorted(ranked, key=lambda pair: (-pair[0], pair[1])):
            if len(name) < 3 or name.lower() in _LOW_SIGNAL_NAMES or name in result:
                continue
            result.append(name)
            if len(result) >= _MAX_SEARCH_SYMBOLS:
                break
        return result

    async def _find_references(self, symbols: list[str], state: StateStore) -> list[dict[str, Any]]:
        semaphore = asyncio.Semaphore(3)

        async def search(symbol: str) -> dict[str, Any]:
            async with semaphore:
                try:
                    output = await self._gateway.invoke("search_code", {"pattern": symbol}, state)
                except Exception as exc:
                    return {"symbol": symbol, "paths": [], "status": "unavailable", "error": type(exc).__name__}
                rendered = str(output)
                paths = _parse_search_paths(rendered, state.files_changed)
                scope = rendered.split("\n", 1)[0]
                partial = len(paths) > _MAX_REFERENCE_PATHS or (
                    scope.startswith("[search scope:")
                    and ("snapshot_complete=false" in scope or "matches_limited=true" in scope)
                )
                return {
                    "symbol": symbol,
                    "paths": paths[:_MAX_REFERENCE_PATHS],
                    "status": "partial" if partial else "ok",
                }

        return list(await asyncio.gather(*(search(symbol) for symbol in symbols)))

    async def _load_graph_context(self, symbols: list[str], known_paths: set[str]) -> list[dict[str, Any]]:
        if self._db is None:
            return []
        rows: list[dict[str, Any]] = []
        for symbol in symbols:
            try:
                definitions = await self._db.find_symbols_by_name(symbol)
                relations = await self._db.find_relations_to_symbol(symbol)
            except Exception:
                continue
            applicable_relations = [
                row
                for row in relations
                if str(row.get("source_file", "")) in known_paths or str(row.get("target_file", "")) in known_paths
            ][:3]
            relation_targets = {str(row.get("target_file", "")) for row in applicable_relations}
            for row in [
                row
                for row in definitions
                if str(row.get("file_path", "")) in known_paths or str(row.get("file_path", "")) in relation_targets
            ][:3]:
                rows.append(
                    {
                        "kind": "definition",
                        "symbol": symbol,
                        "file": str(row.get("file_path", "")),
                        "risk": str(row.get("risk_level", "safe")),
                    }
                )
            for row in applicable_relations:
                rows.append(
                    {
                        "kind": str(row.get("relation_type", "relation")),
                        "symbol": symbol,
                        "source_file": str(row.get("source_file", "")),
                        "source_symbol": str(row.get("source_symbol", "")),
                        "target_file": str(row.get("target_file", "")),
                    }
                )
            if len(rows) >= _MAX_GRAPH_ROWS:
                break
        return rows[:_MAX_GRAPH_ROWS]

    async def _load_wiki_context(
        self,
        files: list[ImpactFile],
        references: list[dict[str, Any]],
        state: StateStore,
        index: dict[str, IndexedSource],
    ) -> list[dict[str, Any]]:
        reference_pages = await self._compile_reference_pages(references, state, index)
        current = ([page for item in files for page in item.wiki_pages] + reference_pages)[:_MAX_WIKI_PAGES]
        if not current:
            return []
        terms = list(
            dict.fromkeys(
                [str(symbol.get("name", "")) for item in files for symbol in item.changed_symbols]
                + [str(call.get("callee", "")) for item in files for call in item.calls]
                + [str(imported.get("name", "")) for item in files for imported in item.imports]
            )
        )
        pages = current
        if self._db is not None and state.repo:
            try:
                for page in current:
                    await self._db.upsert_wiki_page(
                        repo=state.repo,
                        page_key=str(page["page_key"]),
                        kind=str(page["kind"]),
                        title=str(page["title"]),
                        content=dict(page["content"]),
                        search_terms=list(page["search_terms"]),
                        source_path=str(page["source_path"]),
                        source_sha=str(page["source_sha"]),
                        source_start=int(page["source_start"]),
                        source_end=int(page["source_end"]),
                        content_hash=str(page["content_hash"]),
                    )
                pages = await self._db.search_wiki_pages(
                    state.repo,
                    terms,
                    limit=_MAX_WIKI_PAGES,
                    source_sha=state.head_sha,
                )
            except Exception:
                # Persistence/retrieval is an optimization. Current revision
                # facts remain usable if the wiki database is unavailable.
                pages = current
        for page in pages:
            page.setdefault("retrieval_score", 4 if page in current else 0)
        return render_wiki_pages(pages, max_chars=2_200)

    async def _follow_returns(
        self, state: StateStore, index: dict[str, IndexedSource], references: list[dict[str, Any]], attempted: set[str]
    ) -> None:
        """Spend leftover context budget on a single extra edge, never displacing direct reads."""
        pending = []
        for link in state.related_source:
            wrapper = link["definition"]["path"]
            imp = forwarded_import(index[wrapper], link)
            if imp:
                pending.append((link, imp))
        if not pending:
            return
        known = {ref["symbol"]: ref for ref in references}
        names = list(dict.fromkeys(imp.name for _, imp in pending if imp.name not in known))
        extra = await self._find_references(names[: max(0, _MAX_SEARCH_SYMBOLS - len(known))], state) if names else []
        known.update((ref["symbol"], ref) for ref in extra)
        cache = {path: source.text for path, source in index.items()}
        for link, imp in pending:
            ref = known.get(imp.name)
            if not ref or ref["status"] != "ok":
                continue
            paths = {p for p in [*index, *ref["paths"]] if matches_module(imp.source, imp.file_path, p)}
            if len(paths) != 1:
                continue
            path = next(iter(paths))
            if path == link["call"]["path"]:
                continue
            if path not in cache:
                if path in attempted or len(attempted) >= _MAX_REFERENCE_READS:
                    continue
                attempted.add(path)
                try:
                    text = await self._gateway.invoke("read_file", {"file_path": path}, state)
                except Exception:
                    continue
                if not text or len(text) > _MAX_FILE_CHARS:
                    continue
                cache[path] = text
            extension = forwarded_definition(cache[path], path, imp)
            if extension:
                link["forwarded"] = extension

    def _reference_requests(
        self, references: list[dict[str, Any]], index: dict[str, IndexedSource]
    ) -> list[tuple[str, list[str]]]:
        # Give every searched symbol a turn before following additional paths.
        # A shared file is read once and can contribute to several symbols.
        paths_by_symbol = {}
        for reference in references:
            symbol = reference["symbol"]
            paths = [p for p in reference["paths"] if detect_language(p) in _SUPPORTED_LANGUAGES]
            bindings = [imp for source in index.values() for imp in source.imports if imp.name == symbol]
            if not self._v4_declarations:
                paths.sort(
                    key=lambda path: not any(matches_module(imp.source, imp.file_path, path) for imp in bindings)
                )
            paths_by_symbol[symbol] = paths
        if self._v4_declarations:
            # Historical runs use a symbol/path budget and the original order.
            requests = [(p, [symbol]) for symbol, paths in paths_by_symbol.items() for p in paths][
                :_MAX_REFERENCE_READS
            ]
        else:
            by_path: dict[str, list[str]] = {}
            for rank in range(_MAX_REFERENCE_PATHS):
                for symbol, paths in paths_by_symbol.items():
                    if rank < len(paths):
                        by_path.setdefault(paths[rank], []).append(symbol)
            requests = list(by_path.items())[:_MAX_REFERENCE_READS]
        return requests

    async def _compile_reference_pages(
        self,
        references: list[dict[str, Any]],
        state: StateStore,
        index: dict[str, IndexedSource],
    ) -> list[dict[str, Any]]:
        requests = self._reference_requests(references, index)
        semaphore = asyncio.Semaphore(2)

        async def compile_one(path: str, symbols: list[str]) -> list[dict[str, Any]]:
            async with semaphore:
                try:
                    content = await self._gateway.invoke("read_file", {"file_path": path}, state)
                except Exception:
                    return []
            if not content or len(content) > _MAX_FILE_CHARS:
                return []
            calls = extract_calls(content, path)
            all_definitions = self._definitions(content, path)
            if not self._v4_declarations:
                index[path] = IndexedSource(content, all_definitions, extract_imports(content, path), calls, set())
            caller_names = {call.caller for call in calls if call.callee in symbols and call.caller != "<module>"}
            definitions = [item for item in all_definitions if item.name in symbols or item.name in caller_names]
            changed_symbols = [
                {
                    "name": item.name,
                    "type": item.symbol_type,
                    "line": item.line,
                    "start_line": item.start_line or item.line,
                    "end_line": item.end_line,
                }
                for item in definitions[:2]
            ]
            return [
                page.to_dict()
                for page in compile_symbol_pages(
                    path=path,
                    language=detect_language(path),
                    content=content,
                    changed_symbols=changed_symbols,
                    source_sha=state.head_sha,
                    focus_terms=symbols,
                )
            ]

        groups = await asyncio.gather(*(compile_one(path, symbols) for path, symbols in requests))
        return [page for group in groups for page in group]

    @staticmethod
    def _risk_signals(
        files: list[ImpactFile], references: list[dict[str, Any]], test_paths: list[str]
    ) -> list[dict[str, Any]]:
        signals: list[dict[str, Any]] = []
        refs_by_symbol = {item["symbol"]: item["paths"] for item in references}
        for item in files:
            for symbol in item.changed_symbols:
                name = str(symbol["name"])
                paths = refs_by_symbol.get(name, [])
                if paths:
                    signals.append(
                        {
                            "type": "blast-radius",
                            "file": item.path,
                            "symbol": name,
                            "reference_count": len(paths),
                        }
                    )
                if _SENSITIVE_NAME.search(name):
                    signals.append({"type": "security-sensitive-symbol", "file": item.path, "symbol": name})
        if signals and not test_paths:
            signals.append(
                {
                    "type": "test-evidence-not-discovered",
                    "note": (
                        "Repository search found no likely test file; this is a retrieval hint, "
                        "not proof of missing tests."
                    ),
                }
            )
        return signals[:16]


def render_impact_manifest(
    manifest: dict[str, Any] | None,
    *,
    files: list[str] | None = None,
    symbol: str = "",
    max_chars: int = 8_000,
    related_source: list[dict[str, Any]] | None = None,
) -> str:
    """Render a filtered, bounded JSON view suitable for prompts and tools."""

    if not manifest:
        return "No impact context is available."
    selected_files = set(files or [])
    needle = symbol.strip().lower()
    # Rendering is called repeatedly by Planner, Reviewers, tools and the
    # Calibrator.  Truncation below is destructive to the working payload, so a
    # shallow copy would silently erase shared StateStore evidence after the
    # first prompt.
    payload = copy.deepcopy(manifest)
    if related_source:
        payload["related_source"] = related_source
    payload["files"] = [
        {
            "path": item.get("path", ""),
            "language": item.get("language", ""),
            "added_lines": item.get("added_lines", [])[:12],
            "changed_symbols": item.get("changed_symbols", [])[:8],
            "imports": item.get("imports", [])[:6],
            "calls": item.get("calls", [])[:8],
        }
        for item in manifest.get("files", [])
        if not selected_files or str(item.get("path", "")) in selected_files
    ]
    payload["resource_files"] = [
        item
        for item in manifest.get("resource_files", [])
        if not selected_files or str(item.get("path", "")) in selected_files
    ]
    payload["sibling_invariants"] = [
        item
        for item in manifest.get("sibling_invariants", [])
        if not selected_files or str(item.get("file", "")) in selected_files
    ][:12]
    coverage_gap = payload.get("coverage_gap")
    if isinstance(coverage_gap, dict):
        coverage_gap["cards"] = [
            item
            for item in coverage_gap.get("cards", [])
            if not selected_files or str(item.get("file", "")) in selected_files
        ]
    if needle:
        payload["files"] = [item for item in payload["files"] if needle in json.dumps(item, ensure_ascii=False).lower()]
        payload["references"] = [
            item for item in manifest.get("references", []) if needle in str(item.get("symbol", "")).lower()
        ]
        payload["historical_graph"] = [
            item
            for item in manifest.get("historical_graph", [])
            if needle in json.dumps(item, ensure_ascii=False).lower()
        ]
        payload["wiki_pages"] = [
            item for item in manifest.get("wiki_pages", []) if needle in json.dumps(item, ensure_ascii=False).lower()
        ]
        payload["resource_files"] = [
            item
            for item in manifest.get("resource_files", [])
            if needle in json.dumps(item, ensure_ascii=False).lower()
        ]
        payload["sibling_invariants"] = [
            item
            for item in manifest.get("sibling_invariants", [])
            if needle in json.dumps(item, ensure_ascii=False).lower()
        ]
        if isinstance(coverage_gap, dict):
            coverage_gap["cards"] = [
                item for item in coverage_gap.get("cards", []) if needle in json.dumps(item, ensure_ascii=False).lower()
            ]
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= max_chars:
        return text

    # Keep tool output valid JSON while progressively dropping lowest-value
    # tail data. A raw string slice can leave the model with malformed evidence.
    payload["truncated"] = True
    # With two-sided excerpts available, trim discovery metadata before verbatim
    # contract facts. The planner, tools and unrelated tasks keep their old order.
    order = ("historical_graph", "wiki_pages", "risk_signals", "references", "files", "sibling_invariants")
    task_units = []
    semantic = {}
    if related_source:
        # V3 attaches a PR-wide ledger. Keep global counts, but let unrelated
        # units yield to in-scope evidence before falling back to an empty view.
        semantic = payload.get("v3", {}).get("semantic", {})
        units = semantic.get("units", [])
        if units and selected_files:
            task_units = [unit for unit in units if unit.get("path") in selected_files][:8]
            semantic["units"] = task_units
            if len(task_units) < len(units):
                semantic["units_truncated"] = True
        order = ("historical_graph", "references", "risk_signals", "files", "wiki_pages", "sibling_invariants")
    for key in order:
        items = payload.get(key)
        while (
            isinstance(items, list)
            and items
            and len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"))) > max_chars
        ):
            items.pop()
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if task_units and len(text) > max_chars:
        # Keep the first link. Additional declaration-only hints can yield to
        # the task's semantic units without modifying the caller's list.
        links = list(related_source or [])
        while len(text) > max_chars and len(links) > 1 and links[-1].get("partial_definition"):
            links.pop()
            payload["related_source"] = links
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        while len(text) > max_chars and task_units:
            semantic["units_truncated"] = True
            task_units.pop()
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= max_chars:
        return text
    fallback = {"version": manifest.get("version", 1), "truncated": True}
    if related_source:
        with_links = json.dumps(
            {**fallback, "related_source": related_source}, ensure_ascii=False, separators=(",", ":")
        )
        if len(with_links) <= max_chars:
            return with_links
    return json.dumps(fallback, separators=(",", ":"))


def _touches_changed_line(symbol: SymbolInfo, added_lines: list[int]) -> bool:
    start = symbol.start_line or symbol.line
    end = symbol.end_line or symbol.line
    return any(start <= line <= end for line in added_lines)


def _resource_context(paths: list[str], diffs: dict[str, str]) -> list[dict[str, Any]]:
    """Represent non-code locale/config resources without pretending they have symbols."""

    resources: list[dict[str, Any]] = []
    locale_name = re.compile(r"(?:messages|strings|locale)[_-]([a-z]{2,3}(?:[_-][A-Z]{2})?)", re.IGNORECASE)
    resource_suffixes = {".properties", ".po", ".pot", ".arb", ".strings", ".resx", ".ftl"}
    for path in paths:
        normalized = str(PurePosixPath(path))
        suffix = PurePosixPath(normalized).suffix.lower()
        if suffix not in resource_suffixes:
            continue
        match = locale_name.search(PurePosixPath(normalized).name)
        added = list(iter_added_lines(diffs.get(path, "")))
        resources.append(
            {
                "path": path,
                "kind": "localization",
                "locale": match.group(1).replace("-", "_") if match else "unknown",
                "added_lines": [line for line, _content in added[:24]],
                "added_entries": len(added),
            }
        )
        if len(resources) >= _MAX_RESOURCE_FILES:
            break
    return resources


def _parse_search_paths(output: str, changed_files: list[str]) -> list[str]:
    changed = set(changed_files)
    paths: list[str] = []
    for raw in output.splitlines():
        # Search scope headers and numbered source context are not paths.
        # Both the repository API and pinned search list hits with a bullet.
        if not raw.startswith("- "):
            continue
        candidate = re.sub(r":\d+(?::.*)?$", "", raw[2:].strip())
        if not candidate or candidate in changed:
            continue
        if candidate not in paths:
            paths.append(candidate)
    return paths


def _is_test_path(path: str) -> bool:
    normalized = str(PurePosixPath(path)).lower()
    name = PurePosixPath(normalized).name
    return (
        "/test/" in f"/{normalized}/"
        or "/tests/" in f"/{normalized}/"
        or name.startswith("test_")
        or ".test." in name
        or ".spec." in name
        or name.endswith("_test.go")
    )
