"""Read Git objects, never the review target's mutable working tree."""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

from reviewforge.core.candidate_evidence import digest
from reviewforge.core.change_manifest import valid_path
from reviewforge.engine.discovery_context import source_record


class GitSnapshot:
    def __init__(self, repo: str, base: str, head: str, name: str = "", change_manifest: dict | None = None) -> None:
        self.root = Path(repo).resolve(strict=True)
        self.base = self._commit(base)
        self.head = self._commit(head)
        self.name = name or self.root.name
        self.state = SimpleNamespace(repo=self.name, head_repo=self.name, base_sha=self.base, head_sha=self.head)
        self._declared = None
        self._scope = {"kind": "tree-comparison"}
        if change_manifest is not None:
            self._set_declared_scope(change_manifest)
            self._cache: dict[tuple[str, str], str] = {}
            return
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

    def _set_declared_scope(self, manifest: dict) -> None:
        # A PR file list is separate from its two source trees: base branches
        # can advance after divergence. Never infer PR scope from that tree delta.
        keys = {"version", "repo", "base_sha", "head_sha", "file_list_complete", "files"}
        if (
            not isinstance(manifest, dict)
            or set(manifest) != keys
            or type(manifest["version"]) is not int
            or manifest["version"] != 1
            or manifest["repo"] != self.name
            or manifest["base_sha"] != self.base
            or manifest["head_sha"] != self.head
            or manifest["file_list_complete"] is not True
            or not isinstance(manifest["files"], list)
        ):
            raise ValueError("PR scope needs a complete file list bound to the exact repository/base/head")
        statuses = {"added": "A", "removed": "D", "modified": "M", "changed": "M", "renamed": "R", "copied": "C"}
        self.changes = {}
        for file in manifest["files"]:
            if not isinstance(file, dict) or set(file) - {"filename", "status", "previous_filename", "patch"}:
                raise ValueError("invalid declared PR file record")
            path, status = file.get("filename"), file.get("status")
            old = file.get("previous_filename") or path
            if (
                not isinstance(path, str)
                or not valid_path(path)
                or not isinstance(old, str)
                or not valid_path(old)
                or status not in statuses
                or path in self.changes
                or (status in {"renamed", "copied"} and not file.get("previous_filename"))
                or (file.get("patch") is not None and not isinstance(file["patch"], str))
            ):
                raise ValueError("declared PR files need unique valid paths, status and optional patch navigation")
            self.changes[path] = {"status": statuses[status], "base_path": old, "head_path": path}
        self._declared = json.loads(json.dumps(manifest))
        self._scope = {"kind": "declared-pr", "sha256": digest(manifest), "file_list_complete": True}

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

    def is_empty_blob(self, path: str, side: str) -> bool:
        # Only a successful fixed-source read establishes that a side has no lines.
        # Missing, binary, nonregular and inaccessible objects still need a disposition.
        try:
            return self.text(path, side) == ""
        except (ValueError, subprocess.SubprocessError):
            return False

    def read(
        self, path: str, side: str = "head", start: int = 1, end: int | None = None, *, allow_empty: bool = False
    ) -> dict:
        if type(start) is not int or start < 1 or (end is not None and (type(end) is not int or end < start)):
            raise ValueError("source ranges are inclusive one-based lines")
        text = self.text(path, side)
        if allow_empty and not text:
            return {"empty_blob": {"path": path, "side": side}, "navigation_only": True}
        rows = text.splitlines(keepends=True)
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
        extra = {}
        if self._declared is not None:
            chunks, unavailable = [], []
            for file in self._declared["files"]:
                name = file["filename"]
                if path is not None and name != path:
                    continue
                old = self.changes[name]["base_path"]
                chunks.append(f"diff --git a/{old} b/{name}\n")
                if file.get("patch"):
                    chunks.append(file["patch"] + "\n")
                else:
                    unavailable.append(name)
                    chunks.append("[Upstream patch unavailable; inspect fixed source originals.]\n")
            rows = "".join(chunks).splitlines(keepends=True)
            extra = {
                "origin": "frozen-pr-file-list",
                "upstream_patch_completeness": "not-guaranteed",
                "unavailable_patches": unavailable,
            }
        else:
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
        return {"navigation_only": True, "diff": "".join(selected), "omitted_lines": len(rows) - len(selected), **extra}

    def search(
        self, pattern: str, file_glob: str = "*", side: str = "head", mode: str = "literal", offset: int = 0
    ) -> dict:
        if (
            not pattern
            or len(pattern) > 160
            or side not in {"base", "head"}
            or mode not in {"literal", "regex"}
            or type(offset) is not int
            or not 0 <= offset <= 10000
        ):
            raise ValueError("search needs a nonempty bounded literal pattern and fixed side")
        commit = self.base if side == "base" else self.head
        # Git scans immutable objects once. Do not spawn git-show for every
        # repository path or cache entire repositories merely to locate a name.
        try:
            raw = self.git(
                "grep",
                "--no-textconv",
                "-I",
                "-n",
                "-z",
                "-F" if mode == "literal" else "-E",
                "-m",
                "40",
                "-e",
                pattern,
                commit,
                "--",
            )
        except subprocess.CalledProcessError as error:
            if error.returncode != 1:
                raise ValueError("search failed; regex mode uses Git extended regular expressions") from error
            raw = b""
        matches, omitted, skipped = [], 0, 0
        for hit in re.finditer(rb"([^\x00]+)\x00(\d+)\x00([^\n]*)\n?", raw):
            path = hit[1].decode("utf-8").removeprefix(commit + ":")
            if not fnmatch.fnmatchcase(path, file_glob):
                continue
            if skipped < offset:
                skipped += 1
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
            "mode": mode,
            "offset": offset,
            "next_offset": offset + len(matches) if omitted else None,
            "glob": file_glob,
            "matches": matches,
            "omitted_returned_matches": omitted,
            "per_file_match_limit": 40,
            "search_complete": False,
            "note": "Text navigation only; binary blobs skipped, at most 40 hits per file. "
            "Narrow the glob when ambiguous.",
        }

    def related(
        self,
        symbol: str,
        question: str,
        file_glob: str = "*",
        side: str = "head",
        relation: str = "references",
        anchor_path: str = "",
        offset: int = 0,
    ) -> dict:
        from reviewforge.pi_host.relationships import related

        return related(self, symbol, question, file_glob, side, relation, anchor_path, offset)

    def planning_patches(self) -> dict[str, str]:
        # Bounded lexical navigation for grouping. Missing upstream patches stay unknown.
        return {row["filename"]: (row.get("patch") or "")[:4000] for row in (self._declared or {}).get("files", [])}

    def manifest(self) -> dict:
        return {
            "snapshot": {"repo": self.name, "head_repo": self.name, "base_sha": self.base, "head_sha": self.head},
            "changes": self.changes,
            "change_scope": self._scope,
            "initial_change_navigation": self.diff(limit=12000),
        }

    def binding(self) -> str:
        return json.dumps(self.manifest(), sort_keys=True, ensure_ascii=False)
