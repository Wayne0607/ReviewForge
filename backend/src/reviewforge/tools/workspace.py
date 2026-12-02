"""Pinned, read-only repository workspace for hypothesis-pipeline runs.

The review pipeline must inspect the same repository state that triggered a
run.  ``PRHeadWorkspace`` reads a GitHub tarball at the PR head SHA and offers
deterministic, local read/search operations. Windows keeps a lazy archive view
without writing source files; other hosts materialise a temporary snapshot.
When a tarball cannot be
downloaded, the workspace keeps the identity and uses the GitHub contents API
for file reads; repository-wide searches deliberately return no results in
that degraded mode because the API search endpoint is not SHA-scoped.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import io
import logging
import os
import re
import shutil
import tarfile
import tempfile
import threading
from collections.abc import Iterable
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import Any

import httpx

from reviewforge.core.state import StateStore
from reviewforge.engine import symbol_extractor
from reviewforge.engine.declarations_v4 import extract_code_definitions
from reviewforge.engine.java_navigation import JavaSource, matches_qualified
from reviewforge.engine.reference_navigation import (
    MAX_REFERENCE_FILE_BYTES,
    ReferenceSearchResult,
    is_reference_text_path,
    reference_hit_limit,
    reference_pattern,
    select_reference_hits,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_BYTES = 200_000_000
COMMON_SOURCE_DIRS = frozenset({"src", "lib", "app", "pkg", "internal", "packages"})
_MAX_DEFINITION_EXCERPT_LINES = 20


class WorkspaceUnavailable(RuntimeError):  # noqa: N818 - public contract name is used by pipeline callers
    """Raised when a pinned workspace cannot provide a requested file."""

    reason = "workspace-unavailable"

    def __init__(self, message: str = "workspace-unavailable", *, reason: str = "workspace-unavailable") -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class WorkspaceInfo:
    """Identity and manifest for one immutable repository snapshot."""

    repo: str
    head_repo: str
    head_sha: str
    root: Path
    file_count: int
    byte_size: int
    digest: str
    truncated: bool
    source: str
    storage: str = "filesystem"
    archive_sha256: str = ""


@dataclass(frozen=True, slots=True)
class GrepHit:
    """One deterministic line match returned by :meth:`PRHeadWorkspace.grep`."""

    path: str
    line: int
    text: str
    context: str = ""
    start_line: int = 0
    end_line: int = 0

    @property
    def excerpt(self) -> str:
        """Return the bounded context, or the matching line if no context exists."""

        return self.context or self.text

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "line": self.line,
            "text": self.text,
            "context": self.context,
            "start_line": self.start_line,
            "end_line": self.end_line,
        }


def _select_search_hits(hits: Iterable[GrepHit], limit: int, *, diverse: bool) -> list[GrepHit]:
    """Keep the same limit while giving distinct files their first turn.

    Input is ordered by path/line. In diverse mode, select by the match's
    ordinal within its file, then path/line. Retain at most ``limit`` source
    rows and stop once that many distinct files provide a first match. This
    is a bounded sample, not an exhaustive list or a production/test ranking.
    """
    if not diverse:
        return list(islice(hits, limit))
    counts: dict[str, int] = {}
    selected: list[tuple[int, str, int, GrepHit]] = []
    for hit in hits:
        ordinal = counts.get(hit.path, 0)
        counts[hit.path] = ordinal + 1
        if ordinal < limit:
            selected.append((ordinal, hit.path, hit.line, hit))
            selected.sort(key=lambda row: row[:3])
            del selected[limit:]
        if len(counts) >= limit:
            break
    return [row[3] for row in selected]


@dataclass(frozen=True, slots=True)
class SymbolHit:
    """A definition found in the pinned workspace.

    ``name`` and ``file_path`` aliases mirror the existing
    ``symbol_extractor.SymbolInfo`` shape, while ``symbol`` and ``path`` are
    the names used by the hypothesis-pipeline tool contract.
    """

    path: str
    symbol: str
    symbol_type: str
    line: int
    start_line: int
    end_line: int
    excerpt: str

    @property
    def name(self) -> str:
        return self.symbol

    @property
    def file_path(self) -> str:
        return self.path

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "file_path": self.path,
            "symbol": self.symbol,
            "name": self.symbol,
            "symbol_type": self.symbol_type,
            "line": self.line,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "excerpt": self.excerpt,
        }


@dataclass(frozen=True, slots=True)
class _ArchiveFile:
    """A safe archive member with its path relative to the repository root."""

    path: str
    member: tarfile.TarInfo


def _use_archive_view() -> bool:
    # A Windows filesystem is not an immutable source store: quarantine can
    # remove members after preflight, and case-insensitive names can collide.
    # Inspect untrusted source as data; do not materialize executable files.
    return os.name == "nt"


class _ArchiveView:
    """Lazy, read-only source from the original pinned tarball, not host files."""

    def __init__(self, archive: bytes, *, changed_paths: list[str], max_bytes: int) -> None:
        self._buffer = io.BytesIO(archive)
        self._lock = threading.Lock()
        self._tar = None
        try:
            self._tar = tarfile.open(fileobj=self._buffer, mode="r:*")
            selected, self.truncated = _select_archive_files(self._tar, changed_paths, max_bytes)
            self.files = {item.path: item.member for item in selected}
            # Check selected bodies before declaring a usable source. Stream
            # by archive offset, retaining only a small block, not all text.
            for member in sorted(self.files.values(), key=lambda item: item.offset_data):
                extracted = self._tar.extractfile(member)
                if extracted is None:
                    raise WorkspaceUnavailable("missing archive member body")
                consumed = 0
                with extracted:
                    while block := extracted.read(1024 * 1024):
                        consumed += len(block)
                if consumed != member.size:
                    raise WorkspaceUnavailable("incomplete archive member body")
        except BaseException:
            self.close()
            raise

    def manifest(self) -> tuple[int, int, str]:
        payload = "".join(f"{path}:{member.size}:{int(member.mtime)}\n" for path, member in sorted(self.files.items()))
        return (
            len(self.files),
            sum(member.size for member in self.files.values()),
            hashlib.sha256(payload.encode()).hexdigest(),
        )

    def read(self, path: str) -> str:
        # TarFile's compressed stream has one seek position. Serialize reads
        # including close, so concurrent tool users cannot cross file bodies.
        with self._lock:
            if self._tar is None:
                raise WorkspaceUnavailable("archive view is closed")
            extracted = self._tar.extractfile(self.files[path])
            if extracted is None:
                raise WorkspaceUnavailable("missing archive member body")
            # Match Path.read_text's decoding and universal newline handling.
            with io.TextIOWrapper(extracted, encoding="utf-8", errors="replace") as source:
                return source.read()

    def read_bytes(self, path: str) -> bytes:
        with self._lock:
            if self._tar is None:
                raise WorkspaceUnavailable("archive view is closed")
            source = self._tar.extractfile(self.files[path])
            if source is None:
                raise WorkspaceUnavailable("missing archive member body")
            with source:
                return source.read()

    def close(self) -> None:
        with self._lock:
            if self._tar is not None:
                self._tar.close()
                self._tar = None
            self._buffer.close()


def _normalise_repo_path(path: str) -> str | None:
    """Return a safe POSIX repository path, or ``None`` for an unsafe path."""

    if not isinstance(path, str):
        return None
    value = path.replace("\\", "/")
    if not value or value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        return None
    parts = [part for part in PurePosixPath(value).parts if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def _physical_workspace_path(path: Path) -> Path:
    """Use Windows extended paths for all I/O, retaining logical repo paths.

    GitHub archives can contain paths beyond MAX_PATH even when their individual
    components are valid. Prefix the absolute snapshot root once so extraction,
    local tools, manifest traversal and cleanup share the same filesystem view.
    """
    if os.name != "nt":
        return path
    absolute = str(path.resolve())
    if absolute.startswith("\\\\?\\"):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def _language_name(language: str) -> str:
    """Normalise the small set of language aliases accepted by the tools."""

    value = str(language or "").strip().lower().lstrip(".")
    return {
        "js": "javascript",
        "jsx": "javascript",
        "ts": "typescript",
        "tsx": "typescript",
        "py": "python",
        "golang": "go",
    }.get(value, value)


def _manifest(root: Path) -> tuple[int, int, str]:
    """Compute ``(file_count, byte_size, digest)`` for *root*.

    The digest input is deliberately simple and inspectable: sorted
    ``path:size:mtime`` records, one per line.  Archive mtimes are stored at
    second precision by GitHub, so the manifest uses integer seconds as well.
    """

    entries: list[tuple[str, int, int]] = []
    if root.exists():
        for candidate in root.rglob("*"):
            if not candidate.is_file() or candidate.is_symlink():
                continue
            relative = candidate.relative_to(root).as_posix()
            stat = candidate.stat()
            entries.append((relative, stat.st_size, int(stat.st_mtime)))
    entries.sort(key=lambda item: item[0])
    payload = "".join(f"{path}:{size}:{mtime}\n" for path, size, mtime in entries).encode("utf-8")
    return len(entries), sum(item[1] for item in entries), hashlib.sha256(payload).hexdigest()


def _format_lines(lines: list[str], start: int, end: int) -> str:
    """Render an inclusive, one-based range in the format used by old tools."""

    return "\n".join(f"{number}: {lines[number - 1]}" for number in range(start, end + 1))


def _bounded_range(lines: list[str], start: int, end: int) -> tuple[int, int]:
    first = max(1, int(start))
    last = min(len(lines), int(end))
    if last < first:
        raise ValueError("read_file end_line must be >= start_line")
    return first, last


def _archive_prefix(members: list[tarfile.TarInfo], names: list[str]) -> str:
    """Find the GitHub archive wrapper directory, if present."""

    if not names:
        return ""
    top_levels = {name.split("/", 1)[0] for name in names}
    if len(top_levels) != 1:
        return ""
    candidate = next(iter(top_levels))
    # Do not mistake a one-file archive (``README.md``) for a wrapper.  GitHub
    # archives carry an explicit directory member; accepting a common prefix
    # without one also supports small hand-built test archives.
    has_wrapper = any(member.isdir() and _normalise_repo_path(member.name) == candidate for member in members)
    if not has_wrapper and all("/" in name for name in names):
        has_wrapper = candidate not in {"src", "lib", "app", "pkg", "internal", "packages", "test", "tests"}
    return candidate if has_wrapper else ""


def _relative_member_name(member_name: str, prefix: str) -> str | None:
    normalised = _normalise_repo_path(member_name)
    if normalised is None:
        return None
    if prefix:
        if normalised == prefix:
            return None
        marker = f"{prefix}/"
        if not normalised.startswith(marker):
            return None
        normalised = normalised[len(marker) :]
    return _normalise_repo_path(normalised)


async def _download_tarball(github: Any, repo: str, sha: str) -> bytes:
    """Retry only bounded, transient transport failures at the identical head."""
    for attempt in range(2):
        try:
            async with asyncio.timeout(180):
                return await _download_tarball_once(github, repo, sha)
        except (httpx.NetworkError, httpx.RemoteProtocolError, httpx.TimeoutException, TimeoutError) as exc:
            logger.warning("PR head transport attempt %s/2 for %s@%s: %s", attempt + 1, repo, sha, type(exc).__name__)
            if attempt == 1:
                raise
            await asyncio.sleep(1)
    raise AssertionError("unreachable")


async def _download_tarball_once(github: Any, repo: str, sha: str) -> bytes:
    """Download a tarball through a public fake hook or GitHubClient transport.

    ``GitHubClient`` predates the workspace contract and intentionally keeps
    its transport private.  Supporting a public ``get_repo_tarball`` hook
    makes the workspace easy to test; the private transport fallback keeps the
    production client compatible without expanding T2's file scope.
    """

    for method_name in ("get_repo_tarball", "download_tarball", "get_tarball"):
        method = getattr(github, method_name, None)
        if callable(method):
            result = method(repo, sha)
            if hasattr(result, "__await__"):
                result = await result
            return _tarball_bytes(result)

    client = getattr(github, "_client", None)
    if client is None or not callable(getattr(client, "get", None)):
        raise WorkspaceUnavailable("GitHub client does not provide a tarball transport")
    response = await client.get(f"/repos/{repo}/tarball/{sha}")
    if callable(getattr(response, "raise_for_status", None)):
        response.raise_for_status()
    return _tarball_bytes(response)


def _tarball_bytes(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, memoryview):
        return value.tobytes()
    content = getattr(value, "content", None)
    if isinstance(content, bytes):
        return content
    if isinstance(content, bytearray):
        return bytes(content)
    raise WorkspaceUnavailable("GitHub tarball response did not contain bytes")


async def _probe_head_files(github: Any, repo: str, sha: str, paths: list[str]) -> dict[str, str]:
    """Read the changed head files to validate that API fallback is usable.

    A missing/removed path is represented by an exception or ``None`` and does
    not count as a usable fallback.  Successful empty files do count: the API
    response, rather than truthiness of its body, is the evidence that the
    head exists and is readable.
    """

    method = getattr(github, "get_file_content", None)
    if not callable(method):
        return {}
    # The changed-file list is not an API-cost contract.  Normalize and sort
    # it before probing so fallback behavior is deterministic, then stop as
    # soon as one authoritative head file is available.  One successful file
    # is enough to establish that the head API works; probing the rest would
    # multiply requests for large PRs without making the fallback safer.
    candidates = sorted({_normalise_repo_path(raw_path) for raw_path in paths} - {None})
    for relative in candidates:
        try:
            result = method(repo, sha, relative)
            if hasattr(result, "__await__"):
                result = await result
            if result is None:
                continue
            if isinstance(result, bytes):
                content = result.decode("utf-8", errors="replace")
            else:
                content = str(result)
        except Exception as exc:
            # 404 for a deleted path is expected for a deletion-only PR.  It
            # remains a failed probe, just like any other unavailable path.
            logger.debug("Head fallback probe failed for %s@%s:%s: %s", repo, sha, relative, exc)
            continue
        return {relative: content}
    return {}


class PRHeadWorkspace:
    """Read-only snapshot bound to one PR head repository and SHA."""

    def __init__(
        self,
        info: WorkspaceInfo,
        github: Any,
        *,
        fallback_repo: str,
        temp_dir: Path,
        fallback_error: Exception | None = None,
        archive_view: _ArchiveView | None = None,
    ) -> None:
        self.info = info
        self._github = github
        self._fallback_repo = fallback_repo
        self._temp_dir = temp_dir
        self._java_navigation_cache: dict[str, JavaSource] = {}
        self._fallback_error = fallback_error
        self._archive_view = archive_view
        self._content_cache: dict[str, str] = {}
        self._definition_cache: dict[tuple[str, str], tuple[symbol_extractor.SymbolInfo, ...]] = {}
        self._file_entries: tuple[tuple[str, Path], ...] | None = None
        self._glob_cache: dict[tuple[str, ...], tuple[tuple[str, Path], ...]] = {}
        self._grep_cache: dict[tuple[str, tuple[str, ...], int, int, bool], tuple[GrepHit, ...]] = {}
        # A compressed archive has one seek cursor. Serialize complete scans,
        # not just each member read, so thread offloading cannot interleave
        # traversals and repeatedly decompress the same archive prefixes.
        self._grep_lock = threading.Lock()
        self._closed = False

    @classmethod
    async def build(
        cls,
        state: StateStore,
        github: Any,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> PRHeadWorkspace:
        """Build a workspace pinned to ``state.head_repo@state.head_sha``.

        If the tarball request or archive is unusable, changed head files are
        probed immediately through the contents API.  A degraded workspace is
        returned only when at least one probe succeeds; otherwise the build
        fails closed with ``reason=workspace-unavailable``.
        """

        if max_bytes < 0:
            raise ValueError("workspace max_bytes must be non-negative")

        temp_dir = _physical_workspace_path(Path(tempfile.mkdtemp(prefix="reviewforge-workspace-")))
        root = temp_dir / "repo"
        root.mkdir(parents=True, exist_ok=True)
        repo = str(state.repo or "")
        head_repo = str(state.head_repo or state.repo or "")
        head_sha = str(state.head_sha or "")

        archive_view = None
        try:
            archive = await _download_tarball(github, head_repo, head_sha)
            changed_paths = [str(path) for path in (state.files_changed or [])]
            if _use_archive_view():
                archive_view = _ArchiveView(archive, changed_paths=changed_paths, max_bytes=max_bytes)
                truncated = archive_view.truncated
            else:
                truncated = _extract_archive(archive, root, changed_paths=changed_paths, max_bytes=max_bytes)
        except Exception as exc:
            logger.warning(
                "Unable to build PR head tarball for %s@%s: %s: %s", head_repo, head_sha, type(exc).__name__, exc
            )
            # A malformed archive can fail after writing a few members.  Do
            # not expose that partial world under the degraded identity.
            shutil.rmtree(root, ignore_errors=True)
            root.mkdir(parents=True, exist_ok=True)
            fallback_contents = await _probe_head_files(
                github,
                head_repo,
                head_sha,
                [str(path) for path in (state.files_changed or [])],
            )
            if not fallback_contents:
                shutil.rmtree(temp_dir, ignore_errors=True)
                raise WorkspaceUnavailable("workspace-unavailable") from exc
            file_count, byte_size, digest = _manifest(root)
            info = WorkspaceInfo(
                repo=repo,
                head_repo=head_repo,
                head_sha=head_sha,
                root=root,
                file_count=file_count,
                byte_size=byte_size,
                digest=digest,
                truncated=False,
                source="api-fallback",
            )
            workspace = cls(
                info,
                github,
                fallback_repo=head_repo,
                temp_dir=temp_dir,
                fallback_error=exc,
            )
            workspace._content_cache.update(fallback_contents)
            return workspace

        file_count, byte_size, digest = archive_view.manifest() if archive_view else _manifest(root)
        info = WorkspaceInfo(
            repo=repo,
            head_repo=head_repo,
            head_sha=head_sha,
            root=root,
            file_count=file_count,
            byte_size=byte_size,
            digest=digest,
            truncated=truncated,
            source="tarball",
            storage="archive-memory" if archive_view else "filesystem",
            archive_sha256=hashlib.sha256(archive).hexdigest(),
        )
        return cls(info, github, fallback_repo=head_repo, temp_dir=temp_dir, archive_view=archive_view)

    @property
    def root(self) -> Path:
        return self.info.root

    @property
    def source(self) -> str:
        return self.info.source

    @property
    def digest(self) -> str:
        return self.info.digest

    @property
    def head_sha(self) -> str:
        return self.info.head_sha

    @property
    def truncated(self) -> bool:
        return self.info.truncated

    def read(self, path: str, start: int | None = None, end: int | None = None) -> str | None:
        """Read a file or an inclusive one-based line range from the snapshot."""

        relative = _normalise_repo_path(path)
        if relative is None or self._closed:
            return None

        if self.info.source == "api-fallback":
            content = self._read_from_api_sync(relative)
        else:
            candidate = self._local_path(relative)
            exists = relative in self._archive_view.files if self._archive_view else candidate and candidate.is_file()
            if candidate is None or not exists:
                return None
            content = self._read_local(relative, candidate)

        if start is None and end is None:
            return content
        lines = content.splitlines()
        first, last = _bounded_range(lines, start or 1, end or len(lines))
        return _format_lines(lines, first, last)

    async def read_async(self, path: str, start: int | None = None, end: int | None = None) -> str | None:
        """Async counterpart of :meth:`read` for the GitHub API fallback.

        Local snapshot reads remain synchronous and deterministic.  The public
        ``read`` method follows the SPEC signature; callers that may encounter
        ``source=api-fallback`` (notably ``ToolGateway``) use this adapter so
        the existing async ``GitHubClient`` is never driven from a running
        event loop synchronously.
        """

        relative = _normalise_repo_path(path)
        if relative is None or self._closed:
            return None
        if self.info.source == "api-fallback":
            content = await self._read_from_api_async(relative)
        else:
            result = self.read(relative, start=None, end=None)
            if result is None:
                return None
            content = result
        if start is None and end is None:
            return content
        lines = content.splitlines()
        first, last = _bounded_range(lines, start or 1, end or len(lines))
        return _format_lines(lines, first, last)

    def exists(self, path: str) -> bool:
        """Return whether *path* exists in the local snapshot."""

        relative = _normalise_repo_path(path)
        if self._archive_view and not self._closed:
            return relative in self._archive_view.files
        candidate = self._local_path(relative) if relative else None
        return bool(candidate and candidate.is_file())

    def list_paths(self) -> list[str]:
        """List fixed source paths, without materializing Windows archive files."""
        if self._closed or self.source == "api-fallback":
            return []
        return [path for path, _ in self._iter_files()]

    def export_source_tar(self) -> bytes:
        """Export regular source bytes for a container, never execute/extract on host.

        A partial checkout is not a reproducible execution input. The tar is
        deterministic and uses plain files only; links, devices and host paths
        are never forwarded into the execution environment.
        """
        if self._closed or self.source != "tarball" or self.truncated:
            raise WorkspaceUnavailable("execution requires a complete fixed source archive")
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w") as target:
            directory = tarfile.TarInfo("workspace")
            directory.type, directory.mode = tarfile.DIRTYPE, 0o755
            target.addfile(directory)
            for path, candidate in self._iter_files():
                if _normalise_repo_path(path) != path:
                    raise WorkspaceUnavailable("unsafe execution source path")
                if self._archive_view:
                    data = self._archive_view.read_bytes(path)
                else:
                    if candidate.is_symlink() or not candidate.resolve().is_relative_to(self.root.resolve()):
                        raise WorkspaceUnavailable("execution source escaped workspace")
                    data = candidate.read_bytes()
                member = tarfile.TarInfo("workspace/" + path)
                member.mode, member.size = 0o644, len(data)
                target.addfile(member, io.BytesIO(data))
        return output.getvalue()

    def grep(
        self,
        pattern: str,
        *,
        globs: list[str] | None,
        max_hits: int,
        context: int = 0,
        diverse: bool = False,
    ) -> list[GrepHit]:
        with self._grep_lock:
            return self._grep(pattern, globs=globs, max_hits=max_hits, context=context, diverse=diverse)

    def _grep(
        self,
        pattern: str,
        *,
        globs: list[str] | None,
        max_hits: int,
        context: int = 0,
        diverse: bool = False,
    ) -> list[GrepHit]:
        """Search in stable order; optionally round-robin matching files."""

        if self._closed or self.info.source == "api-fallback" or max_hits <= 0:
            return []
        try:
            matcher = re.compile(str(pattern))
        except re.error:
            return []

        patterns = tuple(str(item).replace("\\", "/") for item in (globs or []) if str(item))
        margin = max(0, int(context))
        key = (str(pattern), patterns, max_hits, margin, diverse)
        if key in self._grep_cache:
            return list(self._grep_cache[key])
        candidates = self._glob_cache.get(patterns)
        if candidates is None:
            candidates = tuple(
                (relative, candidate)
                for relative, candidate in self._iter_files()
                if not patterns or any(_glob_matches(relative, item) for item in patterns)
            )
            self._glob_cache[patterns] = candidates

        def scan() -> Iterable[GrepHit]:
            for relative, candidate in candidates:
                lines = self._read_local(relative, candidate).splitlines()
                if any("\x00" in line for line in lines):
                    continue
                for index, line in enumerate(lines):
                    if not matcher.search(line):
                        continue
                    first = max(0, index - margin)
                    last = min(len(lines), index + margin + 1)
                    yield GrepHit(
                        path=relative,
                        line=index + 1,
                        text=line,
                        context=_format_lines(lines, first + 1, last),
                        start_line=first + 1,
                        end_line=last,
                    )

        hits = _select_search_hits(scan(), max_hits, diverse=diverse)
        self._grep_cache[key] = tuple(hits)
        return hits

    def find_symbol_definitions(self, symbol: str, *, language: str) -> list[SymbolHit]:
        """Find declarations; qualified Java queries retain package/class scope."""

        if self._closed or self.info.source == "api-fallback":
            return []
        target = str(symbol)
        simple_target = target.rsplit(".", 1)[-1]
        wanted_language = _language_name(language)
        hits: list[SymbolHit] = []
        for relative, candidate in self._iter_files():
            detected = _language_name(symbol_extractor.detect_language(relative))
            if wanted_language and detected != wanted_language:
                continue
            # No parser can declare a symbol in these files. Keep assets in
            # the complete workspace, but do not decode/cache them for lookup.
            if not symbol_extractor.DEFINITION_PATTERNS.get(detected):
                continue
            key = (relative, detected)
            definitions = self._definition_cache.get(key)
            if definitions is None:
                content = self._read_local(relative, candidate)
                # A Java declaration and its literal qualifiers must occur in
                # this source. Presence is only a cheap exclusion gate; all
                # hits still require parsing and owner checks. A query miss
                # must not cache the entire file as having no declarations.
                if detected == "java" and any(part not in content for part in target.split(".")):
                    continue
                definitions = tuple(extract_code_definitions(content, relative))
                self._definition_cache[key] = definitions
            for definition in definitions:
                qualified_java = detected == "java" and "." in target
                if definition.name != (simple_target if qualified_java else target):
                    continue
                if qualified_java:
                    navigation = self._java_source(relative, candidate)
                    if not matches_qualified(
                        navigation.qualified_definition(definition), target, package=navigation.package
                    ):
                        continue
                start_line = definition.start_line or definition.line
                end_line = definition.end_line or definition.line
                lines = self._read_local(relative, candidate).splitlines()
                excerpt_end = min(len(lines), max(end_line, start_line) + _MAX_DEFINITION_EXCERPT_LINES - 1)
                excerpt = _format_lines(lines, start_line, excerpt_end) if lines and start_line <= excerpt_end else ""
                hits.append(
                    SymbolHit(
                        path=relative,
                        symbol=definition.name,
                        symbol_type=definition.symbol_type,
                        line=definition.line,
                        start_line=start_line,
                        end_line=end_line,
                        excerpt=excerpt,
                    )
                )
        return hits

    def find_references(
        self, symbol: str, *, path: str = "", globs: list[str] | None = None, max_hits: int = 10, cap_hits: bool = True
    ) -> ReferenceSearchResult:
        """Navigate literal identifiers across this head; not resolved callers.

        ``path`` de-prioritizes the current file, never filters other files.
        Only explicit globs filter paths. Text/size coverage and hit sampling
        remain separate metadata, so no match cannot prove no consumer exists.
        """
        matcher = reference_pattern(symbol)
        limit = reference_hit_limit(max_hits, cap_hits=cap_hits)
        origin = _normalise_repo_path(path) if path else ""
        if path and origin is None:
            raise ValueError("find_references path must be repository-relative")
        if self._closed or self.info.source == "api-fallback":
            return ReferenceSearchResult(max_hits=limit, source_truncated=self.info.truncated, unavailable=True)
        patterns = tuple(str(item).replace("\\", "/") for item in (globs or []) if str(item))
        scanned = skipped = large = 0

        def scan() -> Iterable[GrepHit]:
            nonlocal scanned, skipped, large
            for relative, candidate in self._iter_files():
                if patterns and not any(_glob_matches(relative, item) for item in patterns):
                    continue
                if not is_reference_text_path(relative):
                    skipped += 1
                    continue
                size = (
                    self._archive_view.files[relative].size
                    if self._archive_view is not None
                    else candidate.stat().st_size
                )
                if size > MAX_REFERENCE_FILE_BYTES:
                    skipped += 1
                    large += 1
                    continue
                content = self._read_local(relative, candidate)
                if "\x00" in content:
                    skipped += 1
                    continue
                scanned += 1
                for line, text in enumerate(content.splitlines(), 1):
                    if matcher.search(text):
                        yield GrepHit(path=relative, line=line, text=text)

        result = select_reference_hits(scan(), path=origin or "", max_hits=limit, cap_hits=cap_hits)
        return replace(
            result,
            scanned_files=scanned,
            skipped_files=skipped,
            skipped_large_files=large,
            source_truncated=self.info.truncated,
        )

    def find_callers(self, symbol: str, *, language: str, max_hits: int, diverse: bool = False) -> list[GrepHit]:
        """Find call expressions; optionally round-robin matching files."""

        if self._closed or self.info.source == "api-fallback" or max_hits <= 0:
            return []
        target = str(symbol)
        if not target:
            return []
        try:
            matcher = re.compile(rf"\b{re.escape(target)}\s*\(")
        except re.error:
            return []
        wanted_language = _language_name(language)
        java_targets: set[str] = set()
        if "." in target and wanted_language in {"", "java"}:
            for definition in self.find_symbol_definitions(target, language="java"):
                navigation = self._java_source(definition.path, self.info.root / definition.path)
                declaration = navigation.definition_at(definition.symbol, definition.line)
                if declaration:
                    java_targets.add(navigation.qualified_definition(declaration))
            if wanted_language == "java" and not java_targets:
                return []

        def scan() -> Iterable[GrepHit]:
            for relative, candidate in self._iter_files():
                detected = _language_name(symbol_extractor.detect_language(relative))
                if wanted_language and detected != wanted_language:
                    continue
                content = self._read_local(relative, candidate)
                lines = content.splitlines()
                if detected == "java" and "." in target:
                    method = target.rsplit(".", 1)[-1]
                    if not re.search(rf"\b{re.escape(method)}\s*\(", content):
                        continue
                    navigation = self._java_source(relative, candidate)
                    seen_lines = set()
                    for call in navigation.calls:
                        actual = navigation.call_target(call)
                        if call.callee == method and actual in java_targets and call.line not in seen_lines:
                            seen_lines.add(call.line)
                            yield GrepHit(path=relative, line=call.line, text=lines[call.line - 1])
                    continue
                definition_lines = {
                    definition.line
                    for definition in self._definitions_for(relative, detected, content)
                    if definition.name == target
                }
                for index, line in enumerate(lines):
                    line_number = index + 1
                    if line_number not in definition_lines and matcher.search(line):
                        yield GrepHit(path=relative, line=line_number, text=line)

        return _select_search_hits(scan(), max_hits, diverse=diverse)

    def cleanup(self) -> None:
        """Remove the temporary snapshot; safe to call more than once."""

        if self._closed:
            return
        self._closed = True
        if self._archive_view is not None:
            self._archive_view.close()
            self._archive_view = None
        shutil.rmtree(self._temp_dir, ignore_errors=True)
        self._content_cache.clear()
        self._definition_cache.clear()
        self._java_navigation_cache.clear()
        self._file_entries = None
        self._glob_cache.clear()
        self._grep_cache.clear()

    def _local_path(self, relative: str | None) -> Path | None:
        if not relative or self._closed:
            return None
        candidate = self.info.root.joinpath(*relative.split("/"))
        try:
            resolved_root = self.info.root.resolve()
            resolved = candidate.resolve(strict=False)
            resolved.relative_to(resolved_root)
        except (OSError, ValueError):
            return None
        return candidate

    def _read_local(self, relative: str, candidate: Path) -> str:
        cached = self._content_cache.get(relative)
        if cached is not None:
            return cached
        content = (
            self._archive_view.read(relative)
            if self._archive_view is not None
            else candidate.read_text(encoding="utf-8", errors="replace")
        )
        self._content_cache[relative] = content
        return content

    def _read_from_api_sync(self, relative: str) -> str:
        cached = self._content_cache.get(relative)
        if cached is not None:
            return cached
        method = getattr(self._github, "get_file_content", None)
        if not callable(method):
            raise WorkspaceUnavailable("GitHub client does not provide contents fallback")
        try:
            result = method(self._fallback_repo, self.info.head_sha, relative)
            if hasattr(result, "__await__"):
                raise WorkspaceUnavailable("contents fallback requires read_async")
        except WorkspaceUnavailable:
            raise
        except Exception as exc:
            raise WorkspaceUnavailable(f"contents fallback failed: {exc}") from exc
        return self._cache_api_content(relative, result)

    async def _read_from_api_async(self, relative: str) -> str:
        cached = self._content_cache.get(relative)
        if cached is not None:
            return cached
        method = getattr(self._github, "get_file_content", None)
        if not callable(method):
            raise WorkspaceUnavailable("GitHub client does not provide contents fallback")
        try:
            result = method(self._fallback_repo, self.info.head_sha, relative)
            if hasattr(result, "__await__"):
                result = await result
        except Exception as exc:
            raise WorkspaceUnavailable(f"contents fallback failed: {exc}") from exc
        return self._cache_api_content(relative, result)

    def _cache_api_content(self, relative: str, result: Any) -> str:
        if result is None:
            raise WorkspaceUnavailable("contents fallback returned no content")
        if isinstance(result, bytes):
            content = result.decode("utf-8", errors="replace")
        else:
            content = str(result)
        self._content_cache[relative] = content
        return content

    def _iter_files(self) -> list[tuple[str, Path]]:
        if self._closed or not self.info.root.exists():
            return []
        if self._file_entries is not None:
            return list(self._file_entries)
        if self._archive_view is not None:
            self._file_entries = tuple((path, self.info.root / path) for path in sorted(self._archive_view.files))
            return list(self._file_entries)
        files: list[tuple[str, Path]] = []
        for candidate in self.info.root.rglob("*"):
            if not candidate.is_file() or candidate.is_symlink():
                continue
            relative = candidate.relative_to(self.info.root).as_posix()
            files.append((relative, candidate))
        files.sort(key=lambda item: item[0])
        self._file_entries = tuple(files)
        return files

    def _definitions_for(
        self,
        relative: str,
        language: str,
        content: str,
    ) -> tuple[symbol_extractor.SymbolInfo, ...]:
        key = (relative, language)
        definitions = self._definition_cache.get(key)
        if definitions is None:
            definitions = tuple(extract_code_definitions(content, relative))
            self._definition_cache[key] = definitions
        return definitions

    def _java_source(self, relative: str, candidate: Path) -> JavaSource:
        if relative not in self._java_navigation_cache:
            content = self._read_local(relative, candidate)
            self._java_navigation_cache[relative] = JavaSource(
                content, relative, self._definitions_for(relative, "java", content)
            )
        return self._java_navigation_cache[relative]


def _glob_matches(path: str, pattern: str) -> bool:
    """Match both basename globs and repository-relative ``**`` globs."""

    candidate = PurePosixPath(path)
    if candidate.match(pattern):
        return True
    if fnmatch.fnmatchcase(path, pattern):
        return True
    if pattern.startswith("**/") and fnmatch.fnmatchcase(path, pattern[3:]):
        return True
    if "/**/" in pattern and fnmatch.fnmatchcase(path, pattern.replace("/**/", "/")):
        return True
    return False


def _select_archive_files(
    tar: tarfile.TarFile, changed_paths: list[str], max_bytes: int
) -> tuple[list[_ArchiveFile], bool]:
    """Share the exact safe-member and capacity policy across source stores."""
    members = tar.getmembers()
    names = [name for member in members if (name := _normalise_repo_path(member.name)) is not None]
    prefix = _archive_prefix(members, names)
    files: dict[str, _ArchiveFile] = {}
    for member in members:
        relative = _relative_member_name(member.name, prefix)
        if relative is None or not member.isfile() or member.size < 0:
            continue
        files.setdefault(relative, _ArchiveFile(relative, member))

    total_size = sum(item.member.size for item in files.values())
    truncated = total_size > max_bytes
    selected = list(files.values())
    if truncated:
        changed = [_normalise_repo_path(path) for path in changed_paths]
        changed = [path for path in changed if path]
        changed_exact = set(changed)
        changed_roots = {path.split("/", 1)[0] for path in changed}

        def priority(item: _ArchiveFile) -> tuple[int, str]:
            first = item.path.split("/", 1)[0]
            if item.path in changed_exact:
                rank = 0
            elif first in changed_roots:
                rank = 1
            elif first in COMMON_SOURCE_DIRS:
                rank = 2
            else:
                rank = 3
            return rank, item.path

        selected = sorted(selected, key=priority)
        selected = [item for item in selected if priority(item)[0] <= 2]
        bounded: list[_ArchiveFile] = []
        consumed = 0
        for item in selected:
            size = int(item.member.size)
            if consumed + size > max_bytes:
                continue
            bounded.append(item)
            consumed += size
        selected = bounded
    else:
        selected.sort(key=lambda item: item.path)
    return selected, truncated


def _extract_archive(archive: bytes, root: Path, *, changed_paths: list[str], max_bytes: int) -> bool:
    """Safely extract a bounded archive and return whether content was omitted."""
    try:
        tar = tarfile.open(fileobj=io.BytesIO(archive), mode="r:*")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise WorkspaceUnavailable(f"invalid repository tarball: {exc}") from exc

    with tar:
        selected, truncated = _select_archive_files(tar, changed_paths, max_bytes)
        for item in selected:
            target = root.joinpath(*item.path.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            extracted = tar.extractfile(item.member)
            if extracted is None:
                continue
            with extracted, target.open("wb") as output:
                shutil.copyfileobj(extracted, output)
            try:
                os.utime(target, (item.member.mtime, item.member.mtime))
                target.chmod(item.member.mode & 0o777)
            except (OSError, ValueError):
                # File metadata is not needed for reading, and some tarballs
                # contain modes/mtimes unsupported by the host filesystem.
                pass
    return truncated
