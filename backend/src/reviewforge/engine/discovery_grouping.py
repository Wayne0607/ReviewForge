"""Bounded discovery groups from approximate changed declarations/references.

These lexical edges choose investigation order; they never prove call reachability.
Every input path is assigned once, including isolated and oversized files.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

_DECLARATION = re.compile(
    r"\b(?:def|class|interface|function|const|let|var|type)\s+([A-Za-z_$][\w$]*)"
    r"|\bfunc\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)"
)


def related_file_groups(
    files: list[str], patches: dict[str, str], *, max_files: int, max_chars: int
) -> list[list[str]]:
    """Pack related paths first, keeping the original order as the final tie break."""
    files = list(dict.fromkeys(files))
    texts = {path: str(patches.get(path, "")) for path in files}
    names = {
        path: {name for match in _DECLARATION.findall(text) for name in match if len(name) >= 4}
        for path, text in texts.items()
    }
    tokens = {path: set(re.findall(r"[A-Za-z_$][\w$]*", text)) for path, text in texts.items()}
    costs = {path: len(f"### {path}\n{text}\n\n") for path, text in texts.items()}
    edges = {}
    for i, left in enumerate(files):
        for right in files[i + 1 :]:
            score = 4 * len((names[left] & tokens[right]) | (names[right] & tokens[left]))
            # Explicit module paths are useful navigation even with no parsed declaration.
            for target, source in ((left, right), (right, left)):
                stem = PurePosixPath(target).stem
                if len(stem) >= 4 and re.search(r"[\"'/]" + re.escape(stem) + r"(?:[.\"'/]|$)", texts[source]):
                    score += 3
            edges[left, right] = edges[right, left] = score
    remaining = files.copy()
    groups = []
    while remaining:
        seed = max(remaining, key=lambda p: sum(edges.get((p, other), 0) for other in remaining))
        remaining.remove(seed)
        group, cost = [seed], costs[seed]
        while remaining and len(group) < max_files:
            fits = [p for p in remaining if cost + costs[p] <= max_chars]
            if not fits:
                break
            chosen = max(fits, key=lambda p: sum(edges.get((p, member), 0) for member in group))
            group.append(chosen)
            cost += costs[chosen]
            remaining.remove(chosen)
        groups.append(group)
    return groups
