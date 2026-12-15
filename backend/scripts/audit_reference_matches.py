"""Audit frozen public-reference matches. Never query a judge or change stored scores."""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter, defaultdict
from pathlib import Path


def audit(items: list[dict], completed: dict, source: str, comparison: str) -> dict:
    groups = {key: defaultdict(Counter) for key in ("severity", "category")}
    rows = []
    seen = set()
    for item in items:
        url = item["golden_url"]
        if url in seen:
            raise ValueError(f"duplicate PR {url}")
        seen.add(url)
        refs = item["golden_comments"]
        scores = completed[f"public173|{url}"]
        pair = []
        for name in (source, comparison):
            score = scores[name]
            hits = score["true_positives"]
            indices = {h["golden_index"] for h in hits}
            if (
                len(hits) != score["tp"]
                or len(indices) != len(hits)
                or len({h["candidate_index"] for h in hits}) != len(hits)
                or score["tp"] + score["fn"] != len(refs)
                or score["tp"] + score["fp"] != score["total_candidates"]
            ):
                raise ValueError(f"inconsistent one-to-one matches for {url}")
            for hit in hits:
                i = hit["golden_index"]
                if (
                    not 0 <= i < len(refs)
                    or refs[i]["comment"] != hit["golden_comment"]
                    or not 0 <= hit["candidate_index"] < score["total_candidates"]
                ):
                    raise ValueError(f"reference or candidate mismatch for {url}")
            for i, ref in enumerate(refs):
                for key, counts in groups.items():
                    counts[ref[key]][name] += int(i in indices)
                    if name == source:
                        counts[ref[key]]["total"] += 1
            pair.append((2 * score["tp"], 2 * score["tp"] + score["fp"] + score["fn"]))
        rows.append(pair)
    if not rows or source == comparison:
        raise ValueError("require PRs and two distinct sources")

    def f1(sample, arm):
        numerator, denominator = zip(*(pair[arm] for pair in sample), strict=True)
        return sum(numerator) / sum(denominator) if sum(denominator) else 0.0

    rng = random.Random(20261215)
    draws = []
    for _ in range(10000):
        sample = rng.choices(rows, k=len(rows))
        draws.append(100 * (f1(sample, 0) - f1(sample, 1)))
    draws.sort()
    return {
        "prs": len(rows),
        "without_reference": sum(not item["golden_comments"] for item in items),
        "micro_f1": {name: f1(rows, i) for i, name in enumerate((source, comparison))},
        "delta_pp": 100 * (f1(rows, 0) - f1(rows, 1)),
        "paired_pr_bootstrap_95_pp": [draws[249], draws[9749]],
        **groups,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--source", default="optimized")
    parser.add_argument("--comparison", default="qodo-v2")
    args = parser.parse_args()
    items = json.loads((args.root / "public-aligned-inputs.json").read_bytes())
    scores = json.loads((args.root / "judge/judged-strict.json").read_bytes())["completed"]
    print(json.dumps(audit(items, scores, args.source, args.comparison), indent=2))
