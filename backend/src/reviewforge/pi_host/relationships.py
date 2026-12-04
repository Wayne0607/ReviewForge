"""Question-directed navigation. Approximate references never prove call edges."""

import re
import subprocess
from pathlib import PurePosixPath

from reviewforge.engine.discovery_context import _definitions
from reviewforge.engine.symbol_extractor import extract_calls, extract_imports

RELATIONS = {"definition", "callers", "callees", "implementations", "registration", "tests", "imports", "references"}


def related(snap, symbol, question, file_glob="*", side="head", relation="references", anchor_path="", offset=0):
    if not question.strip() or not symbol.strip() or relation not in RELATIONS or type(offset) is not int or offset < 0:
        raise ValueError("related needs a concrete question, named symbol, relation and valid offset")
    names = [symbol.rsplit(".", 1)[-1]]
    preferred, unresolved = set(), []
    if anchor_path:
        anchor = snap.text(anchor_path, side)
        for imp in extract_imports(anchor, anchor_path):
            if (imp.local_name or imp.name) != names[0]:
                continue
            if imp.name not in {"*", names[0]}:
                names.insert(0, imp.name)
            module = imp.source
            if module.startswith("."):
                parent = PurePosixPath(anchor_path).parent
                if "/" in module:
                    stem = str(parent / module)
                else:
                    dots = len(module) - len(module.lstrip("."))
                    for _ in range(max(0, dots - 1)):
                        parent = parent.parent
                    stem = str(parent / module.lstrip(".").replace(".", "/"))
            else:
                stem = module.replace(".", "/")
                if anchor_path.endswith(".py"):
                    preferred.add("src/" + stem + ".py")
            parts = []
            for part in stem.split("/"):
                if part == "..":
                    if parts:
                        parts.pop()
                elif part not in {"", "."}:
                    parts.append(part)
            stem = "/".join(parts)
            preferred.update(
                stem + suffix for suffix in (".py", "/__init__.py", ".ts", ".js", ".es6", "/index.ts", "/index.js")
            )
        if relation == "callees":
            names = list(dict.fromkeys(c.callee for c in extract_calls(anchor, anchor_path) if c.caller == names[0]))
            if not names:
                unresolved.append("No safely extracted callees; inspect the anchor original and dynamic dispatch.")
    hits, navigations, seen = [], [], set()
    for name in names[:12]:
        page = snap.search(name, file_glob, side)
        navigations.append(page)
        for hit in page["matches"]:
            key = hit["path"], hit["line"]
            if key not in seen:
                seen.add(key)
                hits.append(hit)
    candidates, failures = [], []
    for hit in hits:
        path, line = hit["path"], hit["line"]
        try:
            raw = snap.text(path, side)
            defs = _definitions(raw, path)
            owners = [d for d in defs if d.end_line and d.line <= line <= d.end_line]
            owner = min(owners, key=lambda d: d.end_line - (d.start_line or d.line)) if owners else None
            definition = next((d for d in defs if d.line == line and d.name in names), None)
            text = hit["text"]
            is_test = bool(re.search(r"(^|[/_.-])(test|tests|spec|specs)([/_.-]|$)", path, re.I))
            is_call = any(re.search(r"\b" + re.escape(name) + r"\s*\(", text) for name in names)
            selected = {
                "definition": bool(definition),
                "callees": bool(definition),
                "callers": is_call and not definition,
                "implementations": bool(re.search(r"\b(class|impl|extends|implements|struct)\b", text))
                and not definition,
                "registration": bool(
                    re.search(r"register|registry|import_module|grouptype|setdefault|__subclasses__", text, re.I)
                ),
                "tests": is_test,
                "imports": bool(re.search(r"\b(import|from|require|use)\b", text)),
                "references": True,
            }[relation]
            if not selected:
                continue
            chosen = definition or owner
            start = (chosen.start_line or chosen.line) if chosen else max(1, line - 5)
            end = chosen.end_line if chosen and chosen.end_line else min(len(raw.splitlines()), line + 15)
            score = (0 if path in preferred else 1, 0 if definition else 1, 0 if path == anchor_path else 1, path, line)
            candidates.append((score, path, start, end, line, bool(definition)))
        except (ValueError, UnicodeError, subprocess.SubprocessError) as error:
            failures.append({"path": path, "error": str(error)[:200]})
    candidates.sort()
    unique = list({(c[1], c[2], c[3]): c for c in reversed(candidates)}.values())
    unique.sort()
    sources, scopes, relations = {}, [], []
    for _, path, start, end, line, exact in unique[offset : offset + 3]:
        try:
            result = snap.read(path, side, start, end)
            sources.update(result["sources"])
            scopes.append({"path": path, **result["read_scope"]})
            relations.append(
                {
                    "relation": relation,
                    "path": path,
                    "line": line,
                    "resolution": "named-definition" if exact else "approximate-reference",
                    "source_ids": list(result["sources"]),
                }
            )
        except (ValueError, UnicodeError, subprocess.SubprocessError) as error:
            failures.append({"path": path, "error": str(error)[:200]})
    if relation in {"callers", "callees", "implementations", "registration"}:
        unresolved.append(
            "Dynamic dispatch and registrations require original-code investigation; this is not a complete call graph."
        )
    return {
        "question": question,
        "relation": relation,
        "side": side,
        "anchor_path": anchor_path,
        "navigation": navigations,
        "sources": sources,
        "read_scopes": scopes,
        "relations": relations,
        "failures": failures,
        "omitted": max(0, len(unique) - offset - 3),
        "next_offset": offset + 3 if len(unique) > offset + 3 else None,
        "unresolved": unresolved,
        "complete": False,
    }
