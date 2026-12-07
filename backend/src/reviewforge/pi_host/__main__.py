"""Private JSON-lines service launched by the Node/Pi process. No model loop."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from reviewforge.pi_host.snapshot import GitSnapshot
from reviewforge.pi_host.store import PiStore


class RunLock:
    def __init__(self, directory: str):
        path = Path(directory).resolve()
        path.mkdir(parents=True, exist_ok=True)
        self.file = (path / "host.lock").open("a+b")
        if not self.file.tell():
            self.file.write(b"0")
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            self.file.close()
            raise ValueError("another Pi host owns this run directory") from error

    def close(self):
        self.file.close()


def main() -> None:
    host = None
    lock = None
    for line in sys.stdin:
        request = {}
        try:
            request = json.loads(line)
            method, args = request["method"], request.get("params", {})
            if method == "initialize":
                if host is not None:
                    raise ValueError("host is already initialized")
                policy = args["policy"]
                if (
                    policy["model"] != "deepseek-v4.1-flash"
                    or policy["endpoint"] != "https://opencode.ai/inference/go/openai/v1"
                ):
                    raise ValueError("Pi development freezes the existing Go DeepSeek endpoint and model")
                for field in ("max_requests", "max_tokens", "max_output_tokens"):
                    if type(policy[field]) is not int or policy[field] < 1:
                        raise ValueError("budget limits must be positive integers")
                lock = RunLock(args["state_dir"])
                host = PiStore(
                    args["state_dir"],
                    GitSnapshot(
                        args["repo"], args["base"], args["head"], args.get("repo_name", ""), args.get("change_manifest")
                    ),
                    policy,
                )
                result = host.result()
            elif host is None:
                raise ValueError("initialize the run before using it")
            elif method == "open_session":
                result = host.open_session(**args)
            elif method == "set_session_file":
                host.set_session_file(**args)
                result = {"saved": True}
            elif method == "reserve":
                result = host.reserve(**args)
            elif method == "abandon_request":
                host.abandon_request(**args)
                result = {"saved": True}
            elif method == "receipt":
                host.receipt(**args)
                result = {"saved": True}
            elif method == "tool":
                result = host.tool(**args)
            elif method == "end_session":
                host.end_session(**args)
                result = {"saved": True}
            elif method == "session_status":
                row = host.session(**args)
                result = {"terminal": row["terminal"], **host.session_phase(row["id"], row["role"])}
            elif method == "after_turn" and host.investigation:
                result = host.after_turn(**args)
            elif method == "begin_closure" and host.investigation:
                host.investigation.begin_closure()
                result = {"saved": True}
            elif method == "verification_queue":
                result = host.verification_queue()
            elif method == "result":
                result = host.result()
            elif method == "feedback":
                result = host.feedback()
            elif method == "finish":
                result = host.result()
                if not result["terminal"]:
                    result["terminal"] = True
                    temporary = host.directory / "result.json.tmp"
                    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    temporary.replace(host.directory / "result.json")
                    host.db.execute("UPDATE run SET terminal=1 WHERE id=1")
                else:
                    result = json.loads((host.directory / "result.json").read_bytes())
            else:
                raise ValueError("unknown host method")
            reply = {"id": request["id"], "result": result}
        except Exception as error:
            # Do not leak provider credentials or arbitrary process output into the protocol.
            reason = str(error) if isinstance(error, (ValueError, KeyError)) else type(error).__name__
            reply = {"id": request.get("id"), "error": {"type": type(error).__name__, "message": reason[:1000]}}
        sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    if host is not None:
        host.close()
    if lock is not None:
        lock.close()


if __name__ == "__main__":
    main()
