"""Bound tool projections without silently dropping their source anchors.

The gateway/state keep the complete patch. These excerpts describe only what
was delivered; omitted source is never evidence that code does not exist.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_HUNK = re.compile(r"(?m)^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@[^\n]*")
_LINE = re.compile(r"^(\d+):")


@dataclass(frozen=True)
class ReadFileExcerpt:
    """An intact contiguous source range; completeness of a read is separate."""

    text: str
    start: int
    end: int
    requested_start: int
    requested_end: int
    request_complete: bool


def project_read_file(args: dict[str, Any], result: Any, *, limit: int) -> ReadFileExcerpt | None:
    """Preserve actual whole lines, without making a clipped file an unusable source.

    Ranged gateway reads are numbered; full reads are original bytes. Never
    infer an intact range from a truncated line, an error, or discontinuous
    numbered output. Omitted rows stay outside the returned source identity.
    """
    text = str(result or "")
    if not text.strip() or text.lstrip().lower().startswith(
        ("error:", "read failed:", "tool error:", "file not found", "[read failed")
    ):
        return None
    rows = text.splitlines(keepends=True)
    start = int(args.get("start_line") or 1)
    numbered = (args.get("start_line") is not None or args.get("end_line") is not None) and all(
        _LINE.match(row) for row in rows
    )
    if numbered:
        numbers = [int(_LINE.match(row)[1]) for row in rows]
        if numbers != list(range(start, start + len(rows))):
            return None
        originals = []
        for row in rows:
            body = row[_LINE.match(row).end() :]
            originals.append(body[1:] if body.startswith(" ") else body)
        display_rows = rows
    else:
        numbers = list(range(start, start + len(rows)))
        originals = rows
        display_rows = [f"{number}: {row}" for number, row in zip(numbers, rows, strict=True)]
    first, last = 0, len(rows)
    if len(text) > limit:
        focus = args.get("focus_line")
        at = numbers.index(focus) if focus in numbers else 0
        first, last = _window(display_rows, at, max(0, limit - 500))
    if first == last or not "".join(originals[first:last]).strip():
        return None
    return ReadFileExcerpt(
        text="".join(originals[first:last]),
        start=numbers[first],
        end=numbers[last - 1],
        requested_start=start,
        requested_end=int(args.get("end_line") or numbers[-1]),
        request_complete=first == 0 and last == len(rows),
    )


def _hunks(patch: str) -> list[tuple[int, int, str]]:
    matches = list(_HUNK.finditer(patch))
    return [
        (int(m[1]), int(m[2] or 1), patch[m.start() : matches[i + 1].start() if i + 1 < len(matches) else len(patch)])
        for i, m in enumerate(matches)
    ]


def focus_diff(patch: str, line: int) -> str:
    """Return an original hunk at a head line, with explicit selection scope."""
    if line < 1:
        raise ValueError("focus_line must be >= 1")
    hunks = _hunks(patch)
    for start, count, hunk in hunks:
        if start <= line < start + max(1, count):
            return (
                f"[diff excerpt: head focus_line={line}; omitted_hunks={len(hunks) - 1}; "
                "other hunks were not delivered]\n" + hunk
            )
    return f"No matching diff hunk for head line {line} in supplied patch; patch completeness is not established."


def _window(lines: list[str], anchor: int, capacity: int) -> tuple[int, int]:
    """Choose contiguous whole lines around the anchor, never partial code."""
    first, last = anchor, anchor + 1
    used = len(lines[anchor])
    if used > capacity:
        return anchor, anchor
    left_open = right_open = True
    while left_open or right_open:
        if left_open:
            if first and used + len(lines[first - 1]) <= capacity:
                first -= 1
                used += len(lines[first])
            else:
                left_open = False
        if right_open:
            if last < len(lines) and used + len(lines[last]) <= capacity:
                used += len(lines[last])
                last += 1
            else:
                right_open = False
    return first, last


def project_tool_result(
    name: str,
    args: dict[str, Any],
    result: Any,
    *,
    limit: int,
    anchor_file: str = "",
    anchor_line: int = 0,
) -> str:
    """Project a tool result, exposing omitted ranges and how to continue.

    A line larger than the projection budget yields an explicit gap rather
    than an apparently complete, sliced code line. Short results are intact.
    """
    text = str(result)
    if len(text) <= limit:
        return text
    # Reserve space for scope/range metadata; the source budget stays bounded.
    capacity = max(0, limit - 500)
    requested_focus = args.get("focus_line")
    focus = requested_focus if isinstance(requested_focus, int) and not isinstance(requested_focus, bool) else 0
    if not focus and args.get("file_path") == anchor_file:
        focus = anchor_line

    if name == "read_diff":
        hunks = _hunks(text)
        if hunks:
            selected = next((h for h in hunks if h[0] <= focus < h[0] + max(1, h[1])), hunks[0])
            start, count, hunk = selected
            rows = hunk.splitlines(keepends=True)
            head = start
            at = 1
            for i, row in enumerate(rows[1:], 1):
                # Removed lines do not advance the head cursor. Prefer the
                # actual head line, rather than the first of many deletions
                # sharing its cursor (which could hide the added anchor).
                if head == focus and row.startswith((" ", "+")):
                    at = i
                    break
                if row.startswith((" ", "+")):
                    head += 1
            body = rows[1:]
            if body:
                if len(rows[0]) > capacity:
                    return "[tool output incomplete: diff header exceeds projection capacity; evidence gap]"[:limit]
                first, last = _window(body, min(at - 1, len(body) - 1), max(0, capacity - len(rows[0])))
                if first == last:
                    return "[tool output incomplete: diff line exceeds projection capacity; evidence gap]"[:limit]
                excerpt = rows[0] + "".join(body[first:last])
                partial = first > 0 or last < len(body)
                projected = (
                    f"[tool output incomplete: diff head range={start}-{start + max(1, count) - 1}; "
                    f"focus_line={focus}; partial_hunk={str(partial).lower()}; "
                    "other hunks omitted; read_diff(focus_line=N) selects another hunk; "
                    "omitted code cannot prove absence]\n" + excerpt
                )
                return projected if len(projected) <= limit else "[tool output incomplete: evidence gap]"[:limit]

    if name == "read_file":
        lines = text.splitlines(keepends=True)
        numbered = bool(args.get("start_line") is not None or args.get("end_line") is not None)
        if numbered and all(_LINE.match(line) for line in lines):
            numbers = [int(_LINE.match(line)[1]) for line in lines]
        else:
            start = int(args.get("start_line") or 1)
            numbers = list(range(start, start + len(lines)))
            lines = [f"{number}: {line}" for number, line in zip(numbers, lines, strict=True)]
        at = numbers.index(focus) if focus in numbers else 0
        first, last = _window(lines, at, capacity)
        if first == last:
            return (
                f"[tool output incomplete: source line {numbers[at]} exceeds projection capacity; "
                "no partial source line was delivered; this is an evidence gap]"
            )[:limit]
        projected = (
            f"[tool output incomplete: delivered lines={numbers[first]}-{numbers[last - 1]}; "
            f"requested source lines={numbers[0]}-{numbers[-1]}; "
            "read_file(start_line=N,end_line=M) continues; omitted code cannot prove absence]\n"
            + "".join(lines[first:last])
        )
        return projected if len(projected) <= limit else "[tool output incomplete: evidence gap]"[:limit]

    marker = "\n[tool output incomplete: result truncated; narrow the query; omitted results cannot prove absence]"
    return text[: max(0, limit - len(marker))] + marker[:limit]
