"""Read Git objects, never the review target's mutable working tree."""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

from reviewforge.core.change_manifest import valid_path
from reviewforge.engine.discovery_context import _definitions, source_record


class GitSnapshot:
    def __init__(self, repo: str, base: str, head: str, name: str = "") -> None:
        self.root = Path(repo).resolve(strict=True)
        self.base = self._commit(base)
        self.head = self._commit(head)
        self.name = name or self.root.name
        self.state = SimpleNamespace(repo=self.name, head_repo=self.name, base_sha=self.base, head_sha=self.head)
        changes = self.git("diff", "--name-status", "--no-ext-diff", "--find-renames", "-z", self.base, self.head)
        fields = iter(changes.decode("utf-8").split("\0"))
        self.changes = {}
        for status in fields:
            if not status:
                break
            first = next(fields)
            old, new = (first, next(fields)) if status.startswith(("R", "C")) else (first, first)
            self.changes[new] = {"status": status, "base_path": old, "head_path": new}
        self._cache: dict[tuple[str, str], str] = {}

    def git(self, *args: str) -> bytes:
        return subprocess.check_output(
            ["git", "-c", "core.quotePath=false", "-c", "diff.external=", *args],
            cwd=self.root,
            stderr=subprocess.PIPE,
            timeout=60,
        )

    def _commit(self, ref: str) -> str:
        if not re.fullmatch(r"[a-fA-F0-9]{40}", ref):
            raise ValueError("base/head must be full immutable 40-character commit IDs")
        return self.git("rev-parse", "--verify", ref + "^{commit}").decode().strip()

    def text(self, path: str, side: str = "head") -> str:
        if side not in {"base", "head"} or not valid_path(path):
            raise ValueError("read needs a repository-relative path and base/head side")
        key = side, path
        if key not in self._cache:
            mode = self.git("ls-tree", "-z", self.base if side == "base" else self.head, "--", path)
            if not mode.startswith((b"100644 ", b"100755 ")):
                raise ValueError("path is not a regular source blob in the fixed snapshot")
            blob = f"{self.base if side == 'base' else self.head}:{path}"
            if int(self.git("cat-file", "-s", blob)) > 2_000_000:
                raise ValueError("source exceeds the explicit 2 MB read limit")
            raw = self.git("show", blob)
            if b"\0" in raw:
                raise ValueError("source is binary or exceeds the explicit 2 MB read limit")
            self._cache[key] = raw.decode("utf-8")
        return self._cache[key]

    def read(self, path: str, side: str = "head", start: int = 1, end: int | None = None) -> dict:
        if type(start) is not int or start < 1 or (end is not None and (type(end) is not int or end < start)):
            raise ValueError("source ranges are inclusive one-based lines")
        rows = self.text(path, side).splitlines(keepends=True)
        wanted_end = end if end is not None else len(rows)
        chosen = []
        size = 0
        for row in rows[start - 1 : min(wanted_end, start + 299)]:
            if size + len(row) > 12000:
                break
            chosen.append(row)
            size += len(row)
        if not chosen or not "".join(chosen).strip():
            raise ValueError("no intact nonempty source window; choose another line range")
        last = start + len(chosen) - 1
        identity, record = source_record(self.state, path, side, start, last, "".join(chosen))
        return {
            "sources": {identity: record},
            "read_scope": {
                "requested_end": wanted_end,
                "file_end": len(rows),
                "delivered_end": last,
                "complete": last >= min(wanted_end, len(rows)),
            },
            "note": "Only these exact originals are evidence. Omitted rows do not establish absence.",
        }

    def diff(self, path: str | None = None, limit: int = 24000) -> dict:
        if path is not None and path not in self.changes:
            raise ValueError("diff path must belong to the fixed change set")
        args = ["diff", "--no-ext-diff", "--no-textconv", "--find-renames", "--unified=3", self.base, self.head]
        if path:
            change = self.changes[path]
            args += ["--", change["base_path"], change["head_path"]]
        rows = self.git(*args).decode("utf-8", errors="replace").splitlines(keepends=True)
        selected, size = [], 0
        for row in rows:
            if size + len(row) > limit:
                break
            selected.append(row)
            size += len(row)
        return {"navigation_only": True, "diff": "".join(selected), "omitted_lines": len(rows) - len(selected)}

    def search(self, pattern: str, file_glob: str = "*", side: str = "head") -> dict:
        if not pattern or len(pattern) > 160 or side not in {"base", "head"}:
            raise ValueError("search needs a nonempty bounded literal pattern and fixed side")
        commit = self.base if side == "base" else self.head
        # Git scans immutable objects once. Do not spawn git-show for every
        # repository path or cache entire repositories merely to locate a name.
        try:
            raw = self.git("grep", "--no-textconv", "-I", "-n", "-z", "-F", "-m", "40", "-e", pattern, commit, "--")
        except subprocess.CalledProcessError as error:
            if error.returncode != 1:
                raise
            raw = b""
        matches, omitted = [], 0
        for hit in re.finditer(rb"([^\x00]+)\x00(\d+)\x00([^\n]*)\n?", raw):
            path = hit[1].decode("utf-8").removeprefix(commit + ":")
            if not fnmatch.fnmatchcase(path, file_glob):
                continue
            if len(matches) >= 40:
                omitted += 1
            else:
                matches.append(
                    {"path": path, "line": int(hit[2]), "text": hit[3].decode("utf-8", errors="replace")[:350]}
                )
        return {
            "navigation_only": True,
            "side": side,
            "sha": commit,
            "pattern": pattern,
            "glob": file_glob,
            "matches": matches,
            "omitted_returned_matches": omitted,
            "per_file_match_limit": 40,
            "search_complete": False,
            "note": "Text navigation only; binary blobs skipped, at most 40 hits per file. "
            "Narrow the glob when ambiguous.",
        }

    def related(self, symbol: str, question: str, file_glob: str = "*") -> dict:
        if not question.strip():
            raise ValueError("related lookup needs the concrete fact to investigate")
        search = self.search(symbol, file_glob)
        sources, omitted, scopes, failures = {}, [], [], []
        for hit in search["matches"]:
            if len(sources) >= 3:
                omitted.append(hit)
                continue
            try:
                raw = self.text(hit["path"])
                owners = [
                    s for s in _definitions(raw, hit["path"]) if s.end_line and s.line <= hit["line"] <= s.end_line
                ]
                owner = min(owners, key=lambda s: s.end_line - (s.start_line or s.line)) if owners else None
                start = (owner.start_line or owner.line) if owner else max(1, hit["line"] - 5)
                end = owner.end_line if owner else hit["line"] + 15
                source = self.read(hit["path"], "head", start, min(end, len(raw.splitlines())))
                sources.update(source["sources"])
                scopes.append({"path": hit["path"], **source["read_scope"]})
            except (ValueError, UnicodeError, subprocess.SubprocessError) as error:
                failures.append({"path": hit["path"], "error": str(error)[:300]})
        return {
            "question": question,
            "navigation": search,
            "sources": sources,
            "read_scopes": scopes,
            "failures": failures,
            "omitted": len(omitted),
        }

    def manifest(self) -> dict:
        return {
            "snapshot": {"repo": self.name, "head_repo": self.name, "base_sha": self.base, "head_sha": self.head},
            "changes": self.changes,
            "initial_change_navigation": self.diff(limit=12000),
        }

    def binding(self) -> str:
        return json.dumps(self.manifest(), sort_keys=True, ensure_ascii=False)
