"""Pair statically related calls and declarations from head files already read for context.

These excerpts are navigation hints. A textual import does not establish runtime
binding, reachability, or a defect. Do not persist the transient source index.
"""

from __future__ import annotations

import ast
import json
import posixpath
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from reviewforge.core.state import Finding
from reviewforge.engine.cross_pr_analyzer import _import_source_matches_file, _relative_import_matches_file
from reviewforge.engine.symbol_extractor import (
    CallInfo,
    ImportInfo,
    SymbolInfo,
    _python_proven_import_calls,
    _python_scope_bindings,
    detect_language,
)


@dataclass
class IndexedSource:
    text: str
    definitions: list[SymbolInfo]
    imports: list[ImportInfo]
    calls: list[CallInfo]
    added: set[int]


def matches_module(module: str, caller: str, path: str) -> bool:
    if caller == path:
        return False
    if detect_language(caller) == "python":
        if not path.endswith(".py"):
            return False
        if module.startswith("."):
            name = module.lstrip(".")
            up = len(module) - len(name) - 1
            parent = posixpath.dirname(caller)
            if not name or up > parent.count("/") + 1:
                return False
            resolved = posixpath.normpath(posixpath.join(parent, "../" * up + name.replace(".", "/")))
            return path == resolved + ".py"
        return _import_source_matches_file(module, path)
    if detect_language(caller) in ("javascript", "typescript") and detect_language(path) in (
        "javascript",
        "typescript",
    ):
        return _relative_import_matches_file(module, caller, path)
    return False


def _excerpt(lines: list[str], path: str, start: int, end: int, limit: int) -> dict[str, Any] | None:
    if not 1 <= start <= end <= len(lines):
        return None
    text = "\n".join(lines[start - 1 : end])
    if len(text) > limit or not text.strip():
        return None
    return {"path": path, "start": start, "text": text}


def collect_links(index: dict[str, IndexedSource], head: str) -> list[dict[str, Any]]:
    if not head:
        return []
    lines = {p: s.text.split("\n") for p, s in index.items()}
    links = []
    for caller in sorted(index):
        source = index[caller]
        imports = defaultdict(list)
        for imp in source.imports:
            if imp.import_type in ("named", "destructured"):
                imports[imp.local_name or imp.name].append(imp)
        if not imports:
            continue
        proven = _python_proven_import_calls(source.text) if detect_language(caller) == "python" else None
        local_names = {d.name for d in source.definitions}
        seen = set()
        for call in source.calls:
            if call.receiver or call.callee in local_names or len(imports.get(call.callee, ())) != 1:
                continue
            if proven is not None and (call.line, call.callee) not in proven:
                continue
            imp = imports[call.callee][0]
            targets = [p for p in index if matches_module(imp.source, caller, p)]
            if len(targets) != 1:
                continue
            path = targets[0]
            target = index[path]
            defs = [d for d in target.definitions if d.name == imp.name]
            if len(defs) != 1:
                continue
            definition = defs[0]
            start = definition.start_line or definition.line
            end = definition.end_line or definition.line
            anchors = []
            if call.line in source.added or imp.line in source.added:
                anchors.append(caller)
            if any(start <= n <= end for n in target.added):
                anchors.append(path)
            key = (path, imp.name, tuple(anchors))
            if not anchors or key in seen:
                continue
            site = _excerpt(lines[caller], caller, call.line, call.line, 300)
            body = _excerpt(lines[path], path, start, end, 780)
            partial = body is None or not definition.end_line
            if body is None:
                body = _excerpt(lines[path], path, definition.line, definition.line, 300)
            if not site or not body or call.callee not in site["text"]:
                continue
            seen.add(key)
            links.append(
                {
                    "head": head,
                    "anchors": anchors,
                    "symbol": imp.name,
                    "local": call.callee,
                    "module": imp.source,
                    "call": site,
                    "definition": body,
                    "partial_definition": partial,
                    "definition_end": definition.end_line or None,
                }
            )
            if len(seen) >= 8:
                break
    # Preserve direct-call ordering. Member calls need the owning class as well
    # as the method name because unrelated classes may define the same method.
    links.extend(_typed_method_links(index, lines, head))
    return links


def _plain_module(text: str) -> ast.Module | None:
    try:
        module = ast.parse(text)
    except (SyntaxError, RecursionError, ValueError):
        return None
    for node in ast.walk(module):
        if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
            return None
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"exec", "eval", "globals", "locals", "vars"}
        ):
            return None
    return module


def _dataclass_decorator(module: ast.Module, cls: ast.ClassDef) -> bool:
    if len(cls.decorator_list) != 1:
        return False
    decorator = cls.decorator_list[0]
    if isinstance(decorator, ast.Call):
        decorator = decorator.func
    if not isinstance(decorator, ast.Name):
        return False
    imports, bindings, _, _ = _python_scope_bindings(module)
    return (
        imports.count(decorator.id) == 1
        and decorator.id not in bindings
        and any(
            isinstance(n, ast.ImportFrom)
            and not n.level
            and n.module == "dataclasses"
            and n.lineno < cls.lineno
            and any(a.name == "dataclass" and (a.asname or a.name) == decorator.id for a in n.names)
            for n in module.body
        )
    )


def _parameter_type(annotation: ast.expr | None) -> str | None:
    # A nullable reference still has only one declared non-None receiver.
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        if isinstance(annotation.right, ast.Constant) and annotation.right.value is None:
            annotation = annotation.left
        elif isinstance(annotation.left, ast.Constant) and annotation.left.value is None:
            annotation = annotation.right
    return annotation.id if isinstance(annotation, ast.Name) else None


def _plain_member(module: ast.Module, owner: str, name: str) -> ast.FunctionDef | None:
    classes = [n for n in module.body if isinstance(n, ast.ClassDef) and n.name == owner]
    if len(classes) != 1:
        return None
    cls = classes[0]
    if cls.bases or cls.keywords or (cls.decorator_list and not _dataclass_decorator(module, cls)):
        return None
    if any(
        isinstance(n, ast.Attribute)
        and isinstance(n.ctx, (ast.Store, ast.Del))
        and isinstance(n.value, ast.Name)
        and n.value.id in {owner, "self"}
        and n.attr == name
        for n in ast.walk(module)
    ):
        return None
    others = ast.Module(body=[n for n in module.body if n is not cls], type_ignores=[])
    imports, bindings, _, _ = _python_scope_bindings(others)
    if owner in imports or owner in bindings:
        return None
    methods = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name]
    if len(methods) != 1 or methods[0].decorator_list:
        return None
    others = ast.Module(body=[n for n in cls.body if n is not methods[0]], type_ignores=[])
    imports, bindings, _, _ = _python_scope_bindings(others)
    if name in imports or name in bindings or "__getattribute__" in bindings:
        return None
    return methods[0]


def _typed_method_links(index: dict[str, IndexedSource], lines: dict[str, list[str]], head: str):
    """Locate direct calls on an unreassigned, annotated Python parameter.

    The annotation suggests a declaration, never a runtime dispatch guarantee.
    Reuse the head sources already retrieved for this PR.
    """
    modules = {}
    methods = {}
    for caller, source in sorted(index.items()):
        if not caller.endswith(".py") or not source.added or not source.imports:
            continue
        calls = {(c.line, c.receiver, c.callee) for c in source.calls if c.receiver and c.line in source.added}
        if not calls:
            continue
        tree = _plain_module(source.text)
        if tree is None:
            continue
        imports, bindings, _, _ = _python_scope_bindings(tree)
        direct = {n.lineno for n in tree.body if isinstance(n, ast.ImportFrom)}
        known = {
            imp.local_name or imp.name: imp
            for imp in source.imports
            if imp.import_type == "named"
            and imp.line in direct
            and imports.count(imp.local_name or imp.name) == 1
            and (imp.local_name or imp.name) not in bindings
        }
        if not known:
            continue
        for fn in tree.body:
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.decorator_list:
                continue
            body = ast.Module(body=fn.body, type_ignores=[])
            local, assigned, glob, nonlocal_ = _python_scope_bindings(body)
            shadowed = set(local) | assigned | glob | nonlocal_
            params = {}
            for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
                binding = known.get(_parameter_type(arg.annotation))
                if binding and arg.arg not in shadowed and binding.line < fn.lineno:
                    params[arg.arg] = binding
            if not params:
                continue
            for node in _local_calls(body):
                attr = node.func
                if not isinstance(attr, ast.Attribute) or not isinstance(attr.value, ast.Name):
                    continue
                receiver = attr.value.id
                if receiver not in params or (node.lineno, receiver, attr.attr) not in calls:
                    continue
                imp = params[receiver]
                targets = [p for p in index if matches_module(imp.source, caller, p)]
                if len(targets) != 1:
                    continue
                path = targets[0]
                if path not in modules:
                    modules[path] = _plain_module(index[path].text)
                module = modules[path]
                method_key = (path, imp.name, attr.attr)
                if method_key not in methods:
                    methods[method_key] = _plain_member(module, imp.name, attr.attr) if module else None
                method = methods[method_key]
                if not method or not method.end_lineno:
                    continue
                site = _excerpt(lines[caller], caller, node.lineno, node.lineno, 300)
                definition = _excerpt(lines[path], path, method.lineno, method.end_lineno, 780)
                if not site or not definition or attr.attr not in site["text"]:
                    continue
                anchors = [caller]
                if any(method.lineno <= n <= method.end_lineno for n in index[path].added):
                    anchors.append(path)
                yield dict(
                    head=head,
                    anchors=anchors,
                    symbol=f"{imp.name}.{attr.attr}",
                    local=f"{receiver}.{attr.attr}",
                    module=imp.source,
                    call=site,
                    definition=definition,
                    partial_definition=False,
                    definition_end=method.end_lineno,
                    binding="parameter_annotation",
                )


def _local_calls(body: ast.Module):
    pending = list(reversed(body.body))
    while pending:
        node = pending.pop()
        if isinstance(
            node,
            (
                ast.FunctionDef,
                ast.AsyncFunctionDef,
                ast.ClassDef,
                ast.Lambda,
                ast.ListComp,
                ast.SetComp,
                ast.DictComp,
                ast.GeneratorExp,
            ),
        ):
            continue
        if isinstance(node, ast.Call):
            yield node
        pending.extend(reversed(list(ast.iter_child_nodes(node))))


def _unique_export(text: str, name: str) -> ast.FunctionDef | None:
    """Avoid attaching a downstream implementation to a replaced or ambiguous export."""
    try:
        module = ast.parse(text)
    except (SyntaxError, RecursionError):
        return None
    functions = [n for n in module.body if isinstance(n, ast.FunctionDef) and n.name == name]
    if len(functions) != 1 or functions[0].decorator_list:
        return None
    if any(isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names) for n in ast.walk(module)):
        return None
    node = functions[0]
    others = ast.Module(body=[n for n in module.body if n is not node], type_ignores=[])
    imports, bindings, _, _ = _python_scope_bindings(others)
    if name in imports or name in bindings:
        return None
    return node


def forwarded_import(source: IndexedSource, link: dict[str, Any]) -> ImportInfo | None:
    """Find a single direct return through an unconditional Python import."""
    if link.get("binding") or link["partial_definition"] or not link["definition"]["path"].endswith(".py"):
        return None
    function = _unique_export(source.text, link["symbol"])
    if not function or function.lineno != link["definition"]["start"]:
        return None
    body = function.body
    if ast.get_docstring(function) is not None:
        body = body[1:]
    if len(body) != 1 or not isinstance(body[0], ast.Return):
        return None
    call = body[0].value
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
        return None
    local = call.func.id
    if (call.lineno, local) not in _python_proven_import_calls(source.text):
        return None
    imports = [i for i in source.imports if i.import_type == "named" and (i.local_name or i.name) == local]
    return imports[0] if len(imports) == 1 else None


def forwarded_definition(text: str, path: str, imp: ImportInfo) -> dict[str, Any] | None:
    """Only attach a complete, bounded, top-level function from the same snapshot."""
    node = _unique_export(text, imp.name)
    if not node or not node.end_lineno:
        return None
    definition = _excerpt(text.split("\n"), path, node.lineno, node.end_lineno, 780)
    if not definition:
        return None
    return {"local": imp.local_name or imp.name, "module": imp.source, "symbol": imp.name, "definition": definition}


def select_links(links: list[dict[str, Any]], files: list[str], head: str) -> list[dict[str, Any]]:
    """Reserve at most half of the correctness manifest for whole related pairs."""
    result = []
    # Keep first-hop coverage stable. Spend only spare space on the downstream implementation.
    extensions = {}
    ranked = []
    for item in sorted(links, key=lambda item: item["partial_definition"]):
        if "forwarded" in item:
            direct = {k: v for k, v in item.items() if k != "forwarded"}
            extensions[id(direct)] = item
            item = direct
        ranked.append(item)
    # Give each file one turn before filling spare space with additional matches.
    while True:
        previous = len(result)
        for path in files:
            for item in ranked:
                if item["head"] != head or path not in item["anchors"] or item in result:
                    continue
                if len(json.dumps([*result, item], ensure_ascii=False, separators=(",", ":"))) <= 1650:
                    result.append(item)
                    break
        if len(result) == previous:
            for i, direct in enumerate(result):
                if id(direct) in extensions:
                    upgraded = [*result[:i], extensions[id(direct)], *result[i + 1 :]]
                    if len(json.dumps(upgraded, ensure_ascii=False, separators=(",", ":"))) <= 1650:
                        result = upgraded
            return result


def links_for_findings(source: list[dict[str, Any]], head: str, findings: list[Finding]) -> list[dict[str, Any]]:
    """Use identical revision, anchor and line checks in calibration and verification."""
    if not head or not source:
        return []
    eligible = [f for f in findings if f.reviewer == "correctness_reviewer" and f.line > 0]
    links = []
    for item in source:
        if item["head"] != head:
            continue
        call, definition = item["call"], item["definition"]
        ids = [
            f.id
            for f in eligible
            if f.file in item["anchors"]
            and (
                (f.file == call["path"] and f.line == call["start"])
                or (
                    f.file == definition["path"]
                    and definition["start"] <= f.line <= (item["definition_end"] or definition["start"])
                )
            )
        ]
        if ids:
            links.append({**item, "finding_ids": ids})
    return select_links(links, list(dict.fromkeys(f.file for f in eligible)), head)
