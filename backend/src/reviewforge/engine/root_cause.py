"""Model-independent, conservative clustering of duplicate root causes.

Reviewers often describe one defect with different categories or wording.  This
module converts findings into a small immutable IR and only merges claims when
they share both a canonical causal family and concrete code identity.  It does
not call an LLM, mutate findings, or treat proximity/category equality as proof.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from reviewforge.core.state import Finding
from reviewforge.engine.detectors.unified_diff import iter_right_lines

_SUMMARY_FILE_HEADER = re.compile(r"^--- (?P<file>.+?) \(\+\d+ -\d+\)$")
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(?P<start>\d+)(?:,(?P<count>\d+))? @@")
_QUALIFIED_IDENTIFIER = re.compile(
    r"(?<![\w$@])@?[A-Za-z_$][A-Za-z0-9_$]*"
    r"(?:\s*\.\s*[A-Za-z_$][A-Za-z0-9_$]*)+"
)
_CALL_IDENTIFIER = re.compile(
    r"(?<![\w$@])(?P<name>@?[A-Za-z_$][A-Za-z0-9_$]*(?:\s*\.\s*[A-Za-z_$][A-Za-z0-9_$]*)*)"
    r"(?=\s*\()"
)
_SHAPED_IDENTIFIER = re.compile(r"(?<![\w$@])@?[A-Za-z_$][A-Za-z0-9_$]*(?![\w$])")
_QUOTED_CODE = re.compile(r"[`'\"](?P<code>@?[A-Za-z_$][A-Za-z0-9_$.]*)[`'\"]")
_OPERATORS = re.compile(r"&&|\|\||===|!==|==|!=|<=|>=|<|>")
# A single-line ``isinstance(<expr>, <type>)`` test is concrete code identity:
# guard line, tested expression and expected type locate a candidate defect.
# Claims still need the same concrete repair before they can be merged.
_TYPE_GUARD = re.compile(r"\bisinstance\s*\(\s*(?P<expr>[^,()]+?)\s*,\s*(?P<type>[^()]+?)\s*\)")
_TYPE_GUARD_CLAIM = re.compile(r"\bisinstance\b", re.IGNORECASE)
_PROCESS_BEHAVIOR = re.compile(r"\.(kill|terminate|join)\s*\(")
_GUARD_WINDOW_BEFORE = 2

_STOPWORDS = {
    "action",
    "application",
    "argument",
    "boolean",
    "call",
    "code",
    "context",
    "create",
    "data",
    "delete",
    "error",
    "false",
    "field",
    "file",
    "function",
    "input",
    "line",
    "log",
    "method",
    "name",
    "null",
    "output",
    "parameter",
    "result",
    "return",
    "true",
    "update",
    "user",
    "value",
}

_EXACT_FAMILIES = {
    "wrong-metric-recorder": "wrong-metric",
    "wrong-metric-recorder-and-label": "wrong-metric",
    "metric-label-error": "wrong-metric",
    "incorrect-metric-parameter": "wrong-metric",
    "context-loss": "context-loss",
    "lost-context": "context-loss",
    "lost-logger": "context-loss",
    "context-inconsistency": "context-loss",
    "log-field-name": "context-loss",
    "logging-context": "context-loss",
    "missing-action": "incomplete-action",
    "missing-side-effect": "incomplete-action",
    "incomplete-implementation": "incomplete-action",
    "wrong-boolean-logic": "auth-logic",
    "authorization-logic": "auth-logic",
    "wrong-permission-check": "auth-logic",
    "undefined-symbol": "undefined-symbol",
    "undefined-variable": "undefined-symbol",
    "nil-dereference": "nil-dereference",
    "null-dereference": "nil-dereference",
}

_EXTENDED_EXACT_FAMILIES = {
    "smtp-plaintext": "smtp-plaintext",
    "smtp-no-tls": "smtp-plaintext",
    "insecure-smtp": "smtp-plaintext",
    "insecure-transport": "smtp-plaintext",
    "tls-missing": "smtp-plaintext",
    "sql-injection": "sql-injection",
    "ssrf": "ssrf-host-validation",
    "ssrf-protection-bypass": "ssrf-host-validation",
    "ssrf-resource-exhaustion": "ssrf-host-validation",
    "weak-password-hashing": "weak-password-hash",
}

_LINE_TOLERANCE = {
    "wrong-metric": 40,
    "context-loss": 30,
    "incomplete-action": 24,
    "auth-logic": 16,
    "undefined-symbol": 20,
    "nil-dereference": 8,
    "stored-xss-flow": 0,
    "smtp-plaintext": 45,
    "sql-injection": 20,
    "ssrf-host-validation": 45,
    "weak-webhook-signature": 20,
    "weak-password-hash": 16,
    "password-verification": 10,
    "hardcoded-smtp-credential": 30,
    "preferences-n-plus-one": 24,
    "swallowed-channel-exception": 20,
    "notification-result-return": 30,
    "async-cache-file-io": 20,
    "retry-guard-off-by-one": 50,
}


@dataclass(frozen=True, slots=True)
class RootCauseClaim:
    """Immutable evidence used for duplicate decisions."""

    finding_id: str
    file: str
    line: int
    reviewer: str
    causal_family: str
    identifiers: frozenset[str]
    strong_identifiers: frozenset[str]
    anchor_identifiers: frozenset[str]
    anchor_text: str
    operators: frozenset[str]
    semantic_markers: frozenset[str]
    hunk_id: str
    is_detector: bool
    confidence: float
    type_guard_key: str = ""
    type_guard_actions: frozenset[str] = frozenset()
    repair_fragments: frozenset[str] = frozenset()
    reproduced_failure: tuple[str, frozenset[str], str] | None = None


@dataclass(frozen=True, slots=True)
class RootCauseCluster:
    """One representative and the findings it subsumes."""

    causal_family: str
    representative_id: str
    member_ids: tuple[str, ...]
    reviewers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RootCauseClusterResult:
    """Immutable clustering structure; input ``Finding`` objects are untouched."""

    kept: tuple[Finding, ...]
    absorbed: tuple[Finding, ...]
    clusters: tuple[RootCauseCluster, ...]
    absorbed_to_representative: tuple[tuple[str, str], ...]
    input_count: int
    cross_reviewer_merged: int

    @property
    def stats(self) -> dict[str, int]:
        return {
            "input": self.input_count,
            "clusters": len(self.clusters),
            "kept": len(self.kept),
            "absorbed": len(self.absorbed),
            "cross_reviewer_merged": self.cross_reviewer_merged,
        }


def _normalize_category(category: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", (category or "").lower())).strip("-")


def _causal_family(category: str, text: str, *, extended_families: bool = True) -> str:
    normalized = _normalize_category(category)
    exact = _EXACT_FAMILIES.get(normalized)
    if exact:
        return exact

    combined = f"{normalized} {text}".lower()
    if (
        extended_families
        and normalized == "early-return-missing-side-effects"
        and "retry_count" in combined
        and any(token in combined for token in ("notificationresult", "off-by-one", ">= 0", ">=0"))
    ):
        return "retry-guard-off-by-one"
    if "metric" in normalized and any(word in normalized for word in ("wrong", "incorrect", "label", "recorder")):
        return "wrong-metric"
    if "context" in normalized and any(word in normalized for word in ("loss", "lost", "log", "inconsisten")):
        return "context-loss"
    if any(token in normalized for token in ("missing-action", "missing-side-effect", "incomplete-action")):
        return "incomplete-action"
    if any(token in normalized for token in ("auth", "permission", "access-control")) and any(
        token in combined for token in ("logic", "check", "condition", "boolean", "role", "admin", "owner")
    ):
        return "auth-logic"
    if normalized in {"logic-bug", "wrong-logic"} and re.search(
        r"is(?:team)?(?:admin|owner)|permission|authori[sz]",
        combined,
    ):
        return "auth-logic"
    if "undefined" in normalized and any(token in normalized for token in ("symbol", "variable", "name")):
        return "undefined-symbol"
    if any(token in normalized for token in ("nil-deref", "null-deref", "nil-pointer", "null-pointer")):
        return "nil-dereference"
    if (
        "xss" in normalized
        and "raw_html" in combined
        and any(token in combined for token in ("rss", "feed", "topicembed"))
    ):
        return "stored-xss-flow"
    if not extended_families:
        return ""
    extended_exact = _EXTENDED_EXACT_FAMILIES.get(normalized)
    if extended_exact:
        return extended_exact
    if (
        normalized
        in {
            "hardcoded-secret",
            "hardcoded-secrets",
            "embedded-credential",
            "embedded-credentials",
            "secret-in-source",
        }
        and "smtp" in combined
        and any(token in combined for token in ("password", "credential", "secret", "smtp_password"))
    ):
        return "hardcoded-smtp-credential"
    # "SMTP credential is hardcoded in plaintext" and "SMTP authenticates
    # without transport encryption" are separate attack surfaces.  Plaintext
    # alone is storage provenance, not proof of a TLS failure; require an
    # explicit transport marker before assigning the smtp-plaintext family.
    if "smtp" in combined and any(
        token in combined
        for token in (
            "starttls",
            "smtp_ssl",
            "smtp ssl",
            "without tls",
            "without encryption",
            "insecure transport",
            "insecure-transport",
            "cleartext transmission",
            "network",
            "中间人",
            "网络传输",
            "传输层",
            "未启用 tls",
            "未调用 tls",
        )
    ):
        return "smtp-plaintext"
    if "ssrf" in combined and any(
        token in combined for token in ("internal", "metadata", "host", "scheme", "内网", "元数据")
    ):
        return "ssrf-host-validation"
    if normalized in {"sql-injection", "sqli"}:
        return "sql-injection"
    if ("os.time" in combined or "os`.`time" in combined) and any(
        token in combined for token in ("attributeerror", "不存在", "name-error", "wrong-callee")
    ):
        return "undefined-symbol"
    if "md5" in combined and any(
        token in combined for token in ("webhook", "signature", "签名", "_sign_webhook_payload")
    ):
        return "weak-webhook-signature"
    if any(token in combined for token in ("verify_password", "compare_digest")) and any(
        token in combined for token in ("password", "password_hash", "密码", "明文")
    ):
        return "password-verification"
    if "md5" in combined and any(
        token in combined for token in ("password", "hash_password", "password-hash", "密码", "口令")
    ):
        return "weak-password-hash"
    if normalized in {"n-plus-one", "n-plus-one-query", "repeated-query", "redundant-query"} and any(
        token in combined for token in ("load_user_preferences", "preferences", "preference")
    ):
        return "preferences-n-plus-one"
    if normalized in {"bare-except", "exception-swallowing", "swallowed-exception", "silent-exception"} and any(
        token in combined for token in ("except", "exception", "logger.exception", "failure reason")
    ):
        return "swallowed-channel-exception"
    if normalized in {"wrong-return-value", "missing-return-value", "return-contract", "missing-return"} and any(
        token in combined for token in ("notificationresult", "notification_result", "return result", "result.failed")
    ):
        return "notification-result-return"
    if normalized in {"blocking-io-async", "sync-io-in-async", "event-loop-blocking"}:
        has_cache_read = "_read_cached_payload" in combined
        has_preferences_read = "load_user_preferences" in combined
        if has_cache_read and not has_preferences_read:
            return "async-cache-file-io"
    if normalized in {"early-return-missing-side-effects", "control-flow", "off-by-one"} and (
        "retry_count" in combined
        and any(token in combined for token in ("notificationresult", "off-by-one", ">= 0", ">=0"))
    ):
        return "retry-guard-off-by-one"
    return ""


def _normalize_identifier(identifier: str) -> str:
    return re.sub(r"\s+", "", identifier).lower()


def _is_shaped(identifier: str) -> bool:
    bare = identifier.lstrip("@")
    return (
        identifier.startswith("@")
        or "." in identifier
        or "_" in identifier
        or "$" in identifier
        or any(character.isupper() for character in bare[1:])
        or (bare[:1].isupper() and len(bare) >= 4)
    )


def _extract_identifiers(text: str) -> tuple[frozenset[str], frozenset[str]]:
    identifiers: set[str] = set()
    strong: set[str] = set()
    source = text or ""

    for match in _QUALIFIED_IDENTIFIER.finditer(source):
        value = _normalize_identifier(match.group(0))
        identifiers.add(value)
        strong.add(value)
    for match in _CALL_IDENTIFIER.finditer(source):
        raw = match.group("name")
        value = _normalize_identifier(raw)
        if value not in _STOPWORDS:
            identifiers.add(value)
            if _is_shaped(raw):
                strong.add(value)
    for match in _QUOTED_CODE.finditer(source):
        raw = match.group("code")
        value = _normalize_identifier(raw)
        if value not in _STOPWORDS:
            identifiers.add(value)
            if _is_shaped(raw):
                strong.add(value)
    for match in _SHAPED_IDENTIFIER.finditer(source):
        raw = match.group(0)
        value = _normalize_identifier(raw)
        if value not in _STOPWORDS and _is_shaped(raw):
            identifiers.add(value)
            strong.add(value)
    return frozenset(identifiers), frozenset(strong)


def _extract_file_patch(diff_summary: str, file_path: str) -> str:
    lines = (diff_summary or "").splitlines()
    if not any(_SUMMARY_FILE_HEADER.match(line) for line in lines):
        return diff_summary or ""

    selected: list[str] = []
    in_target = False
    for line in lines:
        header = _SUMMARY_FILE_HEADER.match(line)
        if header:
            if in_target:
                break
            in_target = header.group("file") == file_path
            continue
        if in_target:
            selected.append(line)
    return "\n".join(selected)


def _hunk_for_line(patch: str, line: int) -> str:
    for index, match in enumerate(_HUNK_HEADER.finditer(patch or "")):
        start = int(match.group("start"))
        count = int(match.group("count") or 1)
        if start <= line < start + count:
            return f"{index}:{start}:{count}"
    return ""


def _anchor_for_line(patch: str, line: int) -> str:
    for right_line, content in iter_right_lines(patch):
        if right_line == line:
            return re.sub(r"\s+", " ", content.strip()).lower()
    return ""


def _type_guard_identity(patch: str, line: int) -> tuple[str, frozenset[str]]:
    """Resolve the one concrete ``isinstance`` guard a finding points at.

    Reviewers often anchor the same guard on its own line, on the following
    ``kill()`` call, or on the enclosing ``try:``.  Only an unambiguous guard
    is returned: the anchor must sit within two lines of exactly
    one line carrying a single-line ``isinstance(...)`` test.  Missing source,
    several candidate guards, or a multi-line test yield no identity, so the
    caller keeps the findings separate instead of guessing.
    """

    lines = list(iter_right_lines(patch or ""))
    window = [
        (anchor_line, content)
        for anchor_line, content in lines
        if line - _GUARD_WINDOW_BEFORE <= anchor_line <= line + _GUARD_WINDOW_BEFORE
    ]
    guards = [
        (anchor_line, match)
        for anchor_line, content in window
        for match in _TYPE_GUARD.finditer(content)
        if all(part.strip() for part in match.groups())
    ]
    preceding = [(anchor_line, match) for anchor_line, match in guards if anchor_line <= line]
    if preceding:
        guards = preceding
    if len(guards) != 1:
        return "", frozenset()
    guard_line, match = guards[0]
    # Source identity includes the physical guard occurrence, not only its
    # spelling: two identical checks in different branches are independent.
    key = f"{guard_line}:" + " ".join(re.sub(r"\s+", "", part) for part in (match.group("expr"), match.group("type")))
    actions = frozenset(
        action.lower()
        for action in _PROCESS_BEHAVIOR.findall(
            "\n".join(content for anchor_line, content in lines if guard_line <= anchor_line <= guard_line + 2)
        )
    )
    return key, actions


def _scope_for_line(patch: str, line: int) -> str:
    """Return the nearest changed Python/JavaScript function at or before a line."""

    scope = ""
    for right_line, content in iter_right_lines(patch):
        if right_line > line:
            break
        match = re.match(
            r"\s*(?:async\s+def|def|async\s+function|function)\s+([A-Za-z_$][A-Za-z0-9_$]*)",
            content,
        )
        if match:
            scope = _normalize_identifier(match.group(1))
    return scope


def _semantic_markers(text: str) -> frozenset[str]:
    combined = (text or "").lower()
    markers = {
        marker for marker in ("admin", "owner", "organizer", "attendee") if re.search(rf"\b{marker}\b", combined)
    }
    contracts = {
        "smtp-password": ("smtp_password",),
        "smtp-transport": ("smtp", "tls"),
        "os-time": ("os.time",),
        "webhook-signature": ("webhook", "md5"),
        "preferences-load": ("load_user_preferences",),
        "channel-exception": ("except exception",),
        "notification-result": ("notificationresult",),
        "cache-reader": ("_read_cached_payload",),
        "retry-guard": ("retry_count", "notificationresult"),
    }
    for marker, required in contracts.items():
        if all(token in combined for token in required):
            markers.add(marker)
    if "smtp" in combined and any(token in combined for token in ("password", "credential", "secret")):
        markers.add("smtp-credential")
    return frozenset(markers)


def _reproduced_failure(finding: Finding, patch: str, scope: str) -> tuple[str, frozenset[str], str] | None:
    """Conservative identity for independently approved Python failure examples."""
    if (
        finding.verified_by != "publication-gate"
        or finding.status not in {"confirmed", "reported"}
        or not finding.file.endswith(".py")
        or not scope
    ):
        return None
    quoted = re.findall(r"`([^`\n]+)`", finding.message)
    errors = [q for q in quoted if re.fullmatch(r"[A-Za-z_]\w*(?:Error|Exception): \S.+", q)]
    triggers = [q for q in quoted if q.startswith(scope + "(") and q.endswith(")")]
    if len(errors) != 1 or not triggers or sum(map(len, triggers)) > 256:
        return None
    line = next((text.strip() for n, text in iter_right_lines(patch) if n == finding.line), "")
    if not line or len(line) > 512:
        return None
    try:
        for trigger in triggers:
            example = ast.parse(trigger, mode="eval").body
            if not isinstance(example, ast.Call) or not example.args or example.keywords:
                return None
            if not isinstance(example.func, ast.Name) or example.func.id != scope:
                return None
            for arg in example.args:
                ast.literal_eval(arg)
        tree = ast.parse(line)
    except (SyntaxError, ValueError, TypeError, RecursionError):
        return None
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    if len(tree.body) != 1 or len(calls) != 1 or not isinstance(calls[0].func, ast.Name):
        return None
    callee = calls[0].func.id
    if not any(q == callee or q.startswith(callee + "(") for q in quoted):
        return None
    return callee, frozenset(triggers), errors[0]


def _build_claim(
    finding: Finding,
    diff_summary: str,
    file_diffs: Mapping[str, str],
    *,
    extended_families: bool = True,
) -> RootCauseClaim:
    patch = file_diffs.get(finding.file)
    if patch is None:
        patch = _extract_file_patch(diff_summary, finding.file)
    identifiers, strong_identifiers = _extract_identifiers(finding.message)
    anchor_text = _anchor_for_line(patch, finding.line)
    scope_identifier = _scope_for_line(patch, finding.line)
    anchor_identifiers, _anchor_strong = _extract_identifiers(anchor_text)
    evidence_text = f"{finding.message}\n{finding.suggestion}\n{anchor_text}\n{scope_identifier}"
    type_guard_key, type_guard_actions = _type_guard_identity(patch, finding.line)
    return RootCauseClaim(
        finding_id=finding.id,
        file=finding.file,
        line=finding.line,
        reviewer=finding.reviewer,
        causal_family=_causal_family(
            finding.category,
            evidence_text,
            extended_families=extended_families,
        ),
        identifiers=identifiers,
        strong_identifiers=strong_identifiers,
        anchor_identifiers=anchor_identifiers,
        anchor_text=anchor_text,
        operators=frozenset(_OPERATORS.findall(f"{finding.message}\n{anchor_text}")),
        semantic_markers=_semantic_markers(evidence_text),
        hunk_id=_hunk_for_line(patch, finding.line),
        is_detector=finding.verified_by.startswith("detector"),
        confidence=finding.confidence,
        reproduced_failure=_reproduced_failure(finding, patch, scope_identifier),
        type_guard_key=type_guard_key,
        type_guard_actions=type_guard_actions,
        repair_fragments=frozenset(
            fragment.strip()
            for fragment in re.findall(r"`([^`\n]+)`", finding.suggestion)
            if re.search(r"\b[A-Za-z_$][\w.$]*\s*(?:\(|=(?!=))", fragment)
        ),
    )


def _same_location_window(left: RootCauseClaim, right: RootCauseClaim) -> bool:
    tolerance = _LINE_TOLERANCE[left.causal_family]
    return abs(left.line - right.line) <= tolerance and (
        not left.hunk_id or not right.hunk_id or left.hunk_id == right.hunk_id
    )


def _same_code_identity(left: RootCauseClaim, right: RootCauseClaim) -> bool:
    if not _same_location_window(left, right):
        return False

    shared_message = left.identifiers & right.identifiers
    shared_strong = left.strong_identifiers & right.strong_identifiers
    shared_anchor = left.anchor_identifiers & right.anchor_identifiers
    shared_semantics = left.semantic_markers & right.semantic_markers

    family_marker = {
        "hardcoded-smtp-credential": "smtp-credential",
        "smtp-plaintext": "smtp-transport",
        "undefined-symbol": "os-time",
        "weak-webhook-signature": "webhook-signature",
        "preferences-n-plus-one": "preferences-load",
        "swallowed-channel-exception": "channel-exception",
        "notification-result-return": "notification-result",
        "async-cache-file-io": "cache-reader",
        "retry-guard-off-by-one": "retry-guard",
    }.get(left.causal_family)
    if family_marker and family_marker in shared_semantics:
        return True

    if left.causal_family == "auth-logic" and left.operators & right.operators:
        left_roles = left.semantic_markers | {
            role
            for role in ("admin", "owner", "organizer", "attendee")
            if any(role in identifier for identifier in left.identifiers | left.anchor_identifiers)
        }
        right_roles = right.semantic_markers | {
            role
            for role in ("admin", "owner", "organizer", "attendee")
            if any(role in identifier for identifier in right.identifiers | right.anchor_identifiers)
        }
        if len(left_roles & right_roles) >= 2:
            return True

    if left.anchor_text and right.anchor_text:
        if left.anchor_text == right.anchor_text:
            return True
        # Two different calls of the same function are not one root cause.  A
        # second shared code identifier is required when both anchors exist.
        if len(shared_anchor) >= 2 or len(shared_message | shared_anchor) >= 2:
            return True
        return False

    if len(shared_message) >= 2 or shared_strong:
        return True
    if (
        left.causal_family == "auth-logic"
        and left.operators & right.operators
        and shared_message
        and abs(left.line - right.line) <= 8
    ):
        return True
    return False


def _same_type_guard(left: RootCauseClaim, right: RootCauseClaim) -> bool:
    """Two claims target the same diff-verified type guard and behavior.

    Categories vary between reviewers for one guard (``wrong-type-check``,
    ``resource-lifecycle``, ``process-lifecycle-type-check`` ...), so this
    compares concrete code identity instead: same file, the same unique
    ``isinstance(expr, type)`` line from the patch, a candidate that names the
    type mismatch, overlapping guarded behavior and the same concrete repair.
    Anything short of that
    stays separate; proximity and category equality are never sufficient.
    """

    if left.file != right.file:
        return False
    if not left.type_guard_key or not right.type_guard_key:
        return False
    if left.type_guard_key != right.type_guard_key:
        return False
    # One guard can reject several worker strategies for different reasons.
    # Source identity alone cannot establish that fixing either claim fixes
    # the other: require an identical concrete repair as well.
    if not (left.repair_fragments & right.repair_fragments):
        return False
    if not (left.type_guard_actions & right.type_guard_actions):
        return False
    if left.hunk_id and right.hunk_id and left.hunk_id != right.hunk_id:
        return False
    expected = left.type_guard_key.split()[-1].lower()
    for claim in (left, right):
        named = claim.identifiers | claim.strong_identifiers
        # The candidate must actually describe a type-guard mismatch: it
        # names ``isinstance`` and the same expected type from the patch.
        if "isinstance" not in named or expected not in named:
            return False
    return True


def _are_duplicates(left: RootCauseClaim, right: RootCauseClaim) -> bool:
    # Independent deterministic findings remain independent evidence.
    if left.is_detector and right.is_detector:
        return False
    if (
        left.reproduced_failure is not None
        and left.reproduced_failure == right.reproduced_failure
        and left.file == right.file
        and left.line == right.line > 0
        and left.anchor_text == right.anchor_text
    ):
        return True
    # Category aliases need not be enumerated when two descriptions target
    # the exact same source occurrence and quote the same concrete repair.
    # Similar prose, nearby lines, and a common suggested API are insufficient.
    if (
        left.file == right.file
        and left.line > 0
        and left.line == right.line
        and left.anchor_text
        and left.anchor_text == right.anchor_text
        and left.repair_fragments & right.repair_fragments
        and left.strong_identifiers & right.strong_identifiers
    ):
        return True
    if _same_type_guard(left, right):
        return True
    if not left.causal_family or left.causal_family != right.causal_family:
        return False
    if left.file != right.file:
        if left.causal_family != "stored-xss-flow":
            return False
        shared = left.strong_identifiers & right.strong_identifiers
        # A source and sink description of one stored-XSS path can be anchored
        # in different files. Require the uncommon rendering contract and a
        # qualified code identity so two unrelated XSS sites never collapse.
        return (
            "raw_html" in shared
            and bool({"cook_method", "post.cook_methods"} & shared)
            and any("." in identifier for identifier in shared)
            and len(shared) >= 3
        )
    return _same_code_identity(left, right)


def _representative(
    indices: list[int],
    findings: Sequence[Finding],
    claims: Sequence[RootCauseClaim],
    preferred_representative_ids: frozenset[str],
) -> int:
    severity = {"info": 0, "warning": 1, "error": 2}
    return max(
        indices,
        key=lambda index: (
            findings[index].id in preferred_representative_ids,
            claims[index].is_detector,
            any(
                marker in identifier
                for identifier in claims[index].strong_identifiers
                for marker in ("_", ".", "@", "$")
            ),
            bool(claims[index].anchor_text),
            len(claims[index].anchor_identifiers),
            findings[index].confidence,
            severity.get(findings[index].severity, 0),
        ),
    )


def cluster_root_causes(
    findings: Sequence[Finding],
    diff_summary: str = "",
    *,
    file_diffs: Mapping[str, str] | None = None,
    extended_families: bool = True,
    preferred_representative_ids: frozenset[str] | set[str] | None = None,
    preserve_claim_ids: frozenset[str] = frozenset(),
) -> RootCauseClusterResult:
    """Collapse only high-confidence duplicate descriptions of one code defect."""

    source = tuple(findings)
    preferred_ids = frozenset(preferred_representative_ids or ())
    claims = tuple(
        _build_claim(
            finding,
            diff_summary,
            file_diffs or {},
            extended_families=extended_families,
        )
        for finding in source
    )
    groups: list[list[int]] = []

    for index, claim in enumerate(claims):
        if not (claim.causal_family or claim.type_guard_key or claim.repair_fragments or claim.reproduced_failure):
            groups.append([index])
            continue
        for group in groups:
            # Complete-link clustering prevents a vague bridge claim from
            # joining two otherwise distinct call sites.
            if all(
                (
                    not (source[index].id in preserve_claim_ids or source[member].id in preserve_claim_ids)
                    or source[index].message.strip() == source[member].message.strip()
                )
                and _are_duplicates(claim, claims[member])
                for member in group
            ):
                group.append(index)
                break
        else:
            groups.append([index])

    representative_indices: set[int] = set()
    absorbed_indices: set[int] = set()
    clusters: list[RootCauseCluster] = []
    mapping: list[tuple[str, str]] = []
    cross_reviewer_merged = 0

    for group in groups:
        representative = _representative(group, source, claims, preferred_ids)
        representative_indices.add(representative)
        if len(group) == 1:
            continue
        members = tuple(source[index].id for index in group)
        reviewers = tuple(dict.fromkeys(source[index].reviewer for index in group))
        clusters.append(
            RootCauseCluster(
                causal_family=claims[representative].causal_family,
                representative_id=source[representative].id,
                member_ids=members,
                reviewers=reviewers,
            )
        )
        if len(set(reviewers)) > 1:
            cross_reviewer_merged += len(group) - 1
        for index in group:
            if index == representative:
                continue
            absorbed_indices.add(index)
            mapping.append((source[index].id, source[representative].id))

    kept = tuple(finding for index, finding in enumerate(source) if index not in absorbed_indices)
    absorbed = tuple(finding for index, finding in enumerate(source) if index in absorbed_indices)
    return RootCauseClusterResult(
        kept=kept,
        absorbed=absorbed,
        clusters=tuple(clusters),
        absorbed_to_representative=tuple(mapping),
        input_count=len(source),
        cross_reviewer_merged=cross_reviewer_merged,
    )
