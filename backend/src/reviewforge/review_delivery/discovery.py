"""Discovery navigation over the frozen diff and the lead session's actual original deliveries."""

from __future__ import annotations

from bisect import bisect_right

from .excerpts import original_ranges
from .tools import spec

DISCOVERY_SCOPE_TOOL = spec(
    "read_discovery_scope",
    "List changed regions whose original lines have not all reached this discovery session. "
    "Counts describe source delivery only. Review related behavior even when all originals have been delivered.",
    {
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
    },
)


def discovery_context():
    return {
        "discovery": (
            "Consider relationships between changed behaviors and the evidence for their intended effect. "
            "Use read_discovery_scope for outstanding source locations and finish_review.gaps for unresolved questions."
        )
    }


def _range_index(rows):
    # The store orders intervals by start within each (side, path). Merge adjacent reads, preserving holes.
    merged = {}
    for row in rows:
        start, end = row["start_line"], row["end_line"]
        if type(start) is not int or type(end) is not int or start < 1 or end < start:
            continue
        intervals = merged.setdefault((row["side"], row["path"]), [])
        if intervals and start <= intervals[-1][1] + 1:
            intervals[-1] = (intervals[-1][0], max(end, intervals[-1][1]))
        else:
            intervals.append((start, end))
    return merged


def discovery_scope(regions, store, session_id, *, offset=0, limit=20):
    """Show missing hunk originals on each applicable side without copying source bytes into another role."""
    index = _range_index(store.delivered_file_ranges(session_id))
    counts = {"delivered": 0, "partial": 0, "unseen": 0, "unsupported": 0}
    outstanding = []
    outstanding_count = 0
    for region in regions:
        path = region["path"]
        required, gaps = original_ranges([region], path)
        missing = []
        observed = False
        for span in required:
            start, end = span["start_line"], span["end_line"]
            intervals = index.get((span["side"], path), ())
            # The last interval starting by 'end' is sufficient both to find overlap and to test containment.
            i = bisect_right(intervals, end, key=lambda interval: interval[0]) - 1
            overlap = i >= 0 and intervals[i][1] >= start
            observed |= overlap
            if not (overlap and intervals[i][0] <= start and intervals[i][1] >= end):
                missing.append({key: span[key] for key in ("side", "start_line", "end_line")})
        if gaps or not required:
            status = "unsupported"
        elif not missing:
            counts["delivered"] += 1
            continue
        else:
            status = "partial" if observed else "unseen"
        counts[status] += 1
        if offset <= outstanding_count < offset + limit:
            item = {
                "region_id": region["id"],
                "path": path,
                "status": status,
                "required_ranges_not_fully_delivered": missing,
            }
            if gaps:
                item["reason"] = gaps[0]["reason"]
            outstanding.append(item)
        outstanding_count += 1
    next_offset = offset + limit if offset + limit < outstanding_count else None
    return {
        "basis": "pinned hunk originals delivered to the discovery session",
        "session_id": session_id,
        "total_regions": len(regions),
        "counts": counts,
        "outstanding": outstanding,
        "next_offset": next_offset,
    }
