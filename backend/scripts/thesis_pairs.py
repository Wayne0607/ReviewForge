"""Build reproducible Python PR pairs. Only built-in fixtures may be executed."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Pair:
    group: str
    name: str
    template: str
    defect: str
    repair: str
    probe: str
    observed: object
    expected: object
    helper: str = ""

    def source(self, fixed: bool) -> str:
        if self.template.count("$") != 1:
            raise ValueError(self.name)
        return self.template.replace("$", self.repair if fixed else self.defect) + "\n"

    @property
    def line(self) -> int:
        return self.template.split("$", 1)[0].count("\n") + 1


PAIRS = (
    Pair(
        "boundary",
        "slice",
        '''def tail(items, count):
    """Return the last count entries for a nonnegative count."""
    return $''',
        "items[-count:]",
        "items[-count:] if count else []",
        "tail([7, 8], 0)",
        [7, 8],
        [],
    ),
    Pair(
        "boundary",
        "billing",
        '''def blocks(minutes):
    """Bill one block per started 15 minutes. Zero minutes is free."""
    return $''',
        "minutes // 15 + 1",
        "(minutes + 14) // 15",
        "blocks(30)",
        3,
        2,
    ),
    Pair(
        "boundary",
        "adjacent",
        '''def overlaps(a, b, c, d):
    """Test two non-empty, half-open intervals [a,b) and [c,d)."""
    return $''',
        "max(a, c) <= min(b, d)",
        "max(a, c) < min(b, d)",
        "overlaps(1, 4, 4, 8)",
        True,
        False,
    ),
    Pair(
        "boundary",
        "bucket",
        '''def bucket(index, size):
    """Use zero-based buckets of positive size. Negative indices count down from zero."""
    return $''',
        "int(index / size)",
        "index // size",
        "bucket(-1, 10)",
        0,
        -1,
    ),
    Pair(
        "return",
        "missing",
        '''def limit(settings):
    """Use 25 when absent. Zero is an explicit request to return no rows."""
    return $''',
        'settings.get("limit") or 25',
        'settings.get("limit", 25)',
        'limit({"limit": 0})',
        25,
        0,
    ),
    Pair(
        "return",
        "order",
        '''def ranked(names):
    """Return a sorted list without modifying the input list."""
    return $''',
        "names.sort()",
        "sorted(names)",
        'ranked(["z", "a"])',
        None,
        ["a", "z"],
    ),
    Pair(
        "return",
        "owned",
        '''def labels(key, cache):
    """Return an independent list of string labels for the key."""
    return $

def append_local(key, cache):
    labels(key, cache).append("draft")
    return cache[key]''',
        "cache.get(key, [])",
        "list(cache.get(key, []))",
        'append_local("x", {"x": ["old"]})',
        ["old", "draft"],
        ["old"],
    ),
    Pair(
        "return",
        "first",
        '''def first_match(text, token):
    """Return the first offset or None if token does not occur."""
    pos = text.find(token)
    return $''',
        "pos if pos else None",
        "pos if pos >= 0 else None",
        'first_match("alpha", "al")',
        None,
        0,
    ),
    Pair(
        "exception",
        "lookup",
        '''def display(row):
    """Return the name or the literal 'guest' for a missing key."""
    try:
        return row["name"]
    except $:
        return "guest"''',
        "IndexError",
        "KeyError",
        "display({})",
        {"error": "KeyError"},
        "guest",
    ),
    Pair(
        "exception",
        "decode",
        '''def parse(text):
    """Return an integer or None for invalid text, including a missing value."""
    try:
        return int(text)
    except $:
        return None''',
        "ValueError",
        "(TypeError, ValueError)",
        "parse(None)",
        {"error": "TypeError"},
        None,
    ),
    Pair(
        "exception",
        "cleanup",
        '''def process(callback, log):
    """Always log completion and propagate callback failures."""
    try:
        return callback()
    finally:
        $''',
        'return log.append("done")',
        'log.append("done")',
        "process(lambda: 1 / 0, [])",
        None,
        {"error": "ZeroDivisionError"},
    ),
    Pair(
        "exception",
        "retry",
        '''def load(read):
    """Retry once on timeout. Propagate every other error."""
    try:
        return read()
    except $:
        return read()''',
        "OSError",
        "TimeoutError",
        "load(reader())",
        "ok",
        {"error": "FileNotFoundError"},
    ),
    Pair(
        "cross_file",
        "page",
        '''from rules import fetch

def first_page():
    """Return the first page of records."""
    return fetch($)''',
        "1",
        "0",
        "first_page()",
        ["b"],
        ["a"],
        'def fetch(index):\n    return [["a"], ["b"]][index]\n',
    ),
    Pair(
        "cross_file",
        "elapsed",
        '''from rules import elapsed

def seconds():
    """Report the duration in seconds."""
    return $''',
        "elapsed()",
        "elapsed() / 1000",
        "seconds()",
        2500,
        2.5,
        'def elapsed():\n    """Return elapsed milliseconds."""\n    return 2500\n',
    ),
    Pair(
        "cross_file",
        "unknown",
        '''from rules import eligibility

def needs_follow_up(uid):
    """Queue a follow-up only when eligibility is unknown."""
    return $''',
        "not eligibility(uid)",
        "eligibility(uid) is None",
        "needs_follow_up(0)",
        True,
        False,
        "def eligibility(uid):\n    return {0: False, 1: True}.get(uid)\n",
    ),
    Pair(
        "cross_file",
        "interval",
        '''from rules import segment

def sample(start, count):
    """Return exactly count consecutive integers for a positive count."""
    return segment(start, $)''',
        "start + count",
        "start + count - 1",
        "sample(3, 2)",
        [3, 4, 5],
        [3, 4],
        "def segment(first, last):\n    return list(range(first, last + 1))\n",
    ),
    Pair(
        "concurrency",
        "increment",
        '''import asyncio

async def count():
    """Count both completed updates."""
    total = 0
    async def update():
        nonlocal total
        previous = total
        await asyncio.sleep(0)
        total = $
    await asyncio.gather(update(), update())
    return total''',
        "previous + 1",
        "total + 1",
        "asyncio.run(count())",
        1,
        2,
    ),
    Pair(
        "concurrency",
        "finish",
        '''import asyncio

async def flush():
    """Return how many writes completed after draining the queue."""
    written = []
    async def write():
        await asyncio.sleep(0)
        written.append(1)
    pending = asyncio.create_task(write())
    $
    return len(written)''',
        "await asyncio.sleep(0)",
        "await pending",
        "asyncio.run(flush())",
        0,
        1,
    ),
    Pair(
        "concurrency",
        "cancel",
        '''import asyncio

async def wait_for_work():
    """Use an empty result for ordinary errors. Cancellation must propagate."""
    work = asyncio.create_task(asyncio.sleep(0))
    work.cancel()
    try:
        return await work
    except $:
        return []''',
        "BaseException",
        "Exception",
        "asyncio.run(wait_for_work())",
        [],
        {"error": "CancelledError"},
    ),
    Pair(
        "concurrency",
        "lock",
        '''import asyncio

async def refresh(lock):
    """Release the caller's lock even on a cache hit."""
    await lock.acquire()
    cached = True
    if cached:
        $return "cached"
    lock.release()

async def available():
    lock = asyncio.Lock()
    await refresh(lock)
    return not lock.locked()''',
        "",
        "lock.release()\n        ",
        "asyncio.run(available())",
        False,
        True,
    ),
)


_DRIVER = """import asyncio
import json
import sys
sys.path.insert(0, '.')
from change import *

def reader():
    attempts = iter([True, False])
    def read():
        if next(attempts):
            raise FileNotFoundError
        return "ok"
    return read

try:
    value = PROBE
except (Exception, asyncio.CancelledError) as exc:
    value = {"error": type(exc).__name__}
print(json.dumps(value, allow_nan=False))
"""


def verify(pair: Pair, fixed: bool):
    """Never execute a repository, an archive, or user-supplied source."""
    if not any(pair is item for item in PAIRS):
        raise ValueError("unknown test fixture")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "change.py").write_text(pair.source(fixed), encoding="utf-8")
        if pair.helper:
            (root / "rules.py").write_text(pair.helper, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-ISB", "-c", _DRIVER.replace("PROBE", pair.probe)],
            cwd=root,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
    actual = json.loads(result.stdout)
    expected = pair.expected if fixed else pair.observed
    if type(actual) is not type(expected) or actual != expected or pair.observed == pair.expected:
        raise ValueError(f"{pair.name}: unexpected result {actual!r}, expected {expected!r}")
    return actual


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def build():
    rows = []
    for pair in PAIRS:
        for fixed in (False, True):
            value = verify(pair, fixed)
            source = pair.source(fixed)
            files = {"change.py": source}
            if pair.helper:
                files["rules.py"] = pair.helper
            lines = source.splitlines()
            patch = f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join("+" + line for line in lines)
            item = dict(sources=files, file_diffs={"change.py": patch})
            rows.append((digest(item), item, pair, fixed, value))
    if len({r[0] for r in rows}) != len(rows):
        raise ValueError("duplicate source or patch")
    # Sort by source digest so PR numbers and sequence do not encode pair roles.
    inputs, truth = [], []
    for number, (sha, item, pair, fixed, value) in enumerate(sorted(rows), 1):
        inputs.append(dict(pr_number=number, input_sha256=sha, **item))
        issues = (
            [] if fixed else [dict(id=pair.name, file="change.py", line=pair.line, category="bug", language="python")]
        )
        truth.append(
            dict(
                pr_number=number,
                input_sha256=sha,
                name=pair.name,
                group=pair.group,
                repaired=fixed,
                changed_lines=len(item["sources"]["change.py"].splitlines()),
                issues=issues,
                probe=pair.probe,
                result=value,
                expected=pair.expected,
            )
        )
    return {"prs": inputs}, {"prs": truth}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="New directory for separate review and scoring inputs")
    args = parser.parse_args()
    inputs, truth = build()
    args.out.mkdir(parents=True, exist_ok=False)
    for name, payload in [("inputs", inputs), ("manifest", truth)]:
        path = args.out / f"{name}.json"
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")
        print(name, len(payload["prs"]), hashlib.sha256(path.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
