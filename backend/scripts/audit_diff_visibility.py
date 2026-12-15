"""Replay actual planner and reviewer prompt builders on frozen GitHub PR files, offline."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path

from reviewforge.core.specs import build_registry
from reviewforge.engine.prompt import build_planner_prompt, build_reviewer_prompt

_HUNK = re.compile(r"(?m)^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")


def measure(files: list[dict], role: str) -> dict[str, int]:
    diffs = {f["filename"]: f.get("patch") or "" for f in files}
    if len(diffs) != len(files):
        raise ValueError("duplicate file paths")
    headers = [f"--- {f['filename']} (+{f.get('additions', 0)} -{f.get('deletions', 0)})" for f in files]
    summary = "\n".join(f"{h}\n{patch}" for h, patch in zip(headers, diffs.values(), strict=True))
    ctx = dict(registry=build_registry(), files_changed=list(diffs), diff_summary=summary, diffs=diffs)
    if role == "planner":
        messages = build_planner_prompt(ctx)
        limit = 24000
    else:
        headers = [f"### {path}" for path in diffs]
        messages = build_reviewer_prompt(dict(ctx, files_to_review=list(diffs), reviewer_type="correctness"))
        limit = 36000
    body = messages[1]["content"].rsplit("<<UNTRUSTED_DIFF>>\n", 1)[1].split("\n<<END_UNTRUSTED_DIFF>>")[0]
    if len(body) > limit:
        raise ValueError("diff budget exceeded")
    # An orphaned suffix after a cut has no reliable owner. Require the original header
    # and a complete, verbatim hunk beneath it. Never use a global substring match.
    sections = {}
    known = set(headers)
    current = None
    for line in body.split("\n"):
        if line in known:
            current = line
            if line in sections:
                raise ValueError("ambiguous file header")
            sections[line] = []
        elif current is not None:
            sections[current].append(line)
    total = Counter(
        prs=1,
        chars=len(body),
        files=len(files),
        headers=len(sections),
        oversized=int(
            (len(summary) if role == "planner" else sum(len(f"### {p}\n{s}\n\n") for p, s in diffs.items())) > limit
        ),
    )
    for header, patch in zip(headers, diffs.values(), strict=True):
        visible = "\n" + "\n".join(sections.get(header, [])) + "\n"
        offsets = [m.start() for m in _HUNK.finditer(patch)] + [len(patch)]
        hits = 0
        for start, end in zip(offsets, offsets[1:]):
            hunk = patch[start:end].removesuffix("\n")
            hits += int("\n" + hunk + "\n" in visible)
        total.update(
            hunks=len(offsets) - 1,
            full_hunks=hits,
            files_with_hunks=int(len(offsets) > 1),
            files_with_full_hunk=int(hits > 0),
        )
    return dict(total)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path, help="Directory containing numbered PR JSON files with a files array")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rows = {}
    for source in sorted(args.inputs.glob("*.json")):
        if not source.stem.isdecimal():
            continue
        raw = source.read_bytes()
        files = json.loads(raw)["files"]
        rows[source.stem] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            **{role: measure(files, role) for role in ("planner", "reviewer")},
        }
    if not rows:
        parser.error("no numbered PR files")
    totals = {}
    for role in ("planner", "reviewer"):
        aggregate = Counter()
        for row in rows.values():
            aggregate.update(row[role])
        totals[role] = dict(aggregate)
    args.output.write_text(json.dumps(dict(totals=totals, rows=rows), indent=2) + "\n", encoding="utf-8")
    print(json.dumps(totals, indent=2))


if __name__ == "__main__":
    main()
