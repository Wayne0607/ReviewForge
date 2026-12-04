"""Small discriminating programs in immutable, offline, unprivileged containers."""

import hashlib
import json
import re
import subprocess
import threading
import time
from types import SimpleNamespace

from reviewforge.core.candidate_evidence import digest, snapshot
from reviewforge.core.change_manifest import valid_path
from reviewforge.engine.discovery_context import source_record

COMMANDS = {
    "python": ["python", "-B", "/work/probe.py"],
    "javascript": ["node", "/work/probe.mjs"],
    "ruby": ["ruby", "/work/probe.rb"],
    "go": ["go", "run", "/work/probe.go"],
}
EXTENSIONS = {"python": "py", "javascript": "mjs", "ruby": "rb", "go": "go"}


class ProbeRunner:
    def __init__(self, directory, snap, images):
        self.directory, self.snap, self.images = directory / "probe-artifacts", snap, images
        if any(
            lang not in COMMANDS or not re.fullmatch(r"sha256:[a-f0-9]{64}", image) for lang, image in images.items()
        ):
            raise ValueError("probe runtimes must be administrator-bound immutable Docker image IDs")

    def run(self, language, program, paths=None, side="head", timeout_seconds=20):
        if language not in self.images:
            return {
                "available": False,
                "missing_fact": "No immutable image configured for this language",
                "available_languages": list(self.images),
            }
        if (
            side not in {"head", "base"}
            or not 1 <= timeout_seconds <= 60
            or not program.strip()
            or len(program) > 16000
        ):
            raise ValueError("probe needs a bounded program, timeout and fixed side")
        paths = paths or []
        if len(paths) > 60 or any(not valid_path(path) for path in paths):
            raise ValueError("probe inputs must be at most 60 repository-relative source paths")
        inputs = {path: self.snap.text(path, side).encode() for path in sorted(set(paths))}
        if sum(map(len, inputs.values())) > 20_000_000:
            raise ValueError("selected probe inputs exceed 20 MB")
        config = {
            "snapshot": snapshot(self.snap.state),
            "language": language,
            "image": self.images[language],
            "program": program,
            "side": side,
            "timeout_seconds": timeout_seconds,
            "inputs": {path: hashlib.sha256(data).hexdigest() for path, data in inputs.items()},
        }
        identity = digest(config)
        folder = self.directory / identity
        folder.mkdir(parents=True, exist_ok=True)
        outcome = folder / "result.json"
        if outcome.exists():
            record = json.loads(outcome.read_text(encoding="utf-8"))
            if record["config"] != config:
                raise ValueError("saved probe identity changed")
        elif (folder / "intent.json").exists():
            return {
                "available": False,
                "probe_id": identity,
                "missing_fact": "Previous isolated probe outcome is unknown; no automatic reexecution",
            }
        else:
            for path, data in inputs.items():
                target = folder / "repo" / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            (folder / "repo").mkdir(exist_ok=True)
            (folder / ("probe." + EXTENSIONS[language])).write_text(program, encoding="utf-8")
            (folder / "intent.json").write_text(json.dumps(config, sort_keys=True), encoding="utf-8")
            name = "reviewforge-probe-" + digest({"folder": str(folder.resolve()), "probe": identity})[:20]
            command = [
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "--name",
                name,
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--pids-limit=64",
                "--memory=512m",
                "--cpus=1",
                "--user=65534:65534",
                "--tmpfs=/tmp:rw,nosuid,size=64m",
                "--mount",
                f"type=bind,source={folder.resolve()},target=/work,readonly",
                "--workdir=/work/repo",
                "--env=PYTHONPATH=/work/repo",
                "--env=GOCACHE=/tmp/go-cache",
                "--env=GOPATH=/tmp/go",
                self.images[language],
                *COMMANDS[language],
            ]
            started = time.monotonic()
            chunks, total, overflow = [], [0], threading.Event()
            process = None
            status, code = "environment_error", None
            try:
                process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

                def consume():
                    while True:
                        block = process.stdout.read(4096)
                        if not block:
                            return
                        remaining = max(0, 65536 - total[0])
                        chunks.append(block[:remaining])
                        total[0] += len(block)
                        if total[0] > 65536:
                            overflow.set()
                            return

                reader = threading.Thread(target=consume, daemon=True)
                reader.start()
                while process.poll() is None and not overflow.is_set() and time.monotonic() - started < timeout_seconds:
                    time.sleep(0.05)
                if process.poll() is None:
                    status = "output_limit" if overflow.is_set() else "timeout"
                    subprocess.run(["docker", "kill", name], capture_output=True, timeout=10)
                    process.kill()
                else:
                    code = process.returncode
                    status = "exited" if code not in {125, 126, 127} else "environment_error"
                process.wait(timeout=10)
                reader.join(timeout=2)
                if overflow.is_set():
                    status = "output_limit"
            except (OSError, subprocess.SubprocessError):
                status = "environment_error"
            finally:
                if process is not None:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=10)
                    subprocess.run(["docker", "rm", "--force", name], capture_output=True, timeout=10)
            record = {
                "config": config,
                "status": status,
                "exit_code": code,
                "elapsed_seconds": time.monotonic() - started,
                "output": b"".join(chunks).decode("utf-8", errors="replace"),
                "output_truncated": overflow.is_set(),
                "interpretation": "Observation only. Environment errors, timeouts and failures are not automatic "
                "proof or refutation of a defect.",
            }
            temporary = outcome.with_suffix(".tmp")
            temporary.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True), encoding="utf-8")
            temporary.replace(outcome)
        # A complete receipt describes its own output boundaries explicitly.
        # Expose it in bounded pages, just like source; full receipt stays on disk.
        text = json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if len(text) > 18000:
            record_view = {
                **record,
                "output": record["output"][:8000],
                "receipt_output_omitted_chars": max(0, len(record["output"]) - 8000),
            }
            text = json.dumps(record_view, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        sha = digest(record)
        repo, path = "artifact:probe:" + self.snap.name, identity + "/receipt.json"
        state = SimpleNamespace(repo=repo, head_repo=repo, base_sha=sha, head_sha=sha)
        source_id, source = source_record(state, path, side, 1, len(text.splitlines()), text)
        provenance = {
            "kind": "probe",
            "repo": repo,
            "sha256": sha,
            "path": path,
            "snapshot": snapshot(self.snap.state),
            "probe_id": identity,
            "config_sha256": identity,
            "runtime_image": self.images[language],
        }
        return {
            "available": True,
            "probe_id": identity,
            "status": record["status"],
            "sources": {source_id: source},
            "artifacts": {source_id: provenance},
        }
