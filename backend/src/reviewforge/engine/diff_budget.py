"""Budget the diff shown to agents. Keep original anchors and never alter the stored patch."""

from __future__ import annotations

import re
from bisect import bisect_right
from itertools import accumulate, groupby

_HUNK = re.compile(r"(?m)^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")
_COUNTS = re.compile(r" \(\+\d+ -\d+\)\n")
_GAP = "...[diff truncated to prompt budget]..."
_ROW_GAP = "[... omitted rows ...]"


def bounded_text(value: str, max_chars: int, *, label: str = "diff") -> str:
    """Keep both ends of free-form text, including summaries from older clients."""
    if len(value) <= max_chars:
        return value
    marker = f"\n...[{label} truncated to prompt budget]...\n"
    available = max_chars - len(marker)
    if available <= 0:
        return marker[: max(0, max_chars)]
    head = available // 2
    return value[:head] + marker + value[-(available - head) :]


def _shares(sizes: list[int], capacity: int) -> list[int]:
    """Water-fill in size order so small sections give unused space back."""
    result = [0] * len(sizes)
    for rank, index in enumerate(sorted(range(len(sizes)), key=sizes.__getitem__)):
        result[index] = min(sizes[index], capacity // (len(sizes) - rank))
        capacity -= result[index]
    return result


def _hunks(patch: str) -> list[str]:
    if not _HUNK.match(patch):
        return []
    offsets = [m.start() for m in _HUNK.finditer(patch)] + [len(patch)]
    return [patch[start:end].removesuffix("\n") for start, end in zip(offsets, offsets[1:])]


def _thresholds(hunks: list[str], size: int) -> list[int]:
    """Exact cost of showing the k smallest hunks, including the omission notice.

    A full patch needs no notice, so several thresholds can coincide at its size.
    """
    costs = accumulate(sorted(len(h) + 1 for h in hunks))
    return [min(size, len(_GAP) + cost) for cost in costs]


def _compact_context(hunk: str) -> str:
    """Mark omitted context runs with their line count. Keep every visible +/- row."""
    result = []
    for context, rows in groupby(hunk.split("\n"), key=lambda row: row.startswith(" ")):
        run = list(rows)
        text = "\n".join(run)
        marker = f"[... {len(run)} unchanged ...]"
        result.append(marker if context and len(marker) < len(text) else text)
    return "\n".join(result)


def _cover_more_files(
    sections: list[tuple[str, str]],
    hunks: list[list[str]],
    costs: list[list[int]],
    shares: list[int],
    rendered: list[str],
) -> None:
    """Reclaim unused space, then compress one context-rich hunk per donor.

    Preserve visible changes and at least one complete hunk in each covered file.
    One transfer can lose at most one whole hunk and always completes another.
    """
    missing = sorted((c[0] - len(rendered[i]), i) for i, c in enumerate(costs) if c and c[0] > shares[i])
    if not missing:
        return
    spare = sum(shares) - sum(map(len, rendered))
    donors = []
    for i, thresholds in enumerate(costs):
        count = bisect_right(thresholds, shares[i])
        if not count:
            continue
        # Inspect only projected rows. Partial hunks can also release context.
        text = rendered[i]
        starts = [m.start() for m in _HUNK.finditer(text)] + [len(text)]
        for start, end in zip(starts, starts[1:]):
            snippet = text[start:end].removesuffix("\n")
            partial = f"\n{_ROW_GAP}" in snippet
            if count == 1 and not partial:
                continue
            compact = _compact_context(snippet)
            saved = len(snippet) - len(compact)
            if saved > 0:
                donors.append((partial, saved, i, start, start + len(snippet), compact))
    # A partial preview costs no whole hunk. Prefer that option whenever it suffices.
    donors.sort()
    used = set()
    for need, target in missing:
        if need > spare:
            donor = next((d for d in reversed(donors) if d[2] not in used and d[1] + spare >= need), None)
            if donor is None:
                break
            _, saved, i, start, end, compact = donor
            rendered[i] = rendered[i][:start] + compact + rendered[i][end:]
            used.add(i)
            spare += saved
        rendered[target] = _bounded_patch(sections[target][1], hunks[target], costs[target][0])
        spare -= need


def _rebalance(costs: list[list[int]], sizes: list[int], shares: list[int]) -> None:
    """Pool half the space of files that cannot show even one complete hunk.

    Protect already complete evidence and a preview per remaining file. Buy
    first hunks in ascending extra cost, then return any unused space fairly.
    """
    needs: dict[int, int] = {}
    pool = 0
    for i, thresholds in enumerate(costs):
        if not thresholds:
            continue
        target = thresholds[0]
        if target > shares[i]:
            reserve = max(len(_GAP), shares[i] // 2)
            if reserve < shares[i]:
                pool += shares[i] - reserve
                shares[i] = reserve
                needs[i] = target - reserve
    for i in sorted(needs, key=needs.__getitem__):
        if needs[i] > pool:
            break
        shares[i] += needs[i]
        pool -= needs[i]
    if pool:
        extras = _shares([sizes[i] - shares[i] for i in needs], pool)
        for i, extra in zip(needs, extras, strict=True):
            shares[i] += extra


def _partial(hunk: str, limit: int) -> str:
    """Fit whole rows at both ends, label the gap and preserve the original header."""
    header, _, body = hunk.partition("\n")
    remaining = limit - len(header) - len(_ROW_GAP) - 1
    if remaining <= 0:
        return ""
    rows = body.split("\n")
    left, right = 0, len(rows)
    # Alternate ends. If one side has an oversized row, spend the rest on the other.
    while left < right:
        previous = remaining
        if len(rows[left]) + 1 <= remaining:
            remaining -= len(rows[left]) + 1
            left += 1
        if left < right and len(rows[right - 1]) + 1 <= remaining:
            remaining -= len(rows[right - 1]) + 1
            right -= 1
        if previous == remaining:
            break
    if left == 0 and right == len(rows):
        return ""
    return "\n".join([header, *rows[:left], _ROW_GAP, *rows[right:]])


def _bounded_patch(patch: str, hunks: list[str], limit: int) -> str:
    if len(patch) <= limit:
        return patch
    if not hunks:
        return bounded_text(patch, limit)
    # Complete smaller hunks first. Spend any remainder on one partial hunk,
    # then restore source order. The file-level marker also covers skipped hunks.
    remaining = limit - len(_GAP)
    if remaining <= 0:
        return _GAP[:limit]
    selected = {}
    for i in sorted(range(len(hunks)), key=lambda i: len(hunks[i])):
        if len(hunks[i]) + 1 > remaining:
            partial = _partial(hunks[i], remaining - 1)
            if partial:
                selected[i] = partial
            break
        selected[i] = hunks[i]
        remaining -= len(hunks[i]) + 1
    return "\n".join([_GAP, *(selected[i] for i in sorted(selected))])


def render_sections(sections: list[tuple[str, str]], limit: int, *, separator: str, suffix: str = "") -> str:
    """Account for headers and separators before sharing the remaining patch space."""
    overhead = sum(len(h) for h, _ in sections) + max(0, len(sections) - 1) * len(separator) + len(suffix)
    # If even metadata would overflow, show only complete headers and a global gap.
    # A truncated path could wrongly attribute evidence to another file.
    if overhead + sum(min(len(patch), len(_GAP)) for _, patch in sections) > limit:
        parts = [_GAP[: max(0, limit)]]
        remaining = limit - len(parts[0])
        for header, _ in sections:
            if len(header) > remaining:
                continue
            parts.append(header.removesuffix("\n"))
            remaining -= len(header)
        return "\n".join(parts)
    sizes = [len(patch) for _, patch in sections]
    if sum(sizes) + overhead <= limit:
        return separator.join(header + patch for header, patch in sections) + suffix
    shares = _shares(sizes, limit - overhead)
    hunks = [_hunks(patch) for _, patch in sections]
    costs = [_thresholds(group, size) for group, size in zip(hunks, sizes, strict=True)]
    _rebalance(costs, sizes, shares)
    rendered = [
        _bounded_patch(patch, group, share) for (_, patch), group, share in zip(sections, hunks, shares, strict=True)
    ]
    _cover_more_files(sections, hunks, costs, shares, rendered)
    return separator.join(header + body for (header, _), body in zip(sections, rendered, strict=True)) + suffix


def planner_diff(summary: str, files: list[str], diffs: dict[str, str] | None, limit: int) -> str:
    """Use only an exact decomposition of the webhook summary, never a different snapshot."""
    if len(summary) <= limit or not files or not diffs:
        return bounded_text(summary, limit)
    sections = []
    offset = 0
    for path in files:
        prefix = f"--- {path}"
        counts = _COUNTS.match(summary, offset + len(prefix))
        patch = diffs.get(path)
        if (
            not summary.startswith(prefix, offset)
            or not counts
            or not isinstance(patch, str)
            or not summary.startswith(patch, counts.end())
        ):
            return bounded_text(summary, limit)
        sections.append((summary[offset : counts.end()], patch))
        offset = counts.end() + len(patch)
        if offset < len(summary) and summary[offset] != "\n":
            return bounded_text(summary, limit)
        offset += 1
    if offset != len(summary) + 1:
        return bounded_text(summary, limit)
    return render_sections(sections, limit, separator="\n")
