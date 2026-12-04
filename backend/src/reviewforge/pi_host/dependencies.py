"""Exact-version dependency originals from typed public registries, never URLs supplied by a model."""

import base64
import hashlib
import io
import json
import re
import tarfile
import tomllib
import urllib.parse
import urllib.request
import zipfile
from pathlib import PurePosixPath
from types import SimpleNamespace

from reviewforge.core.candidate_evidence import digest, snapshot
from reviewforge.engine.discovery_context import source_record

MAX_ARCHIVE = 32_000_000
ALLOWED_HOSTS = {
    "pypi.org",
    "files.pythonhosted.org",
    "registry.npmjs.org",
    "rubygems.org",
    "index.rubygems.org",
    "proxy.golang.org",
    "storage.googleapis.com",
}


def download(url):
    def check(value):
        parsed = urllib.parse.urlsplit(value)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS or parsed.username or parsed.password:
            raise ValueError("dependency URL is outside the typed registry allowlist")

    class Redirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            check(newurl)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    check(url)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), Redirect())
    with opener.open(
        urllib.request.Request(url, headers={"User-Agent": "ReviewForge-Pi/0.2"}),
        timeout=30,
    ) as response:
        check(response.geturl())
        raw = response.read(MAX_ARCHIVE + 1)
    if len(raw) > MAX_ARCHIVE:
        raise ValueError("dependency response exceeds the explicit 32 MB limit")
    return raw


def _regular(path):
    parts = PurePosixPath(path).parts
    return (
        bool(parts) and not path.startswith(("/", "\\")) and ".." not in parts and "\\" not in path and ":" not in path
    )


def unpack(raw, kind, strip_root=True):
    files, total = {}, 0

    def add(name, size, read):
        nonlocal total
        if not _regular(name):
            raise ValueError("dependency archive has an unsafe path")
        total += size
        if size > 2_000_000 or total > 64_000_000 or len(files) >= 30000:
            raise ValueError("dependency archive exceeds source limits")
        data = read()
        if len(data) != size:
            raise ValueError("dependency archive member is incomplete")
        files[name] = data

    if kind == "gem":
        with tarfile.open(fileobj=io.BytesIO(raw)) as gem:
            data = gem.getmember("data.tar.gz")
            if data.size > MAX_ARCHIVE or not data.isfile():
                raise ValueError("invalid gem source archive")
            return unpack(gem.extractfile(data).read(), "tar", strip_root=False)
    if kind == "zip":
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for item in archive.infolist():
                if not item.is_dir():
                    if (item.external_attr >> 16) & 0o170000 == 0o120000:
                        raise ValueError("dependency archive symlinks are not source files")
                    add(
                        item.filename,
                        item.file_size,
                        lambda item=item: archive.read(item),
                    )
    else:
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            for item in archive:
                if item.isdir():
                    continue
                if not item.isfile():
                    raise ValueError("dependency archive links/devices are not source files")
                add(
                    item.name,
                    item.size,
                    lambda item=item: archive.extractfile(item).read(),
                )
    if not files:
        raise ValueError("dependency archive contains no source files")
    if strip_root:
        roots = {name.split("/", 1)[0] for name in files}
        if len(roots) == 1 and all("/" in name for name in files):
            files = {name.split("/", 1)[1]: data for name, data in files.items()}
    return files


class DependencySources:
    def __init__(self, directory, snap):
        self.directory, self.snap = directory / "dependency-artifacts", snap

    def locked(self, ecosystem, package, version, side, lock_path=""):
        if not re.fullmatch(r"[A-Za-z0-9@][A-Za-z0-9@/_.!+-]{0,150}", package) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.+!-]{0,90}", version
        ):
            raise ValueError("dependency needs a registry package and an exact version")
        if any(part in {"", ".", ".."} for part in package.split("/")) or (
            ecosystem in {"pypi", "rubygems"} and "/" in package
        ):
            raise ValueError("dependency package has an invalid registry path")
        candidates = {
            "rubygems": ["Gemfile.lock"],
            "npm": ["package-lock.json", "yarn.lock"],
            "pypi": ["uv.lock", "poetry.lock", "requirements.txt"],
            "go": ["go.mod"],
        }
        if ecosystem not in candidates:
            raise ValueError("supported dependency ecosystems: rubygems, npm, pypi, go")
        if lock_path:
            parts = PurePosixPath(lock_path).parts
            pip_file = (
                ecosystem == "pypi"
                and lock_path.endswith(".txt")
                and (parts[-1].startswith("requirements") or "requirements" in parts[:-1])
            )
            if not _regular(lock_path) or (PurePosixPath(lock_path).name not in candidates[ecosystem] and not pip_file):
                raise ValueError("lock_path must name a supported fixed lock file")
            candidates[ecosystem] = [lock_path]
        elif ecosystem == "pypi":
            commit = self.snap.base if side == "base" else self.snap.head
            names = self.snap.git("ls-tree", "-r", "--name-only", commit).decode().splitlines()
            pins = [
                name
                for name in names
                if name.endswith(".txt")
                and (
                    PurePosixPath(name).name.startswith("requirements")
                    or "requirements" in PurePosixPath(name).parts[:-1]
                )
            ]
            candidates[ecosystem] = list(dict.fromkeys([*candidates[ecosystem], *pins[:100]]))
        for path in candidates[ecosystem]:
            try:
                raw = self.snap.text(path, side)
            except (ValueError, UnicodeError):
                continue
            matched, position = False, 0
            filename = PurePosixPath(path).name
            if filename == "Gemfile.lock":
                match = re.search(
                    r"^    " + re.escape(package) + r" \(" + re.escape(version) + r"\)\s*$",
                    raw,
                    re.M,
                )
                matched, position = bool(match), match.start() if match else 0
            elif filename == "package-lock.json":
                lock = json.loads(raw)
                matched = any(
                    (key == "node_modules/" + package or key.endswith("/node_modules/" + package))
                    and value.get("version") == version
                    for key, value in lock.get("packages", {}).items()
                )
                if not matched:

                    def visit(deps):
                        return any(
                            (name == package and data.get("version") == version) or visit(data.get("dependencies", {}))
                            for name, data in deps.items()
                        )

                    matched = visit(lock.get("dependencies", {}))
                if matched:
                    for match in re.finditer(r'"([^"\n]+)"\s*:\s*\{', raw):
                        name = match[1]
                        if (
                            name != package
                            and name != "node_modules/" + package
                            and not name.endswith("/node_modules/" + package)
                        ):
                            continue
                        value, _ = json.JSONDecoder().raw_decode(raw[match.end() - 1 :])
                        if value.get("version") == version:
                            position = match.start()
                            break
            elif filename == "yarn.lock":
                for match in re.finditer(r"(?m)^\S[^\n]*\n(?:[ \t]+[^\n]*\n|\n)*", raw):
                    block = match[0]
                    if re.search(r"(?:^|[\s\",])" + re.escape(package) + r"@", block) and re.search(
                        r"^\s+version\s+[\"\']" + re.escape(version) + r"[\"\']\s*$",
                        block,
                        re.M,
                    ):
                        matched, position = True, match.start()
                        break
            elif path.endswith(".lock"):
                for match in re.finditer(r"(?ms)^\[\[package\]\].*?(?=^\[\[package\]\]|\Z)", raw):
                    row = tomllib.loads(match[0])["package"][0]
                    if (
                        re.sub(r"[-_.]+", "-", row.get("name", "")).lower() == re.sub(r"[-_.]+", "-", package).lower()
                        and row.get("version") == version
                    ):
                        matched, position = True, match.start()
                        break
            elif ecosystem == "pypi" and filename.endswith(".txt"):
                for match in re.finditer(
                    r"(?m)^[ \t]*([A-Za-z0-9][A-Za-z0-9_.-]*)(?:\[[^\]\r\n]+\])?"
                    r"[ \t]*={2,3}[ \t]*([A-Za-z0-9_.+!-]+)(?=[ \t]*(?:[;\\#]|$))",
                    raw,
                ):
                    if (
                        re.sub(r"[-_.]+", "-", match[1]).lower() == re.sub(r"[-_.]+", "-", package).lower()
                        and match[2] == version
                    ):
                        matched, position = True, match.start()
                        break
            elif filename == "go.mod":
                match = re.search(
                    r"^\s*(?:require\s+)?" + re.escape(package) + r"\s+" + re.escape(version) + r"(?:\s|$)",
                    raw,
                    re.M,
                )
                matched, position = bool(match), match.start() if match else 0
            if matched:
                # Return the exact matching neighborhood; the full lock is still in Git.
                rows = raw.splitlines()
                line = raw.count("\n", 0, position) + 1
                return self.snap.read(path, side, max(1, line - 2), min(len(rows), line + 15))
        raise ValueError("exact dependency version is not established by the fixed snapshot lock files")

    def fetch(self, ecosystem, package, version):
        quoted, quoted_version = (
            urllib.parse.quote(package, safe=""),
            urllib.parse.quote(version, safe=""),
        )
        if ecosystem == "rubygems":
            meta_url = f"https://rubygems.org/api/v2/rubygems/{quoted}/versions/{quoted_version}.json"
            meta = json.loads(download(meta_url))
            url = f"https://rubygems.org/downloads/{quoted}-{quoted_version}.gem"
            raw, checksum, kind = download(url), meta["sha"], "gem"
            if hashlib.sha256(raw).hexdigest() != checksum:
                raise ValueError("gem checksum mismatch")
            published_checksum = "sha256:" + checksum
        elif ecosystem == "pypi":
            meta_url = f"https://pypi.org/pypi/{quoted}/{quoted_version}/json"
            meta = json.loads(download(meta_url))
            sdist = next((row for row in meta["urls"] if row["packagetype"] == "sdist"), None)
            if not sdist:
                raise ValueError("exact PyPI release has no source distribution")
            url = sdist["url"]
            raw, checksum = download(url), sdist["digests"]["sha256"]
            kind = "zip" if url.endswith(".zip") else "tar"
            if hashlib.sha256(raw).hexdigest() != checksum:
                raise ValueError("PyPI source checksum mismatch")
            published_checksum = "sha256:" + checksum
        elif ecosystem == "npm":
            meta_url = f"https://registry.npmjs.org/{quoted}/{quoted_version}"
            meta = json.loads(download(meta_url))
            if meta.get("version") != version or meta.get("name") != package:
                raise ValueError("registry returned a different package/version")
            url = meta["dist"]["tarball"]
            raw, kind = download(url), "tar"
            integrity = meta["dist"].get("integrity", "")
            if integrity.startswith("sha512-"):
                if base64.b64encode(hashlib.sha512(raw).digest()).decode() != integrity[7:]:
                    raise ValueError("npm integrity mismatch")
                published_checksum = integrity
            elif hashlib.sha1(raw).hexdigest() != meta["dist"].get("shasum"):
                raise ValueError("npm checksum mismatch")
            else:
                published_checksum = "sha1:" + meta["dist"]["shasum"]
        elif ecosystem == "go":
            escaped = "".join("!" + char.lower() if char.isupper() else char for char in package)
            escaped_version = "".join("!" + char.lower() if char.isupper() else char for char in version)
            meta_url = f"https://proxy.golang.org/{escaped}/@v/{escaped_version}.info"
            meta = json.loads(download(meta_url))
            if meta.get("Version") != version:
                raise ValueError("Go proxy returned a different module version")
            url = f"https://proxy.golang.org/{escaped}/@v/{escaped_version}.zip"
            raw, kind = download(url), "zip"
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                lines, total = [], 0
                for item in sorted(archive.infolist(), key=lambda item: item.filename):
                    if item.is_dir():
                        continue
                    total += item.file_size
                    if (
                        item.file_size > 2_000_000
                        or total > 64_000_000
                        or not item.filename.startswith(package + "@" + version + "/")
                    ):
                        raise ValueError("Go module archive has an invalid root or oversized file")
                    lines.append(hashlib.sha256(archive.read(item)).hexdigest() + "  " + item.filename + "\n")
                checksum = "h1:" + base64.b64encode(hashlib.sha256("".join(lines).encode()).digest()).decode()
            return (
                raw,
                kind,
                {
                    "url": url,
                    "metadata_url": meta_url,
                    "archive_sha256": hashlib.sha256(raw).hexdigest(),
                    "go_h1": checksum,
                    "published_checksum_verified": False,
                },
            )
        else:
            raise ValueError("unsupported dependency ecosystem")
        return (
            raw,
            kind,
            {
                "url": url,
                "metadata_url": meta_url,
                "archive_sha256": hashlib.sha256(raw).hexdigest(),
                "published_checksum_verified": True,
                "published_checksum": published_checksum,
            },
        )

    def read(
        self,
        ecosystem,
        package,
        version,
        path="",
        side="head",
        start=1,
        end=None,
        offset=0,
        lock_path="",
    ):
        lock = self.locked(ecosystem, package, version, side, lock_path)
        identity = digest({"ecosystem": ecosystem, "package": package, "version": version})
        folder = self.directory / identity
        folder.mkdir(parents=True, exist_ok=True)
        metadata = folder / "metadata.json"
        if metadata.exists():
            meta = json.loads(metadata.read_text(encoding="utf-8"))
            raw = (folder / "archive").read_bytes()
            if hashlib.sha256(raw).hexdigest() != meta["archive_sha256"]:
                raise ValueError("saved dependency artifact changed")
            kind = meta["archive_kind"]
        else:
            raw, kind, meta = self.fetch(ecosystem, package, version)
            meta.update(ecosystem=ecosystem, package=package, version=version, archive_kind=kind)
            (folder / "archive").write_bytes(raw)
            metadata.write_text(json.dumps(meta, sort_keys=True), encoding="utf-8")
        files = unpack(raw, kind)
        if ecosystem == "go":
            sum_path = str(PurePosixPath(lock_path).parent / "go.sum") if lock_path else "go.sum"
            sums = self.snap.text(sum_path, side)
            expected = package + " " + version + " " + meta["go_h1"]
            if expected not in sums.splitlines():
                raise ValueError("Go module content does not match the fixed go.sum")
            meta = {
                **meta,
                "published_checksum_verified": True,
                "checksum_origin": "fixed-go.sum",
            }
            number = sums.splitlines().index(expected) + 1
            lock["sources"].update(self.snap.read(sum_path, side, number, number)["sources"])
        if not path:
            names = sorted(files)
            return {
                "navigation_only": True,
                "dependency_id": identity,
                "dependency": meta,
                "sources": lock["sources"],
                "files": names[offset : offset + 60],
                "next_offset": offset + 60 if len(names) > offset + 60 else None,
                "total_files": len(names),
            }
        if not _regular(path) or path not in files:
            raise ValueError("choose an exact path from this dependency's file navigation")
        text = files[path].decode("utf-8")
        if "\0" in text:
            raise ValueError("dependency source is binary")
        rows = text.splitlines(keepends=True)
        wanted = end if end is not None else len(rows)
        if type(start) is not int or start < 1 or type(wanted) is not int or wanted < start:
            raise ValueError("dependency source ranges are inclusive one-based lines")
        chosen, size = [], 0
        for row in rows[start - 1 : min(wanted, start + 299)]:
            if size + len(row) > 12000:
                break
            chosen.append(row)
            size += len(row)
        if not chosen or not "".join(chosen).strip():
            raise ValueError("no intact dependency source at the requested range")
        repo, sha = (
            f"artifact:dependency:{ecosystem}:{package}@{version}",
            meta["archive_sha256"],
        )
        state = SimpleNamespace(repo=repo, head_repo=repo, base_sha=sha, head_sha=sha)
        source_id, source = source_record(state, path, side, start, start + len(chosen) - 1, "".join(chosen))
        provenance = {
            "kind": "dependency",
            "repo": repo,
            "sha256": sha,
            "path": path,
            "snapshot": snapshot(self.snap.state),
            "dependency": meta,
            "lock_source_ids": list(lock["sources"]),
            "file_sha256": hashlib.sha256(files[path]).hexdigest(),
        }
        return {
            "dependency_id": identity,
            "sources": {**lock["sources"], source_id: source},
            "artifacts": {source_id: provenance},
            "read_scope": {
                "requested_end": wanted,
                "delivered_end": source["end"],
                "file_end": len(rows),
                "complete": source["end"] >= min(wanted, len(rows)),
            },
        }
