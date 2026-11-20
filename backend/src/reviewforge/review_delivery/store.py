from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from difflib import SequenceMatcher
from itertools import zip_longest
from pathlib import Path
from typing import Any

from reviewforge.tools.workspace import _normalise_repo_path

from .contracts import (
    CORRECTION_VERDICTS,
    PUBLIC_TEXT_CONTRACTS,
    REVISION_REQUEST_FIELDS,
    REVISION_SESSION_PREFIX,
    Binding,
    FindingRevisionConflictError,
    delivery_kernel_digest,
    render_public_text,
)
from .decision_reason import DECISION_REASON_CHECK, operative_fields
from .editorial import (
    EditorialCheck,
    EditorialCheckRequiredError,
    EditorialTextWithheldError,
    EditorialUnitsUnresolvedError,
)
from .evidence import manifest_digest, validate_absence
from .shared_inferences import (
    BINDING_GAP,
    SHARED_INFERENCE_CHECK,
    SHARED_INFERENCE_PARAGRAPH,
    derive_change_reviews,
    inference_evidence_envelope,
    inference_text,
    inference_uses,
    materialize_inference_citations,
    validate_inferences,
)

_SENTENCE_BREAK = re.compile(r"(?<=[.!?])(?=[ \t]+\S)|(?<=[。！？])(?=[^\s。！？])")
_CODE_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_MAX_DIFF_COMPARISONS = 100_000


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def _nonempty(value: Any, name: str) -> None:
    if not value:
        raise ValueError(f"{name} is required")


def _is_original_material(source: dict[str, Any]) -> bool:
    return source["kind"] == "original" and source["metadata"].get("metadata", {}).get("check_type") != "closed-text-1"


def _is_pinned_original(source: dict[str, Any]) -> bool:
    metadata = source["metadata"]
    return (
        source["snapshot_side"] in {"head", "base"}
        and bool(metadata.get("path"))
        and metadata.get("kind") in {None, "source"}
        and _is_original_material(source)
    )


def _original_material_identity(source: dict[str, Any]) -> str:
    side, metadata = source["snapshot_side"], source["metadata"]
    if side == "external":
        provenance = metadata["provenance"]
        location = [provenance["source_url"], provenance["revision"]]
    else:
        location = [
            _normalise_repo_path(metadata.get("path")),
            metadata.get("revision"),
            metadata.get("start_line"),
            metadata.get("end_line"),
        ]
    return _json([side, *location, source["sha256"]])


def _validate_approval_basis(basis: Any, sources: dict[str, Any]) -> None:
    explanations = ("reachable_trigger", "limiting_case", "compatibility")
    citations = ("trigger_source_ids", "limiting_source_ids")
    if not isinstance(basis, dict) or set(basis) != set(explanations + citations):
        raise ValueError("approval_basis requires the reachable trigger, limiting case, compatibility and citations")
    for key in explanations:
        if not isinstance(basis[key], str) or not basis[key].strip():
            raise ValueError(f"approval_basis.{key} requires a concrete explanation")
    for key in citations:
        refs = basis[key]
        if not isinstance(refs, list) or not refs or any(not isinstance(ref, str) or not ref for ref in refs):
            raise ValueError(f"approval_basis.{key} requires source IDs")
        if not set(refs).issubset(sources):
            raise ValueError(f"approval_basis.{key} must cite evidence in this verdict's source_ids")
    if not any(_is_pinned_original(sources[ref]) for ref in basis["trigger_source_ids"]):
        raise ValueError("approval_basis.trigger_source_ids must include pinned original triggering code")


def _markdown_segments(text: str) -> Iterator[str]:
    fence = ""
    code = []
    for line in text.splitlines(keepends=True):
        marker = _CODE_FENCE.match(line.rstrip("\r\n"))
        if fence:
            code.append(line)
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                yield "".join(code)
                code.clear()
                fence = ""
        elif marker:
            fence = marker[1]
            code.append(line)
        else:
            yield from _SENTENCE_BREAK.split(line)
    if code:
        yield "".join(code)


def _public_text_units(text: str) -> list[str]:
    """Preserve exact text and attach layout-only separators to their neighboring segment."""
    units = []
    layout = []
    for part in _markdown_segments(text):
        if not part.strip():
            layout.append(part)
            continue
        if layout:
            whitespace = "".join(layout)
            if units:
                units[-1] += whitespace
            else:
                part = whitespace + part
            layout.clear()
        units.append(part)
    if layout:
        if units:
            units[-1] += "".join(layout)
        else:
            units.append("".join(layout))
    return units


def _named_text_units(text: str, prefix: str) -> list[dict[str, str]]:
    return [{"unit_id": f"{prefix}:{index}", "text": unit} for index, unit in enumerate(_public_text_units(text), 1)]


def _equal_edges(before: Sequence[str], after: Sequence[str]) -> tuple[int, int]:
    prefix = suffix = 0
    length = min(len(before), len(after))
    while prefix < length and before[prefix] == after[prefix]:
        prefix += 1
    while suffix < length - prefix and before[-suffix - 1] == after[-suffix - 1]:
        suffix += 1
    return prefix, suffix


def _changed_text_units(prior: list[str], proposed: list[str]) -> Iterator[tuple[str, str]]:
    start, suffix = _equal_edges(prior, proposed)
    before = prior[start : len(prior) - suffix]
    after = proposed[start : len(proposed) - suffix]
    if len(before) * len(after) > _MAX_DIFF_COMPARISONS:
        # Pair the remaining exact units in order when finding interior anchors would be expensive.
        yield from ((old, new) for old, new in zip_longest(before, after, fillvalue="") if old != new)
        return
    matcher = SequenceMatcher(None, before, after, autojunk=False)
    for operation, i, j, a, b in matcher.get_opcodes():
        if operation != "equal":
            yield from zip_longest(before[i:j], after[a:b], fillvalue="")


def _wording_change(before: str, after: str) -> dict[str, str] | None:
    left, right = before.rstrip(), after.rstrip()
    if not left or not right or left == right:
        return None
    prefix, suffix = _equal_edges(left, right)
    if prefix or suffix:
        return {"before": left[prefix : len(left) - suffix], "after": right[prefix : len(right) - suffix]}
    return None


def _public_text_changes(text: str, comparisons: dict[str, dict[str, Any] | None]) -> list[dict[str, Any]]:
    proposed = _public_text_units(text)
    changes = []
    seen = {text}
    for name, comparison in comparisons.items():
        if comparison is None or comparison["text"] in seen:
            continue
        seen.add(comparison["text"])
        prior = _public_text_units(comparison["text"])
        for index, (before, after) in enumerate(_changed_text_units(prior, proposed), 1):
            change: dict[str, Any] = {"id": f"{name}:{index}", "against": name, "before": before, "after": after}
            wording = _wording_change(before, after)
            if wording is not None:
                change["wording"] = wording
            changes.append(change)
    return changes


def _validate_amendment_citations(review: dict[str, Any], sources: dict[str, Any]) -> None:
    reason, refs = review["reason"], review["source_ids"]
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("amendment review requires a concrete reason")
    if not isinstance(refs, list) or not refs or any(not isinstance(ref, str) or ref not in sources for ref in refs):
        raise ValueError("amendment review must cite delivered evidence in this verdict's source_ids")
    if not any(_is_original_material(sources[ref]) for ref in refs):
        raise ValueError("amendment review must cite original evidence")


def _validate_amendment_verdict(
    verdict: str,
    context: dict[str, Any],
    proposed_text: str,
    change_reviews: list[dict[str, Any]] | None,
    prior_review: dict[str, Any] | None,
    sources: dict[str, Any],
) -> None:
    baseline = context["approved_baseline"]
    fields = {"verdict_id", "disposition", "reason", "source_ids"}
    if verdict == "accept":
        expected = {change["id"] for change in context["changes"]}
        reviews = [] if change_reviews is None else change_reviews
        if not isinstance(reviews, list) or any(
            not isinstance(review, dict)
            or set(review) != {"change_id", "reason", "source_ids"}
            or not isinstance(review["change_id"], str)
            for review in reviews
        ):
            raise ValueError("change_reviews requires change IDs, reasons and delivered sources")
        reviewed = {review["change_id"] for review in reviews}
        if reviewed != expected or len(reviews) != len(expected):
            raise ValueError("amended approval requires exactly one review for every frozen text change")
        for review in reviews:
            _validate_amendment_citations(review, sources)
        if baseline and proposed_text != baseline["text"]:
            if (
                not isinstance(prior_review, dict)
                or set(prior_review) != fields | {"affected_text"}
                or prior_review["verdict_id"] != baseline["verdict_id"]
                or prior_review["disposition"] != "replace"
            ):
                raise ValueError("changing the frozen prior approval requires an independent replace disposition")
            affected = prior_review["affected_text"]
            if not isinstance(affected, str) or not affected.strip() or affected not in baseline["text"]:
                raise ValueError("replacement requires an exact excerpt of the frozen prior approval")
            _validate_amendment_citations(prior_review, sources)
        elif prior_review is not None:
            raise ValueError("replace is only accepted when changing the frozen prior approval")
        return
    if change_reviews is not None:
        raise ValueError("change_reviews is only accepted when approving public text")
    if baseline is None:
        if prior_review is not None:
            raise ValueError("there is no prior approval to retain or invalidate")
        return
    if not isinstance(prior_review, dict) or prior_review.get("verdict_id") != baseline["verdict_id"]:
        raise ValueError("a withheld amendment must decide the frozen prior approval")
    disposition = prior_review.get("disposition")
    if disposition == "invalidate" and set(prior_review) == fields | {"affected_text"}:
        affected = prior_review["affected_text"]
        if not isinstance(affected, str) or not affected.strip() or affected not in baseline["text"]:
            raise ValueError("invalidation requires an exact excerpt of the frozen prior approval")
    elif disposition == "retain" and set(prior_review) == fields:
        if proposed_text == baseline["text"]:
            raise ValueError("retention requires a prior approval with different public text")
    else:
        raise ValueError("prior approval requires retain or invalidate, with affected_text only for invalidation")
    _validate_amendment_citations(prior_review, sources)


def _concrete_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _validate_dependency_removal(
    review: dict[str, Any], premise: dict[str, Any], context: dict[str, Any], sources: dict[str, Any], *, shared: bool
) -> None:
    required = {"premise_id", "disposition", "reason", "affected_text"}
    if not shared:
        required.add("unit_reviews")
    if set(review) != required:
        if shared:
            raise ValueError("dependency removal uses affected_text and the shared body_inferences")
        raise ValueError("dependency removal requires affected_text and a review of every candidate text unit")
    prior_text = premise["prior_text"]
    affected = review["affected_text"]
    if not _concrete_text(affected) or affected not in prior_text:
        raise ValueError("dependency removal requires an exact excerpt of the earlier dependent wording")
    units = context["candidate_units"]
    if "".join(unit["text"] for unit in units) == prior_text:
        raise ValueError("unchanged public text requires new original support for its inherited premise")
    if shared:
        return
    unit_reviews = review["unit_reviews"]
    expected = {unit["unit_id"] for unit in units}
    if not isinstance(unit_reviews, list) or any(
        not isinstance(unit, dict)
        or set(unit) != {"unit_id", "disposition", "reason", "source_ids"}
        or not isinstance(unit["unit_id"], str)
        or unit["disposition"] not in ("independent", "conditional")
        or not _concrete_text(unit["reason"])
        for unit in unit_reviews
    ):
        raise ValueError("candidate text units require an independent or conditional assessment with a reason")
    if len(unit_reviews) != len(expected) or {unit["unit_id"] for unit in unit_reviews} != expected:
        raise ValueError("dependency removal requires exactly one review for every frozen candidate text unit")
    for unit in unit_reviews:
        refs = unit["source_ids"]
        if not isinstance(refs, list) or any(
            not isinstance(ref, str) or ref not in sources or not _is_original_material(sources[ref]) for ref in refs
        ):
            raise ValueError("candidate text unit citations must be delivered originals in the verdict's source_ids")
        if unit["disposition"] == "conditional" and not any(_is_pinned_original(sources[ref]) for ref in refs):
            raise ValueError("conditional candidate text units require pinned original source citations")
    if not any(_is_pinned_original(sources[ref]) for unit in unit_reviews for ref in unit["source_ids"]):
        raise ValueError("dependency removal must establish the retained defect using pinned original source citations")


def _validate_inherited_premises(
    reviews: list[dict[str, Any]],
    context: dict[str, Any],
    sources: dict[str, Any],
    novel_proof: Callable[[str, dict[str, Any], bytes], bool],
    *,
    shared: bool = False,
) -> None:
    premises = {item["premise_id"]: item for item in context["inherited_premises"]}
    if not isinstance(reviews, list) or any(
        not isinstance(review, dict) or not isinstance(review.get("premise_id"), str) for review in reviews
    ):
        raise ValueError("premise_reviews requires decisions for the frozen inherited premise IDs")
    if len(reviews) != len(premises) or {review["premise_id"] for review in reviews} != premises.keys():
        raise ValueError("approval requires exactly one review for every frozen inherited premise")
    for review in reviews:
        premise_id = review["premise_id"]
        if not _concrete_text(review.get("reason")):
            raise ValueError("inherited premise review requires a concrete reason")
        disposition = review.get("disposition")
        if disposition == "dependency_removed":
            _validate_dependency_removal(review, premises[premise_id], context, sources, shared=shared)
        elif disposition == "supported":
            if set(review) != {"premise_id", "disposition", "reason", "source_id", "source_excerpt"}:
                raise ValueError("supported premise review requires a source ID and exact proof excerpt")
            source_id, excerpt = review["source_id"], review["source_excerpt"]
            source = sources.get(source_id) if isinstance(source_id, str) else None
            if source is None or not _is_original_material(source):
                raise ValueError(
                    "supported premise requires an original independently delivered and cited in the verdict"
                )
            if not _concrete_text(excerpt) or excerpt.encode() not in source["content"]:
                raise ValueError("supported premise requires an exact excerpt from the cited original")
            if not novel_proof(premise_id, source, excerpt.encode()):
                raise ValueError("supported premise requires materially new evidence beyond the original gap's sources")
        else:
            raise ValueError("inherited premise review requires supported or dependency_removed")


class DeliveryStore:
    """A run-bound durable ledger; navigation, evidence and semantic revisions stay separate."""

    def __init__(self, path: str | Path, binding: Binding, *, _must_exist: bool = False):
        # Detach nested configuration from the caller before freezing its identity.
        binding = Binding(**json.loads(_json(binding.as_dict())))
        self.binding = binding
        for key in (binding.run_id, binding.repo, binding.base_sha, binding.head_sha):
            _nonempty(key, "binding field")
        if binding.pr_number <= 0:
            raise ValueError("invalid PR number")
        if _must_exist:
            self.db = sqlite3.connect(
                Path(path).resolve().as_uri() + "?mode=rw", uri=True, timeout=30, isolation_level=None
            )
        else:
            self.db = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        try:
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys=ON")
            if not _must_exist:
                existing = self.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='binding'"
                ).fetchone()
                if existing:
                    row = self.db.execute("SELECT value FROM binding WHERE id=1").fetchone()
                    if row is not None and row[0] != _json(binding.as_dict()):
                        raise ValueError("run binding mismatch")
                self.db.executescript("""
                CREATE TABLE IF NOT EXISTS binding (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, role TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    payload TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    UNIQUE(session_id,seq));
                CREATE TABLE IF NOT EXISTS sources (id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    snapshot_side TEXT NOT NULL,
                    content BLOB NOT NULL,
                    sha256 TEXT NOT NULL,
                    metadata TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS deliveries (session_id TEXT NOT NULL REFERENCES sessions(id),
                    source_id TEXT NOT NULL REFERENCES sources(id),
                    PRIMARY KEY(session_id,source_id));
                CREATE TABLE IF NOT EXISTS research (id TEXT PRIMARY KEY,
                    question TEXT NOT NULL,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    status TEXT NOT NULL,
                    result TEXT);
                CREATE TABLE IF NOT EXISTS notes (id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL REFERENCES research(id),
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    text TEXT NOT NULL,
                    source_ids TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS challenge_actions (
                    id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    result TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS note_holders (
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    task_id TEXT NOT NULL REFERENCES research(id),
                    last_seq INTEGER NOT NULL,
                    PRIMARY KEY(session_id,task_id));
                CREATE TABLE IF NOT EXISTS findings (id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    claim TEXT NOT NULL,
                    source_ids TEXT NOT NULL,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    state TEXT NOT NULL,
                    duplicate_of TEXT REFERENCES findings(id));
                CREATE TABLE IF NOT EXISTS finding_history (finding_id TEXT NOT NULL REFERENCES findings(id),
                    revision INTEGER NOT NULL,
                    claim TEXT NOT NULL,
                    source_ids TEXT NOT NULL,
                    reason TEXT,
                    PRIMARY KEY(finding_id,revision));
                CREATE TABLE IF NOT EXISTS verifications (id TEXT PRIMARY KEY,
                    finding_id TEXT NOT NULL REFERENCES findings(id),
                    finding_revision INTEGER NOT NULL,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    status TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS verdicts (id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL UNIQUE REFERENCES verifications(id),
                    finding_id TEXT NOT NULL REFERENCES findings(id),
                    finding_revision INTEGER NOT NULL,
                    verdict TEXT NOT NULL,
                    source_ids TEXT NOT NULL,
                    approved_payload TEXT,
                    missing_fact TEXT,
                    attempted TEXT,
                    recovery_condition TEXT,
                    reason TEXT);
                CREATE TABLE IF NOT EXISTS verdict_absence (verdict_id TEXT PRIMARY KEY REFERENCES verdicts(id),
                    premises TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS verification_public_text (
                    task_id TEXT PRIMARY KEY REFERENCES verifications(id), text TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS verdict_public_text (
                    verdict_id TEXT PRIMARY KEY REFERENCES verdicts(id), approved_text TEXT, revision_request TEXT,
                    CHECK((approved_text IS NULL) != (revision_request IS NULL)));
                CREATE TABLE IF NOT EXISTS verdict_approval_basis (
                    verdict_id TEXT PRIMARY KEY REFERENCES verdicts(id), basis TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS recovery_evidence (
                    gap_verdict_id TEXT PRIMARY KEY REFERENCES verdicts(id),
                    verification_id TEXT NOT NULL UNIQUE REFERENCES verifications(id),
                    source_id TEXT NOT NULL UNIQUE REFERENCES sources(id) DEFERRABLE INITIALLY DEFERRED,
                    provenance TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS snapshot_manifests (side TEXT PRIMARY KEY, files TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS delivery_cooldowns (finding_id TEXT PRIMARY KEY REFERENCES findings(id),
                retry_not_before REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS outbox (finding_id TEXT PRIMARY KEY REFERENCES findings(id),
                    finding_revision INTEGER NOT NULL,
                    verdict_id TEXT NOT NULL REFERENCES verdicts(id),
                    approved_payload TEXT NOT NULL,
                    marker TEXT NOT NULL UNIQUE,
                    body TEXT,
                    status TEXT NOT NULL,
                    remote_id INTEGER,
                    last_delivered_body TEXT);
                """)
                if binding.amendment_public_text:
                    self.db.executescript("""
                    CREATE TABLE IF NOT EXISTS verification_amendments (
                        task_id TEXT PRIMARY KEY REFERENCES verifications(id), context TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS verdict_amendments (
                        verdict_id TEXT PRIMARY KEY REFERENCES verdicts(id),
                        change_reviews TEXT, prior_approval_review TEXT);
                    CREATE TABLE IF NOT EXISTS finding_amendment_approvals (
                        finding_id TEXT PRIMARY KEY REFERENCES findings(id),
                        approval_id TEXT REFERENCES verdicts(id),
                        public_approval_id TEXT REFERENCES verdicts(id),
                        receipt_verdict_id TEXT REFERENCES verdicts(id),
                        receipt_status TEXT,
                        correction_id TEXT REFERENCES verdicts(id));
                    """)
                if binding.inherited_premises:
                    self.db.executescript("""
                    CREATE TABLE IF NOT EXISTS verdict_premises (
                        verdict_id TEXT PRIMARY KEY REFERENCES verdicts(id),
                        known_original_ids TEXT,
                        reviews TEXT,
                        CHECK((known_original_ids IS NULL) != (reviews IS NULL)));
                    """)
                if binding.shared_inference_public_text:
                    self.db.executescript("""
                    CREATE TABLE IF NOT EXISTS verdict_inferences (
                        verdict_id TEXT PRIMARY KEY REFERENCES verdicts(id),
                        inferences TEXT, body_inferences TEXT, imported_contract TEXT,
                        CHECK((imported_contract IS NULL AND inferences IS NOT NULL AND body_inferences IS NOT NULL)
                            OR (imported_contract IS NOT NULL AND inferences IS NULL AND body_inferences IS NULL)));
                    """)
                if binding.recovery_proof_public_text:
                    self.db.execute(
                        "CREATE TABLE IF NOT EXISTS verdict_recovery_reviews ("
                        "verdict_id TEXT PRIMARY KEY REFERENCES verdicts(id), review TEXT NOT NULL)"
                    )
                if binding.independent_work:
                    self.db.execute("""
                        CREATE TABLE IF NOT EXISTS editorial_unit_receipts (
                            session_id TEXT NOT NULL REFERENCES sessions(id),
                            unit_id TEXT NOT NULL,
                            invocation TEXT NOT NULL,
                            review TEXT NOT NULL,
                            PRIMARY KEY(session_id, unit_id))
                    """)
            with self._tx():
                value = _json(binding.as_dict())
                row = self.db.execute("SELECT value FROM binding WHERE id=1").fetchone()
                if row is None:
                    if _must_exist:
                        raise ValueError("existing run binding is missing")
                    self.db.execute("INSERT INTO binding VALUES (1,?)", (value,))
                elif row[0] != value:
                    raise ValueError("run binding mismatch")
        except BaseException:
            self.db.close()
            raise

    @classmethod
    def reopen(cls, path: str | Path) -> DeliveryStore:
        """Reopen only an existing run, using its persisted frozen binding."""
        database_path = Path(path)
        if not database_path.is_file():
            raise ValueError("existing delivery database is required")
        uri = database_path.resolve().as_uri() + "?mode=ro"
        try:
            db = sqlite3.connect(uri, uri=True)
            try:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                required = {
                    "binding",
                    "sessions",
                    "turns",
                    "sources",
                    "deliveries",
                    "research",
                    "notes",
                    "note_holders",
                    "challenge_actions",
                    "findings",
                    "finding_history",
                    "verifications",
                    "verdicts",
                    "outbox",
                    "delivery_cooldowns",
                }
                if not required.issubset(tables):
                    raise ValueError("existing delivery database schema is incomplete")
                rows = db.execute("SELECT id,value FROM binding").fetchall()
                if len(rows) != 1 or rows[0][0] != 1:
                    raise ValueError("existing run binding is missing or invalid")
                value = json.loads(rows[0][1])
            finally:
                db.close()
        except (sqlite3.Error, json.JSONDecodeError, TypeError) as exc:
            raise ValueError("existing delivery database binding is invalid") from exc
        keys = {"run_id", "repo", "pr_number", "base_sha", "head_sha", "source_environment", "model_config"}
        if (
            not isinstance(value, dict)
            or set(value) != keys
            or any(
                not isinstance(value.get(key), str) or not value[key]
                for key in ("run_id", "repo", "base_sha", "head_sha")
            )
            or type(value.get("pr_number")) is not int
            or value["pr_number"] <= 0
            or not isinstance(value.get("source_environment"), (dict, str))
            or not isinstance(value.get("model_config"), (dict, str))
        ):
            raise ValueError("existing delivery database binding is invalid")
        binding = Binding(**value)
        if binding.exact_public_text and not {"verification_public_text", "verdict_public_text"}.issubset(tables):
            raise ValueError("existing delivery public-text schema is incomplete")
        if binding.grounded_public_text and "verdict_approval_basis" not in tables:
            raise ValueError("existing delivery approval-basis schema is incomplete")
        if binding.amendment_public_text and not {
            "verification_amendments",
            "verdict_amendments",
            "finding_amendment_approvals",
        }.issubset(tables):
            raise ValueError("existing delivery amendment schema is incomplete")
        if binding.inherited_premises and "verdict_premises" not in tables:
            raise ValueError("existing delivery inherited-premise schema is incomplete")
        if binding.shared_inference_public_text and "verdict_inferences" not in tables:
            raise ValueError("existing delivery shared-inference schema is incomplete")
        if binding.recovery_proof_public_text and "verdict_recovery_reviews" not in tables:
            raise ValueError("existing delivery recovery-review schema is incomplete")
        if binding.independent_work and "editorial_unit_receipts" not in tables:
            raise ValueError("existing delivery editorial-unit schema is incomplete")
        return cls(database_path, binding, _must_exist=True)

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def _tx(self) -> Iterator[None]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.rollback()
            raise
        else:
            self.db.commit()

    def _get(self, table: str, item_id: str) -> dict[str, Any]:
        row = self.db.execute(f"SELECT * FROM {table} WHERE id=?", (item_id,)).fetchone()
        if row is None:
            raise ValueError(f"unknown {table} id: {item_id}")
        return self._decode(row)

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        for key in ("payload", "claim", "source_ids", "metadata", "result", "approved_payload", "attempted"):
            if key in result and result[key] is not None:
                result[key] = json.loads(result[key])
        return result

    def _list(self, table: str) -> list[dict[str, Any]]:
        return [self._decode(row) for row in self.db.execute(f"SELECT * FROM {table} ORDER BY rowid")]

    def create_session(self, role: str, session_id: str | None = None) -> dict[str, Any]:
        _nonempty(role, "role")
        session_id = session_id or _id("S")
        with self._tx():
            row = self.db.execute("SELECT role FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row and row[0] != role:
                raise ValueError("session role mismatch")
            self.db.execute("INSERT OR IGNORE INTO sessions VALUES (?,?)", (session_id, role))
        return self.get_session(session_id)

    def get_session(self, session_id: str) -> dict[str, Any]:
        return self._get("sessions", session_id)

    def list_sessions(self) -> list[dict[str, Any]]:
        return self._list("sessions")

    def append_turn(self, session_id: str, payload: Any, turn_id: str | None = None) -> dict[str, Any]:
        turn_id = turn_id or _id("T")
        encoded = _json(payload)
        with self._tx():
            self.get_session(session_id)
            row = self.db.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone()
            if row:
                if row["session_id"] != session_id or row["payload"] != encoded:
                    raise ValueError("turn id already used")
            else:
                seq = self.db.execute(
                    "SELECT COALESCE(MAX(seq),0)+1 FROM turns WHERE session_id=?", (session_id,)
                ).fetchone()[0]
                self.db.execute("INSERT INTO turns VALUES (?,?,?,?)", (turn_id, session_id, encoded, seq))
        return self._get("turns", turn_id)

    def list_turns(self, session_id: str) -> list[dict[str, Any]]:
        return [
            self._decode(row)
            for row in self.db.execute("SELECT * FROM turns WHERE session_id=? ORDER BY seq", (session_id,))
        ]

    def has_body_graph_signature(self, verification_id: str) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM turns JOIN sessions ON sessions.id = turns.session_id "
                "WHERE sessions.role = 'editorial' "
                "AND json_extract(turns.payload, '$.signed_body_graph_for') = ? LIMIT 1",
                (verification_id,),
            ).fetchone()
            is not None
        )

    def _validate_provenance(self, kind: str, snapshot_side: str, metadata: dict[str, Any], source_id: str) -> None:
        if kind == "machine_check":
            if (
                snapshot_side not in {"base", "head"}
                or metadata.get("kind") != "test"
                or metadata.get("metadata", {}).get("check_type") != "closed-text-1"
                or metadata.get("path") != ""
            ):
                raise ValueError("invalid machine check provenance")
        elif kind != "original":
            return
        raw_metadata = metadata.get("metadata")
        levels = [metadata, raw_metadata] if isinstance(raw_metadata, dict) else [metadata]
        for level in levels:
            if level.get("navigation_only") or level.get("status") in {"navigation", "navigation_only", "unavailable"}:
                raise ValueError("navigation is not original evidence")
        if metadata.get("kind") is not None and metadata["kind"] not in {"source", "documentation", "issue", "test"}:
            raise ValueError("navigation is not original evidence")
        if snapshot_side in {"base", "head"}:
            expected = self.binding.base_sha if snapshot_side == "base" else self.binding.head_sha
            if metadata.get("revision") != expected:
                raise ValueError("source revision does not match binding")
        else:
            environment = self.binding.source_environment
            external = environment.get("external", {}) if isinstance(environment, dict) else {}
            snapshot_id = metadata.get("path")
            provenance = metadata.get("provenance")
            expected = external.get(snapshot_id)
            if isinstance(snapshot_id, str) and snapshot_id.startswith("recovery:"):
                row = self.db.execute(
                    "SELECT provenance FROM recovery_evidence WHERE gap_verdict_id=? AND source_id=?",
                    (snapshot_id.removeprefix("recovery:"), source_id),
                ).fetchone()
                expected = json.loads(row[0]) if row else None
                if metadata.get("revision") != (expected or {}).get("revision"):
                    raise ValueError("recovery source revision does not match its registered version")
            if (
                not snapshot_id
                or expected != provenance
                or not isinstance(provenance, dict)
                or not all(provenance.get(k) for k in ("source_url", "revision", "sha256", "captured_at"))
                or provenance.get("historical_head_time") is not False
            ):
                raise ValueError("external source provenance not frozen in binding")

    def put_source(
        self, kind: str, snapshot_side: str, content: bytes, metadata: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if kind not in {"original", "navigation", "machine_check"} or snapshot_side not in {"base", "head", "external"}:
            raise ValueError("invalid source kind or snapshot side")
        if not isinstance(content, bytes):
            raise ValueError("source content must be bytes")
        digest = hashlib.sha256(content).hexdigest()
        metadata = metadata or {}
        source_id = self._source_identity(kind, snapshot_side, digest, metadata)
        with self._tx():
            self._save_source(source_id, kind, snapshot_side, content, digest, metadata)
        return self.get_source(source_id)

    def _source_identity(self, kind, side, digest, metadata):
        # Content and provenance both participate: identical base/head bytes are distinct sources.
        identity = _json([self.binding.run_id, kind, side, digest, metadata])
        return "SRC-" + hashlib.sha256(identity.encode()).hexdigest()[:24]

    def _save_source(self, source_id, kind, side, content, digest, metadata):
        self._validate_provenance(kind, side, metadata, source_id)
        if kind == "original" and side == "external" and metadata["provenance"]["sha256"] != digest:
            raise ValueError("external content does not match frozen snapshot")
        self.db.execute(
            "INSERT OR IGNORE INTO sources VALUES (?,?,?,?,?,?)",
            (source_id, kind, side, content, digest, _json(metadata)),
        )

    def get_source(self, source_id: str) -> dict[str, Any]:
        source = self._get("sources", source_id)
        self._validate_provenance(source["kind"], source["snapshot_side"], source["metadata"], source_id)
        if (
            source["kind"] == "original"
            and source["snapshot_side"] == "external"
            and source["metadata"]["provenance"]["sha256"] != source["sha256"]
        ):
            raise ValueError("external content does not match frozen snapshot")
        if hashlib.sha256(source["content"]).hexdigest() != source["sha256"]:
            raise ValueError("source hash mismatch")
        computed = self._source_identity(source["kind"], source["snapshot_side"], source["sha256"], source["metadata"])
        if source_id != computed:
            raise ValueError("source provenance mismatch")
        return source

    def list_sources(self) -> list[dict[str, Any]]:
        return [self.get_source(row["id"]) for row in self.db.execute("SELECT id FROM sources ORDER BY rowid")]

    def _accessible_sources(self, session_id: str) -> list[str]:
        """Scope supplements to the finding and the session's current work."""
        recovery = self.db.execute(
            "SELECT earlier.source_id FROM recovery_evidence AS earlier "
            "JOIN verifications AS prior ON earlier.verification_id=prior.id "
            "JOIN verifications AS current ON current.finding_id=prior.finding_id "
            "AND current.finding_revision=prior.finding_revision "
            "JOIN recovery_evidence AS active ON active.verification_id=current.id "
            "WHERE current.session_id=? AND earlier.rowid<=active.rowid ORDER BY earlier.rowid",
            (session_id,),
        )
        ids = [row[0] for row in recovery]
        if self.binding.amendment_public_text:
            amendments = self.db.execute(
                "SELECT r.source_id FROM verifications AS current "
                "JOIN findings AS f ON f.id=current.finding_id AND f.revision=current.finding_revision "
                "JOIN finding_amendment_approvals AS active ON active.finding_id=f.id "
                "JOIN verification_amendments AS a ON a.task_id=current.id "
                "JOIN json_each(a.context,'$.approved_baseline.source_ids') AS cited "
                "JOIN recovery_evidence AS r ON r.source_id=cited.value "
                "JOIN verifications AS origin ON origin.id=r.verification_id AND origin.finding_id=f.id "
                "WHERE current.session_id=? AND current.status='open' "
                "AND active.approval_id=json_extract(a.context,'$.approved_baseline.verdict_id') ORDER BY r.rowid",
                (session_id,),
            )
            ids.extend(row[0] for row in amendments if row[0] not in ids)
        if self.binding.inherited_premises:
            inherited = self.db.execute(
                "SELECT r.source_id FROM verifications AS current "
                "JOIN findings AS f ON f.id=current.finding_id AND f.revision=current.finding_revision "
                "JOIN verification_amendments AS a ON a.task_id=current.id "
                "JOIN verifications AS origin ON origin.finding_id=current.finding_id AND origin.rowid<current.rowid "
                "JOIN recovery_evidence AS r ON r.verification_id=origin.id "
                "WHERE current.session_id=? AND current.status='open' "
                "AND json_array_length(a.context,'$.inherited_premises')>0 ORDER BY r.rowid",
                (session_id,),
            )
            ids.extend(row[0] for row in inherited if row[0] not in ids)
        if self.binding.independent_work:
            ids.extend(source_id for source_id in self._workflow_supplements(session_id) if source_id not in ids)
        return ids

    def _workflow_supplements(self, session_id: str) -> list[str]:
        if session_id.startswith(REVISION_SESSION_PREFIX):
            cited = self.db.execute(
                "SELECT DISTINCT r.source_id FROM sessions AS s "
                "JOIN verdicts AS v ON v.id=? AND v.verdict='revise' "
                "JOIN findings AS f ON f.id=v.finding_id AND f.revision=v.finding_revision AND f.state='revise' "
                "JOIN verifications AS judge ON judge.id=v.task_id "
                "JOIN json_each(v.source_ids) AS sources "
                "JOIN recovery_evidence AS r ON r.source_id=sources.value "
                "JOIN verifications AS origin ON origin.id=r.verification_id AND origin.finding_id=f.id "
                "WHERE s.id=? AND s.role='revision' AND NOT EXISTS ("
                "SELECT 1 FROM verifications AS newer WHERE newer.finding_id=f.id "
                "AND newer.finding_revision=f.revision AND newer.rowid>judge.rowid) ORDER BY r.rowid",
                (session_id.removeprefix(REVISION_SESSION_PREFIX), session_id),
            )
        else:
            cited = self.db.execute(
                "SELECT DISTINCT r.source_id FROM verifications AS current "
                "JOIN findings AS f ON f.id=current.finding_id AND f.revision=current.finding_revision "
                "JOIN json_each(f.source_ids) AS sources "
                "JOIN recovery_evidence AS r ON r.source_id=sources.value "
                "JOIN verifications AS origin ON origin.id=r.verification_id AND origin.finding_id=f.id "
                "WHERE current.session_id=? AND current.status='open' ORDER BY r.rowid",
                (session_id,),
            )
        return [row[0] for row in cited]

    def list_session_sources(self, session_id: str) -> list[dict[str, Any]]:
        accessible = set(self._accessible_sources(session_id))
        return [
            self.get_source(row["id"])
            for row in self.db.execute(
                "SELECT s.id,r.source_id AS recovery_id FROM sources AS s "
                "LEFT JOIN recovery_evidence AS r ON s.id=r.source_id ORDER BY s.rowid"
            )
            if row["recovery_id"] is None or row["id"] in accessible
        ]

    def require_source_access(self, session_id: str, source_id: str) -> None:
        if self.db.execute(
            "SELECT 1 FROM recovery_evidence WHERE source_id=?", (source_id,)
        ).fetchone() and source_id not in self._accessible_sources(session_id):
            raise ValueError("unknown source for this session")

    def record_delivery(self, session_id: str, source_ids: list[str] | tuple[str, ...]) -> None:
        with self._tx():
            self.get_session(session_id)
            for source_id in dict.fromkeys(source_ids):
                self.require_source_access(session_id, source_id)
                self.get_source(source_id)
                self.db.execute("INSERT OR IGNORE INTO deliveries VALUES (?,?)", (session_id, source_id))

    def record_editorial_delivery(self, check: EditorialCheck, source_ids: list[str]) -> None:
        """Credit only the verifier's cited originals that reached this editorial session."""
        with self._tx():
            session = self.get_session(check.session_id)
            verifier = self.get_verification(check.task["verification_id"])
            if (
                session["role"] != "editorial"
                or source_ids != check.evidence_ids
                or not set(source_ids).issubset(self.delivered_sources(verifier["session_id"]))
            ):
                raise ValueError("editorial originals differ from independent verifier deliveries")
            for source_id in source_ids:
                source = self.get_source(source_id)
                if not _is_original_material(source) and not (
                    check.task.get("phase")
                    in {DECISION_REASON_CHECK, SHARED_INFERENCE_CHECK, SHARED_INFERENCE_PARAGRAPH}
                    and source["metadata"].get("metadata", {}).get("check_type") == "closed-text-1"
                ):
                    raise ValueError("editorial delivery requires original evidence")
                self.db.execute("INSERT OR IGNORE INTO deliveries VALUES (?,?)", (session["id"], source_id))

    def record_editorial_units(self, check: EditorialCheck, args: dict[str, Any], invocation: str) -> dict[str, Any]:
        if not self.binding.independent_work or not check.independent_units:
            raise ValueError("independent editorial unit receipts require the bound workflow")
        with self._tx():
            if self.get_session(check.session_id)["role"] != "editorial":
                raise ValueError("unit receipts require an independent editorial session")
            if self._editorial_turn(check, "editorial_halt") or self._editorial_turn(check, "complete"):
                raise ValueError("editorial session already reached a terminal state")
            self._require_editorial_delivery(check)
            stored = self._editorial_unit_receipts(check)
            earlier = {unit_id for unit_id, receipt in stored.items() if receipt["invocation"] != invocation}
            accepted, rejections = check.assess_unit_submission(args, earlier)
            for review in accepted:
                unit_id = review["unit_id"]
                if unit_id in stored:
                    if stored[unit_id]["review"] != review:
                        raise ValueError("editorial unit invocation replay differs from its saved receipt")
                    continue
                self.db.execute(
                    "INSERT INTO editorial_unit_receipts VALUES (?,?,?,?)",
                    (check.session_id, unit_id, invocation, _json(review)),
                )
                stored[unit_id] = {"invocation": invocation, "review": review}
            accepted_ids, pending_ids = self._editorial_unit_status(check, stored)
        result = {"accepted_unit_ids": accepted_ids, "pending_unit_ids": pending_ids, "rejections": rejections}
        if not pending_ids:
            result["unit_reviews"] = [stored[unit_id]["review"] for unit_id in accepted_ids]
        elif not accepted:
            result["error"] = "No remaining editorial unit passed validation. Correct only the pending units."
        return result

    def _editorial_unit_receipts(self, check: EditorialCheck) -> dict[str, dict[str, Any]]:
        return {
            row["unit_id"]: {"invocation": row["invocation"], "review": json.loads(row["review"])}
            for row in self.db.execute(
                "SELECT unit_id,invocation,review FROM editorial_unit_receipts WHERE session_id=?",
                (check.session_id,),
            )
        }

    @staticmethod
    def _editorial_unit_status(check: EditorialCheck, stored: dict[str, dict[str, Any]]) -> tuple[list[str], list[str]]:
        accepted, pending = [], []
        for unit in check.task["units"]:
            unit_id = unit["unit_id"]
            (accepted if unit_id in stored else pending).append(unit_id)
        return accepted, pending

    def delivered_sources(self, session_id: str) -> list[str]:
        self.get_session(session_id)
        return [
            row[0]
            for row in self.db.execute(
                "SELECT source_id FROM deliveries WHERE session_id=? ORDER BY rowid", (session_id,)
            )
        ]

    def delivered_file_ranges(self, session_id: str):
        """Read the locations of delivered file originals for discovery navigation."""
        self.get_session(session_id)
        return self.db.execute(
            "SELECT s.snapshot_side AS side, json_extract(s.metadata, '$.path') AS path, "
            "json_extract(s.metadata, '$.start_line') AS start_line, "
            "json_extract(s.metadata, '$.end_line') AS end_line "
            "FROM deliveries d JOIN sources s ON s.id = d.source_id "
            "WHERE d.session_id=? AND s.kind='original' AND s.snapshot_side IN ('base','head') "
            "AND json_extract(s.metadata, '$.metadata.status')='available' "
            "ORDER BY path, side, start_line, end_line",
            (session_id,),
        )

    def create_research(self, question: str, session_id: str, task_id: str | None = None) -> dict[str, Any]:
        _nonempty(question, "question")
        task_id = task_id or _id("R")
        with self._tx():
            self.get_session(session_id)
            row = self.db.execute("SELECT * FROM research WHERE id=?", (task_id,)).fetchone()
            if row and (row["question"] != question or row["session_id"] != session_id):
                raise ValueError("research id already used")
            if row is None:
                self.db.execute("INSERT INTO research VALUES (?,?,?,'open',NULL)", (task_id, question, session_id))
        return self.get_research(task_id)

    def get_research(self, task_id: str) -> dict[str, Any]:
        return self._get("research", task_id)

    def list_research(self) -> list[dict[str, Any]]:
        return self._list("research")

    def complete_research(self, task_id: str, result: Any) -> dict[str, Any]:
        encoded = _json(result)
        with self._tx():
            task = self.get_research(task_id)
            if task["status"] == "complete" and _json(task["result"]) != encoded:
                raise ValueError("research already completed")
            self.db.execute("UPDATE research SET status='complete',result=? WHERE id=?", (encoded, task_id))
        return self.get_research(task_id)

    def add_note(
        self,
        task_id: str,
        session_id: str,
        text: str,
        source_ids: list[str] | tuple[str, ...] = (),
        note_id: str | None = None,
    ) -> dict[str, Any]:
        _nonempty(text, "text")
        note_id = note_id or _id("N")
        encoded_ids = _json(list(source_ids))
        with self._tx():
            existing = self.db.execute("SELECT * FROM notes WHERE id=?", (note_id,)).fetchone()
            if existing:
                if (existing["task_id"], existing["session_id"], existing["text"], existing["source_ids"]) != (
                    task_id,
                    session_id,
                    text,
                    encoded_ids,
                ):
                    raise ValueError("note id already used")
                return self._decode(existing)
            self.get_research(task_id)
            self.get_session(session_id)
            for source_id in source_ids:
                self.get_source(source_id)
            self.db.execute("INSERT INTO notes VALUES (?,?,?,?,?)", (note_id, task_id, session_id, text, encoded_ids))
        return self._get("notes", note_id)

    def list_notes(self, task_id: str | None = None) -> list[dict[str, Any]]:
        if task_id is None:
            rows = self.db.execute("SELECT rowid AS seq, * FROM notes ORDER BY rowid")
        else:
            rows = self.db.execute("SELECT rowid AS seq, * FROM notes WHERE task_id=? ORDER BY rowid", (task_id,))
        return [self._decode(row) for row in rows]

    def record_note_reads(self, session_id: str, task_watermarks: dict[str, int]) -> None:
        """Record only the note sequence numbers in the successful model request."""
        with self._tx():
            self.get_session(session_id)
            for task_id, seq in task_watermarks.items():
                self.get_research(task_id)
                if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
                    raise ValueError("invalid note watermark")
                if (
                    seq
                    and not self.db.execute(
                        "SELECT 1 FROM notes WHERE task_id=? AND rowid=?", (task_id, seq)
                    ).fetchone()
                ):
                    raise ValueError("unknown note watermark")
                self.db.execute(
                    "INSERT INTO note_holders VALUES (?,?,?) ON CONFLICT(session_id,task_id) "
                    "DO UPDATE SET last_seq=MAX(note_holders.last_seq,excluded.last_seq)",
                    (session_id, task_id, seq),
                )

    def changed_note_tasks(self, session_id: str) -> list[str]:
        self.get_session(session_id)
        return [
            row[0]
            for row in self.db.execute(
                "SELECT h.task_id FROM note_holders h WHERE h.session_id=? AND EXISTS "
                "(SELECT 1 FROM notes n WHERE n.task_id=h.task_id AND n.rowid>h.last_seq) ORDER BY h.rowid",
                (session_id,),
            )
        ]

    def _sources(self, source_ids: list[str] | tuple[str, ...]) -> list[str]:
        ids = list(dict.fromkeys(source_ids))
        for source_id in ids:
            if self.get_source(source_id)["kind"] not in {"original", "machine_check"}:
                raise ValueError("evidence must be original")
        return ids

    def create_finding(
        self, claim: dict[str, Any], source_ids: list[str], session_id: str, duplicate_of: str | None = None
    ) -> dict[str, Any]:
        _nonempty(claim, "claim")
        if self.binding.exact_public_text:
            render_public_text(claim)
        with self._tx():
            self.get_session(session_id)
            ids = self._sources(source_ids)
            if duplicate_of:
                return self.get_finding(duplicate_of)
            encoded_claim, encoded_ids = _json(claim), _json(ids)
            row = self.db.execute(
                "SELECT id FROM findings WHERE claim=? AND source_ids=? AND session_id=? AND duplicate_of IS NULL",
                (encoded_claim, encoded_ids, session_id),
            ).fetchone()
            if row:
                return self.get_finding(row[0])
            finding_id = _id("F")
            self.db.execute(
                "INSERT INTO findings VALUES (?,1,?,?,?,'open',NULL)",
                (finding_id, encoded_claim, encoded_ids, session_id),
            )
            self.db.execute(
                "INSERT INTO finding_history VALUES (?,1,?,?,NULL)", (finding_id, encoded_claim, encoded_ids)
            )
        return self.get_finding(finding_id)

    def get_finding(self, finding_id: str) -> dict[str, Any]:
        return self._get("findings", finding_id)

    def get_finding_revision(self, finding_id: str, revision: int) -> dict[str, Any]:
        row = self.db.execute(
            "SELECT * FROM finding_history WHERE finding_id=? AND revision=?", (finding_id, revision)
        ).fetchone()
        if row is None:
            raise ValueError("unknown finding revision")
        return self._decode(row)

    def list_findings(self) -> list[dict[str, Any]]:
        return self._list("findings")

    def _amendment_approval(self, finding_id: str) -> dict[str, Any]:
        row = self.db.execute("SELECT * FROM finding_amendment_approvals WHERE finding_id=?", (finding_id,)).fetchone()
        return dict(row) if row else {}

    def _approval_view(self, verdict_id: str | None, published: bool) -> dict[str, Any] | None:
        if verdict_id is None:
            return None
        verdict = self.get_verdict(verdict_id)
        return {
            "finding_revision": verdict["finding_revision"],
            "verdict_id": verdict_id,
            "text": verdict["approved_text"],
            "published": published,
            **{key: verdict[key] for key in ("approval_basis", "reason", "source_ids", "inferences") if key in verdict},
        }

    def approved_baseline(self, finding_id: str) -> dict[str, Any] | None:
        if not self.binding.amendment_public_text:
            return None
        approval = self._amendment_approval(finding_id)
        return self._approval_view(
            approval.get("approval_id"), approval.get("approval_id") == approval.get("public_approval_id")
        )

    def _park_pending_approval(self, finding_id: str, item: dict[str, Any] | None) -> None:
        if not self.binding.amendment_public_text or not item or item["status"] == "delivered":
            return
        approval = self._amendment_approval(finding_id)
        receipt = approval.get("receipt_verdict_id")
        if item["verdict_id"] == receipt or self.get_verdict(item["verdict_id"])["verdict"] != "accept":
            return
        # An accepted revision that never reached the comment must not publish after a later draft.
        if not receipt:
            self.db.execute("DELETE FROM outbox WHERE finding_id=?", (finding_id,))
            return
        verdict = self.get_verdict(receipt)
        revision = verdict["finding_revision"]
        claim = self.get_finding_revision(finding_id, revision)["claim"]
        self.db.execute(
            "UPDATE outbox SET finding_revision=?,verdict_id=?,approved_payload=?,body=?,status=? WHERE finding_id=?",
            (revision, receipt, _json(claim), item["last_delivered_body"], approval["receipt_status"], finding_id),
        )

    def revision_request(self, finding_id: str, revision: int) -> dict[str, Any]:
        row = self.db.execute(
            "SELECT id FROM verdicts WHERE finding_id=? AND finding_revision=? AND verdict='revise' "
            "ORDER BY rowid DESC LIMIT 1",
            (finding_id, revision),
        ).fetchone()
        if row is None:
            raise ValueError("finding revision request is unavailable")
        verdict = self.get_verdict(row[0])
        return self._rendered_revision_request(verdict)

    @staticmethod
    def _rendered_revision_request(verdict: dict[str, Any]) -> dict[str, Any]:
        request = {**verdict["revision_request"], "source_ids": verdict["source_ids"]}
        for key in ("counterexample", "narrower_defect"):
            if key in request:
                request[key] = inference_text(verdict, request[key])
        return request

    def update_finding(
        self, finding_id: str, claim: dict[str, Any], source_ids: list[str], same_defect_reason: str | None = None
    ) -> dict[str, Any]:
        _nonempty(claim, "claim")
        with self._tx():
            finding = self.get_finding(finding_id)
            old_outbox = self.get_outbox(finding_id)
            if old_outbox and old_outbox["status"] == "uncertain":
                raise ValueError("reconcile uncertain delivery before changing finding")
            ids = self._sources(source_ids)
            same_claim = finding["claim"] == claim
            if self.binding.exact_public_text:
                current_text, proposed_text = render_public_text(finding["claim"]), render_public_text(claim)
                if not self.binding.amendment_public_text:
                    current_text, proposed_text = current_text.strip(), proposed_text.strip()
                same_claim = current_text == proposed_text
            if same_claim:
                return finding
            if self.binding.independent_work:
                current = self.db.execute(
                    "SELECT status FROM verifications WHERE finding_id=? AND finding_revision=? "
                    "ORDER BY rowid DESC LIMIT 1",
                    (finding_id, finding["revision"]),
                ).fetchone()
                if current and current["status"] == "paused":
                    raise ValueError(
                        "Challenge this paused verification with a relevant new original before drafting a revision."
                    )
            _nonempty(same_defect_reason, "same_defect_reason")
            self._park_pending_approval(finding_id, old_outbox)
            rev = finding["revision"] + 1
            self.db.execute(
                "UPDATE findings SET revision=?,claim=?,source_ids=?,state='open' WHERE id=?",
                (rev, _json(claim), _json(ids), finding_id),
            )
            self.db.execute(
                "INSERT INTO finding_history VALUES (?,?,?,?,?)",
                (finding_id, rev, _json(claim), _json(ids), same_defect_reason),
            )
        return self.get_finding(finding_id)

    def challenge_finding(
        self, finding_id: str, reason: str, source_ids: list[str] | None = None, challenge_id: str | None = None
    ) -> dict[str, Any]:
        _nonempty(reason, "reason")
        payload = _json({"finding_id": finding_id, "reason": reason, "source_ids": source_ids})
        with self._tx():
            if challenge_id is not None:
                _nonempty(challenge_id, "challenge_id")
                prior = self.db.execute("SELECT * FROM challenge_actions WHERE id=?", (challenge_id,)).fetchone()
                if prior:
                    if prior["payload"] != payload:
                        raise ValueError("challenge id already used")
                    return json.loads(prior["result"])
            finding = self.get_finding(finding_id)
            baseline = self.approved_baseline(finding_id)
            if finding["state"] == "revise" and baseline is None:
                raise ValueError("revise the current public text before verifying this finding again")
            old_outbox = self.get_outbox(finding_id)
            if old_outbox and old_outbox["status"] == "uncertain":
                raise ValueError("reconcile uncertain delivery before changing finding")
            claim = finding["claim"]
            if self.binding.amendment_public_text:
                if not source_ids:
                    raise ValueError("challenge requires original counterevidence")
                paused = (
                    self.binding.paragraph_editorial_public_text
                    and self.db.execute(
                        "SELECT 1 FROM verifications WHERE finding_id=? AND finding_revision=? AND status='paused'",
                        (finding_id, finding["revision"]),
                    ).fetchone()
                )
                if self.binding.independent_work or paused:
                    prior_ids = [*finding["source_ids"], *self._known_original_ids({"finding_id": finding_id})]
                    prior_sources = (self.get_source(source_id) for source_id in dict.fromkeys(prior_ids))
                    identity = _original_material_identity if self.binding.independent_work else lambda s: s["sha256"]
                    previous = {
                        identity(source)
                        for source in prior_sources
                        if not self.binding.independent_work or _is_original_material(source)
                    }
                    supplied = [self.get_source(source_id) for source_id in source_ids]
                    if not any(
                        _is_original_material(source) and identity(source) not in previous for source in supplied
                    ):
                        subject = "a paused verification" if paused else "challenging a finding"
                        raise ValueError(f"{subject} requires genuinely new original material")
                target = self.get_finding_revision(finding_id, baseline["finding_revision"]) if baseline else finding
                claim = target["claim"]
                original_ids = baseline["source_ids"] if baseline else []
                ids = self._sources([*target["source_ids"], *original_ids, *source_ids])
            else:
                ids = self._sources(source_ids) if source_ids is not None else finding["source_ids"]
            self._park_pending_approval(finding_id, old_outbox)
            rev = finding["revision"] + 1
            self.db.execute(
                "UPDATE findings SET revision=?,claim=?,source_ids=?,state='open' WHERE id=?",
                (rev, _json(claim), _json(ids), finding_id),
            )
            self.db.execute(
                "INSERT INTO finding_history VALUES (?,?,?,?,?)",
                (finding_id, rev, _json(claim), _json(ids), reason),
            )
            result = self.get_finding(finding_id)
            if challenge_id is not None:
                self.db.execute("INSERT INTO challenge_actions VALUES (?,?,?)", (challenge_id, payload, _json(result)))
        return result

    def create_verification(self, finding_id: str, session_id: str) -> dict[str, Any]:
        with self._tx():
            finding = self.get_finding(finding_id)
            session = self.get_session(session_id)
            if session_id == finding["session_id"] or session["role"] != "verifier":
                raise ValueError("verification requires independent verifier session")
            decided = self.db.execute(
                "SELECT id FROM verifications WHERE finding_id=? AND finding_revision=? "
                "AND status IN ('accept','reject','revise') AND (status!='revise' OR ?) "
                "ORDER BY rowid DESC LIMIT 1",
                (finding_id, finding["revision"], finding["state"] == "revise" or not self.binding.grounded_revision),
            ).fetchone()
            if decided:
                return self.get_verification(decided[0])
            open_task = self.db.execute(
                "SELECT v.id FROM verifications AS v LEFT JOIN recovery_evidence AS r ON r.verification_id=v.id "
                "WHERE v.finding_id=? AND v.finding_revision=? AND v.status='open' "
                "AND (? OR r.verification_id IS NOT NULL)",
                (finding_id, finding["revision"], self.binding.exact_public_text),
            ).fetchone()
            if open_task:
                return self.get_verification(open_task[0])
            row = self.db.execute(
                "SELECT id FROM verifications WHERE finding_id=? AND finding_revision=? "
                "AND session_id=? AND status!='needs_evidence' ORDER BY rowid DESC LIMIT 1",
                (finding_id, finding["revision"], session_id),
            ).fetchone()
            if row:
                return self.get_verification(row[0])
            task_id = self._insert_verification(finding, session_id)
        return self.get_verification(task_id)

    def _insert_verification(self, finding: dict[str, Any], session_id: str) -> str:
        if (
            self.binding.amendment_public_text
            and self.db.execute("SELECT 1 FROM verifications WHERE session_id=?", (session_id,)).fetchone()
        ):
            raise ValueError(
                f"{self.binding.verdict_text_contract} requires a fresh independent verifier session "
                "for each verification"
            )
        task_id = _id("V")
        self.db.execute(
            "INSERT INTO verifications VALUES (?,?,?,?,'open')",
            (task_id, finding["id"], finding["revision"], session_id),
        )
        if self.binding.exact_public_text:
            text = render_public_text(finding["claim"])
            self.db.execute("INSERT INTO verification_public_text VALUES (?,?)", (task_id, text))
            if self.binding.amendment_public_text:
                context = self._freeze_amendment(finding, text)
                self.db.execute("INSERT INTO verification_amendments VALUES (?,?)", (task_id, _json(context)))
        return task_id

    def _freeze_amendment(self, finding: dict[str, Any], text: str) -> dict[str, Any]:
        finding_id = finding["id"]
        approved = self.approved_baseline(finding_id)
        approval = self._amendment_approval(finding_id)
        public_id = approval.get("public_approval_id")
        last_public = self._approval_view(public_id, True)
        previous = None
        if finding["revision"] > 1:
            revision = finding["revision"] - 1
            prior = self.get_finding_revision(finding_id, revision)
            row = self.db.execute(
                "SELECT id FROM verdicts WHERE finding_id=? AND finding_revision=? ORDER BY rowid DESC LIMIT 1",
                (finding_id, revision),
            ).fetchone()
            previous = {
                "finding_revision": revision,
                "text": render_public_text(prior["claim"]),
                "verdict": self.get_verdict(row[0]) if row else None,
            }
        comparisons = {
            "approved_baseline": approved,
            "previous_candidate": previous,
            "last_public_approval": last_public,
        }
        context = {**comparisons, "changes": _public_text_changes(text, comparisons)}
        if self.binding.inherited_premises:
            gaps = self.inherited_premises(finding_id)
            context["inherited_premises"] = gaps
            context["candidate_units"] = (
                _named_text_units(text, "candidate") if gaps or self.binding.shared_inference_public_text else []
            )
        if self.binding.shared_inference_public_text and approved:
            context["baseline_units"] = _named_text_units(approved["text"], "baseline")
        return context

    def inherited_premises(self, finding_id: str) -> list[dict[str, Any]]:
        """Read outstanding historical gaps for the finding's next independent verification."""
        if not self.binding.inherited_premises:
            return []
        gaps = self.db.execute(
            "SELECT gap.id AS premise_id,gap.finding_revision,gap.missing_fact,gap.recovery_condition,"
            "gap.attempted,gap.source_ids,text.text AS prior_text "
            "FROM verdicts AS gap JOIN verification_public_text AS text USING(task_id) "
            "WHERE gap.finding_id=? AND gap.verdict='needs_evidence' ORDER BY gap.rowid",
            (finding_id,),
        ).fetchall()
        if not gaps:
            return []
        supports = self.db.execute(
            "WITH invalidations AS ("
            "SELECT later.id,amendment.prior_approval_review AS review FROM verdict_amendments AS amendment "
            "JOIN verdicts AS later ON later.id=amendment.verdict_id WHERE later.finding_id=:finding_id "
            "AND json_extract(amendment.prior_approval_review,'$.disposition')='invalidate') "
            "SELECT approved.id AS support_id,review.value AS support,invalidations.id AS invalidation_id,"
            "invalidations.review AS invalidation FROM verdicts AS approved "
            "JOIN verdict_premises AS proof ON proof.verdict_id=approved.id "
            "JOIN json_each(proof.reviews) AS review "
            "LEFT JOIN invalidations ON json_extract(invalidations.review,'$.verdict_id')=approved.id "
            "WHERE approved.finding_id=:finding_id AND approved.verdict='accept' "
            "AND json_extract(review.value,'$.disposition')='supported' ORDER BY approved.rowid",
            {"finding_id": finding_id},
        )
        supported = set()
        invalidated: dict[str, list[dict[str, Any]]] = {}
        for row in supports:
            proof = json.loads(row["support"])
            premise_id = proof["premise_id"]
            if row["invalidation_id"]:
                prior_review = json.loads(row["invalidation"])
                if self.binding.shared_inference_public_text:
                    invalidation = self.get_verdict(row["invalidation_id"])
                    prior_review["reason"] = inference_text(invalidation, prior_review["reason"])
                invalidated.setdefault(premise_id, []).append(
                    {
                        "support_verdict_id": row["support_id"],
                        "source_id": proof["source_id"],
                        "invalidation_verdict_id": row["invalidation_id"],
                        "prior_approval_review": prior_review,
                    }
                )
            else:
                supported.add(premise_id)
        inherited = []
        for row in gaps:
            premise_id = row["premise_id"]
            if premise_id not in supported:
                gap = self._decode(row)
                if premise_id in invalidated:
                    gap["invalidated_support"] = invalidated[premise_id]
                inherited.append(gap)
        return inherited

    def _known_original_ids(self, task: dict[str, Any]) -> list[str]:
        # Freeze the verifier deliveries known when this gap was decided. A later
        # receipt cannot change whether evidence was new to that decision.
        rows = self.db.execute(
            "SELECT DISTINCT s.id FROM verifications AS v JOIN deliveries AS d USING(session_id) "
            "JOIN sources AS s ON s.id=d.source_id WHERE v.finding_id=? AND s.kind='original' ORDER BY s.rowid",
            (task["finding_id"],),
        )
        return [row[0] for row in rows]

    def _novel_proof(self, premise_id: str, source: dict[str, Any], excerpt: bytes) -> bool:
        row = self.db.execute(
            "SELECT known_original_ids FROM verdict_premises WHERE verdict_id=?", (premise_id,)
        ).fetchone()
        if row is None or row[0] is None:
            raise ValueError("inherited premise has no frozen original-source history")
        for source_id in json.loads(row[0]):
            known = self.get_source(source_id)
            if known["sha256"] == source["sha256"] or excerpt in known["content"]:
                return False
        return True

    def verification_amendment(self, task_id: str) -> dict[str, Any]:
        row = self.db.execute("SELECT context FROM verification_amendments WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise ValueError("verification has no frozen amendment context")
        return json.loads(row[0])

    def _queue_recovery(
        self,
        finding_id: str,
        finding_revision: int,
        gap_verdict_id: str,
        content: bytes,
        provenance: dict[str, Any],
        *,
        disputed_premise: str | None = None,
    ) -> dict[str, Any]:
        """Register one immutable capture, its recovery scope and the fresh verifier in one transaction."""
        schema = self.db.execute("SELECT 1 FROM sqlite_master WHERE name='recovery_evidence' AND type='table'")
        if not schema.fetchone():
            raise ValueError("the frozen run does not support supplemental evidence")
        with self._tx():
            gap = self.get_verdict(gap_verdict_id)
            disposition = gap["verdict"]
            revision_request = disposition == "revise" and self.binding.grounded_revision
            if (
                (disposition != "needs_evidence" and not revision_request)
                or gap["finding_id"] != finding_id
                or (not revision_request and gap["finding_revision"] != finding_revision)
            ):
                raise ValueError("gap verdict does not match the requested finding revision")
            finding = self.get_finding(finding_id)
            if self.binding.grounded_revision and (
                finding["revision"] != finding_revision or gap["finding_revision"] != finding_revision
            ):
                raise FindingRevisionConflictError(finding)
            if revision_request:
                if not isinstance(disputed_premise, str) or not disputed_premise.strip():
                    raise ValueError("revise recovery requires a disputed premise")
                provenance = {**provenance, "disputed_premise": disputed_premise}
            elif disputed_premise is not None:
                raise ValueError("disputed premise is only accepted for a revise verdict")
            prior = self._recovery_record(gap_verdict_id=gap_verdict_id)
            if prior:
                if prior.get("disputed_premise") != disputed_premise:
                    raise ValueError("this verdict already has a different disputed premise")
                stored = self.get_source(prior["source_id"])
                if any(stored["metadata"]["provenance"][k] != v for k, v in provenance.items() if k != "captured_at"):
                    raise ValueError("this gap already has a different captured document")
                return {**prior, "status": "already_queued"}
            latest = self.db.execute(
                "SELECT id,status FROM verifications WHERE finding_id=? AND finding_revision=? "
                "ORDER BY rowid DESC LIMIT 1",
                (finding_id, finding_revision),
            ).fetchone()
            if (
                finding["revision"] != finding_revision
                or finding["state"] != disposition
                or latest is None
                or latest["status"] != disposition
                or latest["id"] != gap["task_id"]
            ):
                if revision_request:
                    raise ValueError("only the current revision request can be supplied")
                raise ValueError("only the current missing-evidence gap can be supplied")
            if revision_request and self.binding.model_config.get("kernel_digest") != delivery_kernel_digest():
                raise ValueError(
                    "revise recovery requires the installed review delivery kernel to match the frozen run binding"
                )
            if self.db.execute(
                "SELECT 1 FROM verifications WHERE finding_id=? AND finding_revision=? AND status='open'",
                (finding_id, finding_revision),
            ).fetchone():
                raise ValueError("an independent verification is already pending for this finding revision")
            digest = hashlib.sha256(content).hexdigest()
            if (
                revision_request
                and self.db.execute(
                    "SELECT 1 FROM verifications AS v JOIN deliveries AS d USING(session_id) "
                    "JOIN sources AS s ON s.id=d.source_id WHERE v.finding_id=? AND v.finding_revision=? "
                    "AND s.kind='original' AND s.sha256=? LIMIT 1",
                    (finding_id, finding_revision, digest),
                ).fetchone()
            ):
                raise ValueError(
                    "revise recovery requires new material that has not already been delivered to a verifier"
                )
            for row in self.db.execute(
                "SELECT r.provenance FROM recovery_evidence AS r JOIN verifications AS v ON v.id=r.verification_id "
                "WHERE v.finding_id=? AND v.finding_revision=?",
                (finding_id, finding_revision),
            ):
                earlier = json.loads(row[0])
                if earlier["sha256"] == provenance["sha256"] or all(
                    earlier[key] == provenance[key] for key in ("source_url", "revision")
                ):
                    raise ValueError("recovery requires new material and a distinct source version")
            session_id = _id("S")
            self.db.execute("INSERT INTO sessions VALUES (?,'verifier')", (session_id,))
            verification_id = self._insert_verification(finding, session_id)
            metadata = {
                "kind": "documentation",
                "path": "recovery:" + gap_verdict_id,
                "revision": provenance["revision"],
                "provenance": provenance,
            }
            source_id = self._source_identity("original", "external", digest, metadata)
            self.db.execute(
                "INSERT INTO recovery_evidence VALUES (?,?,?,?)",
                (gap_verdict_id, verification_id, source_id, _json(provenance)),
            )
            self._save_source(source_id, "original", "external", content, digest, metadata)
            return {**self._recovery_record(verification_id=verification_id), "status": "queued"}

    def _recovery_record(
        self, *, verification_id: str | None = None, gap_verdict_id: str | None = None
    ) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT r.gap_verdict_id,r.verification_id,r.source_id,v.session_id,v.finding_id,v.finding_revision,"
            "r.provenance "
            "FROM recovery_evidence AS r JOIN verifications AS v ON v.id=r.verification_id "
            "WHERE r.verification_id=? OR r.gap_verdict_id=?",
            (verification_id, gap_verdict_id),
        ).fetchone()
        if row is None:
            return None
        recovery = dict(row)
        provenance = json.loads(recovery.pop("provenance"))
        if "disputed_premise" in provenance:
            recovery["disputed_premise"] = provenance["disputed_premise"]
        return recovery

    def verification_recovery(self, verification_id: str) -> dict[str, Any] | None:
        recovery = self._recovery_record(verification_id=verification_id)
        if recovery is None:
            return None
        gap = self.get_verdict(recovery["gap_verdict_id"])
        disposition = (
            {"revision_request": self._rendered_revision_request(gap)}
            if "disputed_premise" in recovery
            else {k: gap[k] for k in ("missing_fact", "attempted", "recovery_condition")}
        )
        return {
            **recovery,
            **disposition,
            "sources": [
                {k: v for k, v in self.get_source(source_id).items() if k != "content"}
                for source_id in self._accessible_sources(recovery["session_id"])
            ],
        }

    def _resolve_recovery_review(self, recovery, review, premise_reviews, inferences, evidence_ids):
        gap = recovery["gap_verdict_id"]
        source_id = recovery["source_id"]
        if not isinstance(review, dict):
            raise ValueError(
                f"approve active gap {gap} with recovery_review giving inference_id and an exact excerpt "
                f"from {source_id}, "
                "or reuse_premise_id for a supported premise using the same original"
            )
        if review.get("gap_verdict_id", gap) != gap:
            raise ValueError(f"recovery_review.gap_verdict_id must match the active gap {gap}")
        fields = set(review) - {"gap_verdict_id"}
        if fields == {"reuse_premise_id"}:
            matches = [
                row
                for row in premise_reviews or []
                if row.get("premise_id") == review["reuse_premise_id"]
                and row.get("disposition") == "supported"
                and row.get("source_id") == source_id
            ]
            if len(matches) != 1:
                raise ValueError(f"recovery_review.reuse_premise_id requires one supported review quoting {source_id}")
            identity, excerpt = matches[0].get("reason"), matches[0].get("source_excerpt")
        elif fields == {"inference_id", "source_excerpt"}:
            identity, excerpt = review["inference_id"], review["source_excerpt"]
        else:
            raise ValueError("recovery_review requires inference_id and source_excerpt, or only reuse_premise_id")
        nodes = {item["inference_id"]: item for item in inferences}
        if not isinstance(identity, str) or identity not in nodes or source_id not in nodes[identity]["source_ids"]:
            available = sorted(identity for identity, item in nodes.items() if source_id in item["source_ids"])
            raise ValueError(
                f"recovery_review requires a local inference citing {source_id}; available IDs {available}"
            )
        source = self.get_source(source_id)
        if (
            source_id not in evidence_ids
            or not _is_original_material(source)
            or not isinstance(excerpt, str)
            or not excerpt.strip()
            or excerpt.encode() not in source["content"]
        ):
            raise ValueError(f"recovery_review.source_excerpt must quote the exact supplied original {source_id}")
        if "disputed_premise" not in recovery and not self._novel_proof(gap, source, excerpt.encode()):
            raise ValueError(f"recovery_review for {gap} requires materially new original proof")
        return {
            **review,
            "gap_verdict_id": gap,
            "source_id": source_id,
            "inference_id": identity,
            "source_excerpt": excerpt,
        }

    def verification_public_text(self, task_id: str) -> str:
        row = self.db.execute("SELECT text FROM verification_public_text WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise ValueError("verification has no frozen public text")
        return row[0]

    def get_verification(self, task_id: str) -> dict[str, Any]:
        return self._get("verifications", task_id)

    def list_verifications(self) -> list[dict[str, Any]]:
        return self._list("verifications")

    def get_verdict(self, verdict_id: str) -> dict[str, Any]:
        verdict = self._get("verdicts", verdict_id)
        # Historical corrections can be recovered without upgrading their schema.
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verdict_absence'").fetchone():
            row = self.db.execute("SELECT premises FROM verdict_absence WHERE verdict_id=?", (verdict_id,)).fetchone()
            if row:
                verdict["absence_claims"] = json.loads(row[0])
        if self.binding.exact_public_text and verdict["verdict"] in {"accept", "revise"}:
            row = self.db.execute(
                "SELECT approved_text,revision_request FROM verdict_public_text WHERE verdict_id=?", (verdict_id,)
            ).fetchone()
            if row is None:
                raise ValueError("verdict has no frozen public-text disposition")
            if row["approved_text"] is not None:
                verdict["approved_text"] = row["approved_text"]
            if row["revision_request"] is not None:
                verdict["revision_request"] = json.loads(row["revision_request"])
        if self.binding.grounded_public_text and verdict["verdict"] == "accept":
            row = self.db.execute(
                "SELECT basis FROM verdict_approval_basis WHERE verdict_id=?", (verdict_id,)
            ).fetchone()
            if row is None:
                raise ValueError("verdict has no persisted approval basis")
            verdict["approval_basis"] = json.loads(row[0])
        if self.binding.amendment_public_text:
            row = self.db.execute(
                "SELECT change_reviews,prior_approval_review FROM verdict_amendments WHERE verdict_id=?", (verdict_id,)
            ).fetchone()
            if row:
                verdict.update({key: json.loads(row[key]) for key in row.keys() if row[key] is not None})
        if self.binding.inherited_premises and verdict["verdict"] == "accept":
            row = self.db.execute("SELECT reviews FROM verdict_premises WHERE verdict_id=?", (verdict_id,)).fetchone()
            if row is None or row[0] is None:
                raise ValueError("approval has no frozen inherited-premise disposition")
            verdict["premise_reviews"] = json.loads(row[0])
        if self.binding.shared_inference_public_text:
            row = self.db.execute(
                "SELECT inferences,body_inferences,imported_contract FROM verdict_inferences WHERE verdict_id=?",
                (verdict_id,),
            ).fetchone()
            if row is None:
                raise ValueError("verdict has no frozen shared inference graph or documented historical import")
            historical = row["imported_contract"]
            if historical is None:
                verdict.update({key: json.loads(row[key]) for key in ("inferences", "body_inferences")})
            elif historical in PUBLIC_TEXT_CONTRACTS and historical != self.binding.verdict_text_contract:
                verdict["imported_contract"] = historical
            else:
                raise ValueError("invalid imported historical verdict contract")
        if (
            self.binding.recovery_proof_public_text
            and verdict["verdict"] == "accept"
            and "imported_contract" not in verdict
        ):
            recovery = self._recovery_record(verification_id=verdict["task_id"])
            if recovery:
                row = self.db.execute(
                    "SELECT review FROM verdict_recovery_reviews WHERE verdict_id=?", (verdict_id,)
                ).fetchone()
                if row is None:
                    raise ValueError("recovery approval has no frozen active-gap review")
                review = json.loads(row[0])
                if any(review.get(key) != recovery[key] for key in ("gap_verdict_id", "source_id")):
                    raise ValueError("recovery approval review disagrees with the frozen task")
                if not any(
                    node["inference_id"] == review.get("inference_id") and recovery["source_id"] in node["source_ids"]
                    for node in verdict["inferences"]
                ):
                    raise ValueError("recovery approval review has no matching inference citing the supplement")
                verdict["recovery_review"] = review
        return verdict

    def list_verdicts(self) -> list[dict[str, Any]]:
        return [self.get_verdict(item["id"]) for item in self._list("verdicts")]

    def verdict_for_task(self, task_id: str) -> dict[str, Any]:
        row = self.db.execute("SELECT id FROM verdicts WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise ValueError("verification verdict is unavailable")
        return self.get_verdict(row[0])

    def register_snapshot(self, side, files):
        """Persist controller-supplied membership only when it matches the frozen binding."""
        if side not in {"base", "head"} or manifest_digest(files) != self.binding.source_environment.get(side):
            raise ValueError("scope manifest differs from frozen snapshot binding")
        encoded = _json(files)
        with self._tx():
            old = self.db.execute("SELECT files FROM snapshot_manifests WHERE side=?", (side,)).fetchone()
            if old and old[0] != encoded:
                raise ValueError("scope manifest changed")
            self.db.execute("INSERT OR IGNORE INTO snapshot_manifests VALUES (?,?)", (side, encoded))

    def snapshot_manifest(self, side):
        row = self.db.execute("SELECT files FROM snapshot_manifests WHERE side=?", (side,)).fetchone()
        if row is None:
            raise ValueError("complete pinned scope manifest is unavailable")
        files = json.loads(row[0])
        if manifest_digest(files) != self.binding.source_environment.get(side):
            raise ValueError("scope manifest differs from frozen snapshot binding")
        return files

    def _intend_accepted_publication(self, finding: dict[str, Any], verdict_id: str) -> None:
        marker_hash = hashlib.sha256(
            _json([self.binding.repo, self.binding.pr_number, self.binding.head_sha, finding["id"]]).encode()
        ).hexdigest()
        marker = f"<!-- reviewforge-finding:{marker_hash} -->"
        self.db.execute(
            """INSERT INTO outbox VALUES (?,?,?,?,?,NULL,'intended',NULL,NULL)
            ON CONFLICT(finding_id) DO UPDATE SET finding_revision=excluded.finding_revision,
            verdict_id=excluded.verdict_id,approved_payload=excluded.approved_payload,
            body=NULL,status='intended'""",
            (finding["id"], finding["revision"], verdict_id, _json(finding["claim"]), marker),
        )

    def _pending_correction(self, item: dict[str, Any] | None) -> bool:
        return bool(
            self.binding.amendment_public_text
            and item
            and item["status"] in {"intended", "uncertain"}
            and item["verdict_id"] == self._amendment_approval(item["finding_id"]).get("correction_id")
        )

    def record_verdict(
        self,
        task_id: str,
        verdict: str,
        source_ids: list[str] | None,
        approved_payload: dict[str, Any] | None = None,
        missing_fact: str | None = None,
        attempted: Any = None,
        recovery_condition: str | None = None,
        reason: str | None = None,
        absence_claims: list[dict[str, Any]] | None = None,
        *,
        approved_text: str | None = None,
        revision_request: dict[str, Any] | None = None,
        approval_basis: dict[str, Any] | None = None,
        change_reviews: list[dict[str, Any]] | None = None,
        prior_approval_review: dict[str, Any] | None = None,
        premise_reviews: list[dict[str, Any]] | None = None,
        editorial_disposition: bool = False,
        editorial_prior_reason: bool = False,
        inferences: list[dict[str, Any]] | None = None,
        body_inferences: list[dict[str, Any]] | None = None,
        allow_body_alignment: bool = True,
        recovery_review: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        exact = self.binding.exact_public_text
        amendment = self.binding.amendment_public_text
        inherited = self.binding.inherited_premises
        shared = self.binding.shared_inference_public_text
        if shared and inferences is None:
            raise ValueError("this verdict requires explicit inferences")
        if not shared and (inferences is not None or body_inferences is not None):
            raise ValueError("inference references require the shared-inference contract")
        if shared and body_inferences is None:
            body_inferences = []
        if shared:
            source_ids = inference_evidence_envelope(inferences, source_ids, premise_reviews, absence_claims)
            approval_basis, change_reviews, prior_approval_review, revision_request = materialize_inference_citations(
                inferences, approval_basis, change_reviews, prior_approval_review, revision_request
            )
        if premise_reviews is not None and (not inherited or verdict != "accept"):
            raise ValueError("premise_reviews requires the inherited-premise approval contract")
        if inherited and verdict == "accept" and premise_reviews is None:
            premise_reviews = []
        if not amendment and (change_reviews is not None or prior_approval_review is not None):
            raise ValueError("amendment review requires an amendment public-text contract")
        if verdict not in {"accept", "reject", "needs_evidence"} and (verdict != "revise" or not exact):
            raise ValueError("invalid verdict")
        if verdict in {"accept", "reject"} and not reason:
            raise ValueError("verdict requires reason")
        if verdict == "needs_evidence" and not (missing_fact and (amendment or attempted) and recovery_condition):
            raise ValueError("needs_evidence requires missing_fact, attempted and recovery_condition")
        if (approved_text is not None and (verdict != "accept" or not exact)) or (
            revision_request is not None and verdict != "revise"
        ):
            raise ValueError("text approval and revision request are distinct dispositions")
        requires_basis = self.binding.grounded_public_text and verdict == "accept"
        if not requires_basis and approval_basis is not None:
            raise ValueError("approval_basis is only accepted for a grounded public-text approval")
        if exact:
            if approved_payload is not None:
                raise ValueError("public-text approval cannot submit replacement payload")
            if verdict == "needs_evidence" and (
                (not amendment and not isinstance(attempted, list))
                or any(
                    not isinstance(value, str) or not value.strip()
                    for value in [missing_fact, recovery_condition, *([] if amendment else attempted)]
                )
            ):
                raise ValueError("needs_evidence requires a concrete fact, attempted sources and recovery condition")
            if verdict == "accept" and any(
                value is not None for value in (missing_fact, attempted, recovery_condition)
            ):
                raise ValueError("public-text approval cannot submit a missing-evidence disposition")
            if verdict == "revise":
                if not isinstance(revision_request, dict) or any(
                    not isinstance(revision_request.get(key), str) or not revision_request[key].strip()
                    for key in REVISION_REQUEST_FIELDS
                ):
                    raise ValueError("revise requires a counterexample, affected text and revision direction")
                if self.binding.grounded_revision:
                    narrower = revision_request.get("narrower_defect")
                    refs = revision_request.get("narrower_source_ids")
                    if (
                        not isinstance(narrower, str)
                        or not narrower.strip()
                        or not isinstance(refs, list)
                        or not refs
                        or any(not isinstance(ref, str) or not ref.strip() for ref in refs)
                    ):
                        raise ValueError("revise requires an established narrower_defect and narrower_source_ids")
                if set(revision_request) != set(self.binding.revision_request_fields):
                    raise ValueError("revise requires a counterexample, affected text and revision direction")
                if any(value is not None for value in (missing_fact, attempted, recovery_condition, reason)):
                    raise ValueError("revision requests cannot include a second disposition")
                reason = revision_request["counterexample"]
        with self._tx():
            task = self.get_verification(task_id)
            finding = self.get_finding(task["finding_id"])
            if task["finding_revision"] != finding["revision"]:
                raise ValueError("stale verification")
            if amendment and verdict == "needs_evidence":
                from .attempts import attempted_sources

                attempted = attempted_sources(self, task["session_id"])
            ids = self._sources(source_ids)
            delivered = set(self.delivered_sources(task["session_id"]))
            submitted = set(ids)
            missing = sorted(submitted - delivered)
            if missing and self.binding.recovery_proof_public_text:
                originals = []
                for source_id in sorted(submitted & delivered):
                    source = self.get_source(source_id)
                    if _is_original_material(source):
                        metadata = source["metadata"]
                        originals.append(
                            {
                                "source_id": source_id,
                                "snapshot_side": source["snapshot_side"],
                                "path": metadata.get("path"),
                                "revision": metadata.get("revision"),
                                "start_line": metadata.get("start_line"),
                                "end_line": metadata.get("end_line"),
                            }
                        )
                raise ValueError(
                    f"source not delivered to verifier. Undelivered source IDs: {_json(missing)}. "
                    f"Submitted originals delivered to this verifier: {_json(originals)}. "
                    "Cite delivered originals. Use read_saved_source or read_source for any additional original needed."
                )
            if missing:
                raise ValueError("source not delivered to verifier")
            recovery = self._recovery_record(verification_id=task_id)
            revise_recovery = recovery is not None and "disputed_premise" in recovery
            if recovery_review is not None and not (
                self.binding.recovery_proof_public_text and recovery and verdict == "accept"
            ):
                raise ValueError("recovery_review is only accepted on an approval for the active recovery task")
            if recovery:
                supplement = recovery["source_id"]
                if supplement not in delivered:
                    raise ValueError("read the supplemental original before deciding the recovery")
                if verdict == "accept":
                    if self.binding.recovery_proof_public_text:
                        recovery_review = self._resolve_recovery_review(
                            recovery, recovery_review, premise_reviews, inferences, ids
                        )
                    else:
                        trigger_ids = (
                            approval_basis.get("trigger_source_ids") if isinstance(approval_basis, dict) else None
                        )
                        missing_support = self.binding.grounded_public_text and (
                            not isinstance(trigger_ids, list) or supplement not in trigger_ids
                        )
                        if supplement not in ids or missing_support:
                            premise = "disputed premise" if revise_recovery else "missing premise"
                            raise ValueError(
                                f"cite the supplemental original supporting the {premise} in recovery approval"
                            )
            if exact:
                text = self.verification_public_text(task_id)
                if text != render_public_text(finding["claim"]):
                    raise ValueError("verification public text differs from the current finding")
                if verdict == "accept" and approved_text != text:
                    raise ValueError("accept requires approval of the exact frozen public text")
                if verdict == "revise":
                    if not ids or revision_request["affected_text"] not in text:
                        raise ValueError("revise requires delivered evidence and an exact excerpt of the public text")
                    if self.binding.grounded_revision:
                        refs = revision_request["narrower_source_ids"]
                        if not set(refs).issubset(ids):
                            raise ValueError("narrower_source_ids must cite evidence in this verdict's source_ids")
                        originals = [self.get_source(ref) for ref in refs]
                        if not all(_is_original_material(source) for source in originals) or not any(
                            _is_pinned_original(source) for source in originals
                        ):
                            raise ValueError(
                                "narrower_source_ids require original evidence including pinned source code"
                            )
            if verdict == "accept" and not ids:
                raise ValueError("accept requires delivered original evidence")
            sources = {sid: self.get_source(sid) for sid in ids} if amendment or verdict == "accept" else {}
            if verdict == "accept":
                if requires_basis:
                    _validate_approval_basis(approval_basis, sources)
                if any(source["kind"] == "machine_check" for source in sources.values()):
                    has_triggering_source = any(
                        source["kind"] == "original"
                        and source["snapshot_side"] in {"head", "base"}
                        and source["metadata"].get("kind") == "source"
                        and source["metadata"].get("path")
                        for source in sources.values()
                    )
                else:
                    has_triggering_source = any(
                        source["metadata"].get("metadata", {}).get("check_type") != "closed-text-1"
                        for source in sources.values()
                    )
                if not has_triggering_source:
                    raise ValueError(
                        "accept also requires original triggering code; a check artifact has no code location"
                    )
            premises = absence_claims if absence_claims is not None else []
            validate_absence(premises, self.get_source, set(ids), delivered, self.snapshot_manifest)
            if approved_payload is not None and approved_payload != finding["claim"]:
                raise ValueError("approved payload differs from verified finding")
            payload = finding["claim"] if verdict == "accept" else None
            previous = self.db.execute("SELECT * FROM verdicts WHERE task_id=?", (task_id,)).fetchone()
            fields = (
                verdict,
                _json(ids),
                _json(payload) if payload is not None else None,
                missing_fact,
                _json(attempted) if attempted is not None else None,
                recovery_condition,
                reason,
            )
            if amendment:
                amendment_context = self.verification_amendment(task_id)
                if shared and verdict == "accept":
                    change_reviews = (
                        derive_change_reviews(
                            amendment_context["changes"],
                            amendment_context["candidate_units"],
                            body_inferences,
                            inferences,
                            change_reviews,
                        )
                        or None
                    )
                    expected_changes = {row["id"] for row in amendment_context["changes"]}
                    supplied_changes = {row["change_id"] for row in change_reviews or []}
                    if expected_changes != supplied_changes:
                        raise ValueError(
                            f"change_reviews missing IDs {sorted(expected_changes - supplied_changes)}; "
                            f"unexpected IDs {sorted(supplied_changes - expected_changes)}; "
                            f"available IDs {sorted(expected_changes)}"
                        )
                _validate_amendment_verdict(
                    verdict, amendment_context, text, change_reviews, prior_approval_review, sources
                )
                if premise_reviews is not None:
                    _validate_inherited_premises(
                        premise_reviews, amendment_context, sources, self._novel_proof, shared=shared
                    )
            if not previous:
                # Only explicit intake can retry a current revise. A later needs_evidence
                # disposition owns its ordinary retry path even if a revise preceded it.
                supersedes_revision_request = self.binding.grounded_revision and (
                    revise_recovery or finding["state"] == "needs_evidence"
                )
                decisive = self.db.execute(
                    "SELECT id FROM verdicts WHERE finding_id=? AND finding_revision=? "
                    "AND (verdict IN ('accept','reject') OR (verdict='revise' AND NOT ?))",
                    (finding["id"], finding["revision"], supersedes_revision_request),
                ).fetchone()
                if decisive:
                    raise ValueError("finding revision already decided")
                old = self.get_outbox(finding["id"])
                if old and old["status"] == "uncertain":
                    raise ValueError("reconcile uncertain prior delivery before new verdict")
                if amendment:
                    baseline = amendment_context["approved_baseline"]
                    approval_state = self._amendment_approval(finding["id"])
                    if (baseline or {}).get("verdict_id") != approval_state.get("approval_id"):
                        raise ValueError("verification prior approval differs from the current finding")
                    if (
                        baseline
                        and baseline["published"]
                        and (
                            not old
                            or not old["remote_id"]
                            or not old["last_delivered_body"]
                            or approval_state.get("receipt_verdict_id") != baseline["verdict_id"]
                        )
                    ):
                        raise ValueError("frozen public approval has no matching publication receipt")
            if self.binding.editorial_public_text and not shared:
                # Replay the same check before comparing a verdict that it may have
                # changed from the first verifier's tool arguments.
                self._require_editorial_check(
                    task,
                    amendment_context,
                    premise_reviews,
                    prior_approval_review,
                    sources,
                    approval_basis,
                    has_title=bool(finding["claim"].get("title")),
                )
            if shared:
                if previous:
                    prior = self.get_verdict(previous["id"])
                    if prior.get("inferences") != inferences or prior.get("body_inferences") != body_inferences:
                        raise ValueError("verification already decided with a different shared inference graph")
                self._require_shared_inference_check(
                    task,
                    verdict,
                    text,
                    amendment_context,
                    sources,
                    inferences,
                    body_inferences,
                    {
                        "source_ids": ids,
                        "reason": None if revision_request else reason,
                        "missing_fact": missing_fact,
                        "recovery_condition": recovery_condition,
                        "approval_basis": approval_basis,
                        "change_reviews": change_reviews,
                        "premise_reviews": premise_reviews,
                        "prior_approval_review": prior_approval_review,
                        "absence_claims": premises,
                        "revision_request": revision_request,
                        "recovery_review": recovery_review,
                    },
                    has_title=bool(finding["claim"].get("title")),
                    editorial_disposition=editorial_disposition,
                    allow_body_alignment=allow_body_alignment,
                )
            if (
                self.binding.decision_reason_public_text
                and not editorial_disposition
                and (
                    recovery
                    or any(
                        amendment_context[key]
                        for key in ("previous_candidate", "approved_baseline", "inherited_premises")
                    )
                )
            ):
                self._require_decision_reason_check(
                    task,
                    verdict,
                    text,
                    amendment_context["approved_baseline"],
                    sources,
                    {
                        "source_ids": ids,
                        "reason": None if revision_request else reason,
                        "missing_fact": missing_fact,
                        "recovery_condition": recovery_condition,
                        "approval_basis": approval_basis,
                        "change_reviews": change_reviews,
                        "premise_reviews": premise_reviews,
                        "prior_approval_review": prior_approval_review,
                        "absence_claims": premises,
                        "revision_request": revision_request,
                        "editorial_prior_reason": editorial_prior_reason,
                    },
                )
            if previous:
                prior = self.get_verdict(previous["id"])
                prior_premises = prior.get("absence_claims", [])
                if prior_premises != premises:
                    raise ValueError("verification already decided with different absence premises")
                if (
                    tuple(
                        previous[k]
                        for k in (
                            "verdict",
                            "source_ids",
                            "approved_payload",
                            "missing_fact",
                            "attempted",
                            "recovery_condition",
                            "reason",
                        )
                    )
                    != fields
                ):
                    raise ValueError("verification already decided")
                if exact:
                    if prior.get("approved_text") != approved_text or prior.get("revision_request") != revision_request:
                        raise ValueError("verification already decided with a different public-text disposition")
                    if prior.get("approval_basis") != approval_basis:
                        raise ValueError("verification already decided with a different approval basis")
                    if (
                        prior.get("change_reviews") != change_reviews
                        or prior.get("prior_approval_review") != prior_approval_review
                    ):
                        raise ValueError("verification already decided with a different amendment review")
                    if inherited and prior.get("premise_reviews") != premise_reviews:
                        raise ValueError("verification already decided with different inherited-premise reviews")
                    if prior.get("recovery_review") != recovery_review:
                        raise ValueError("verification already decided with a different active-gap review")
                    return prior
                return self._decode(previous)
            verdict_id = _id("D")
            self.db.execute(
                "INSERT INTO verdicts VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (verdict_id, task_id, finding["id"], finding["revision"], *fields),
            )
            self.db.execute("INSERT INTO verdict_absence VALUES (?,?)", (verdict_id, _json(premises)))
            if shared:
                self.db.execute(
                    "INSERT INTO verdict_inferences (verdict_id,inferences,body_inferences) VALUES (?,?,?)",
                    (verdict_id, _json(inferences), _json(body_inferences)),
                )
            if recovery_review is not None:
                self.db.execute(
                    "INSERT INTO verdict_recovery_reviews VALUES (?,?)", (verdict_id, _json(recovery_review))
                )
            if exact and verdict in {"accept", "revise"}:
                revision_json = _json(revision_request) if revision_request is not None else None
                self.db.execute(
                    "INSERT INTO verdict_public_text VALUES (?,?,?)", (verdict_id, approved_text, revision_json)
                )
            if requires_basis:
                self.db.execute("INSERT INTO verdict_approval_basis VALUES (?,?)", (verdict_id, _json(approval_basis)))
            if amendment:
                self.db.execute(
                    "INSERT INTO verdict_amendments VALUES (?,?,?)",
                    (
                        verdict_id,
                        _json(change_reviews) if change_reviews is not None else None,
                        _json(prior_approval_review) if prior_approval_review is not None else None,
                    ),
                )
            if inherited and verdict == "needs_evidence":
                self.db.execute(
                    "INSERT INTO verdict_premises (verdict_id,known_original_ids) VALUES (?,?)",
                    (verdict_id, _json(self._known_original_ids(task))),
                )
            if premise_reviews is not None:
                self.db.execute(
                    "INSERT INTO verdict_premises (verdict_id,reviews) VALUES (?,?)",
                    (verdict_id, _json(premise_reviews)),
                )
            self.db.execute("UPDATE verifications SET status=? WHERE id=?", (verdict, task_id))
            self.db.execute("UPDATE findings SET state=? WHERE id=?", (verdict, finding["id"]))
            if verdict == "accept":
                if amendment and not (amendment_context["approved_baseline"] or {}).get("published"):
                    self.db.execute(
                        "INSERT INTO finding_amendment_approvals (finding_id,approval_id) VALUES (?,?) "
                        "ON CONFLICT(finding_id) DO UPDATE SET approval_id=excluded.approval_id",
                        (finding["id"], verdict_id),
                    )
                # A correction can still reach a closed or changed PR. Keep its intent
                # available until its receipt allows the replacement approval to proceed.
                if not self._pending_correction(old):
                    self._intend_accepted_publication(finding, verdict_id)
            elif amendment:
                if prior_approval_review and prior_approval_review["disposition"] == "invalidate":
                    if amendment_context["approved_baseline"]["published"]:
                        self.db.execute(
                            "UPDATE finding_amendment_approvals SET approval_id=NULL,correction_id=? "
                            "WHERE finding_id=?",
                            (verdict_id, finding["id"]),
                        )
                        self.db.execute(
                            "UPDATE outbox SET finding_revision=?,verdict_id=?,approved_payload=?,body=NULL,"
                            "status='intended' WHERE finding_id=?",
                            (finding["revision"], verdict_id, _json(finding["claim"]), finding["id"]),
                        )
                    else:
                        self.db.execute(
                            "UPDATE finding_amendment_approvals SET approval_id=NULL WHERE finding_id=?",
                            (finding["id"],),
                        )
            elif verdict == "reject":
                if old and old["remote_id"]:
                    self.db.execute(
                        "UPDATE outbox SET finding_revision=?,verdict_id=?,body=NULL,status='intended' "
                        "WHERE finding_id=?",
                        (finding["revision"], verdict_id, finding["id"]),
                    )
                elif old:
                    self.db.execute("DELETE FROM outbox WHERE finding_id=?", (finding["id"],))
            elif verdict in {"needs_evidence", "revise"} and old:
                if old["remote_id"] and old["last_delivered_body"]:
                    self.db.execute(
                        "UPDATE outbox SET finding_revision=?,verdict_id=?,approved_payload=?,body=NULL,"
                        "status='intended' WHERE finding_id=?",
                        (finding["revision"], verdict_id, _json(finding["claim"]), finding["id"]),
                    )
                elif not old["remote_id"]:
                    self.db.execute("DELETE FROM outbox WHERE finding_id=?", (finding["id"],))
        return self.get_verdict(verdict_id)

    def _require_editorial_check(
        self, task, amendment, premise_reviews, prior_approval_review, sources, approval_basis, *, has_title
    ) -> None:
        removed = [review for review in premise_reviews or [] if review["disposition"] == "dependency_removed"]
        if removed:
            target = "candidate"
            units = amendment["candidate_units"]
            unit_citations = [
                {
                    "premise_id": review["premise_id"],
                    "prior_affected_text": review["affected_text"],
                    "citations": {unit["unit_id"]: unit["source_ids"] for unit in review["unit_reviews"]},
                }
                for review in removed
            ]
        elif (prior_approval_review or {}).get("disposition") == "retain":
            target = "approved_baseline"
            units = [
                {"unit_id": f"baseline:{index}", "text": text}
                for index, text in enumerate(_public_text_units(amendment["approved_baseline"]["text"]), 1)
            ]
            unit_citations = [{"source_ids": prior_approval_review["source_ids"]}]
        else:
            return
        premise_fields = ("premise_id", "missing_fact", "recovery_condition")
        check = EditorialCheck(
            {
                "target": target,
                "finding_id": task["finding_id"],
                "finding_revision": task["finding_revision"],
                "verification_id": task["id"],
                "units": units,
                "inherited_premises": [
                    {key: premise[key] for key in premise_fields} for premise in amendment["inherited_premises"]
                ],
                "unit_citations": unit_citations,
                **({"independent_units": True} if self.binding.independent_work else {}),
                "originals": [
                    {**source, "content": source["content"].decode("utf-8")}
                    for _, source in sorted(sources.items())
                    if _is_original_material(source)
                ],
            }
        )
        if removed and self.binding.paragraph_editorial_public_text:
            mechanism_ids = [*approval_basis["trigger_source_ids"], *approval_basis["limiting_source_ids"]]
            self._require_paragraph_editorial_checks(check.paragraphs(mechanism_ids, has_title=has_title))
            return
        if removed and self.binding.focused_editorial_public_text:
            selected = self._editorial_result(check.selection())
            mechanism_ids = [*approval_basis["trigger_source_ids"], *approval_basis["limiting_source_ids"]]
            check = check.focused_check(selected, mechanism_ids)
        result = self._editorial_result(check)
        if result["verdict"] != "supported":
            raise EditorialTextWithheldError(check, result)

    def _require_paragraph_editorial_checks(self, paragraphs: Iterator[EditorialCheck]) -> None:
        objections = []
        gaps = []
        unresolved = []
        for check in paragraphs:
            if (objections or gaps) and check.task["paragraph_id"] == "title":
                break
            if check.independent_units and self._editorial_turn(check, "editorial_halt"):
                self._require_editorial_delivery(check)
                stored = self._editorial_unit_receipts(check)
                accepted_ids, pending_ids = self._editorial_unit_status(check, stored)
                if not pending_ids:
                    raise ValueError("completed editorial units cannot be marked unresolved")
                unresolved.append((check, pending_ids))
                result = {"unit_reviews": [stored[unit_id]["review"] for unit_id in accepted_ids]}
                check.validate_unit_reviews(result["unit_reviews"])
            else:
                result = self._editorial_result(check)
            conflicts = check.non_assertive_binding_conflicts(result)
            if conflicts:
                raise EditorialTextWithheldError(
                    check,
                    {
                        "verdict": BINDING_GAP,
                        "reason": "The signed graph links evidence to a unit classified as non-assertive.",
                        "objections": conflicts,
                    },
                )
            rows = {row["unit_id"]: row for row in result["unit_reviews"]}
            for unit in check.task["units"]:
                row = rows.get(unit["unit_id"])
                if row is None:
                    continue
                if row["verdict"] in {"revise", "needs_evidence"}:
                    objections.append((check, row))
                if row["verdict"] == BINDING_GAP:
                    gaps.append((check, row))
        if objections:
            check, row = max(
                objections,
                key=lambda objection: (bool(objection[1]["premise_ids"]), objection[1]["verdict"] == "revise"),
            )
            raise EditorialTextWithheldError(check, check.objection(row))
        if gaps:
            check, row = gaps[0]
            raise EditorialTextWithheldError(check, {"verdict": row["verdict"], "objections": [row for _, row in gaps]})
        if unresolved:
            raise EditorialUnitsUnresolvedError(
                unresolved[0][0],
                [
                    {
                        "editorial_session_id": check.session_id,
                        "paragraph_id": check.task["paragraph_id"],
                        "pending_unit_ids": pending_ids,
                    }
                    for check, pending_ids in unresolved
                ],
            )

    def _editorial_turn(self, check: EditorialCheck, event: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT payload FROM turns WHERE id=? AND session_id=?",
            (check.session_id + ":" + event, check.session_id),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def _require_editorial_delivery(self, check: EditorialCheck) -> None:
        if set(self.delivered_sources(check.session_id)) != set(check.evidence_ids):
            raise ValueError("editorial check lacks independent original delivery")

    def _editorial_result(self, check: EditorialCheck) -> dict[str, Any]:
        turn = self._editorial_turn(check, "complete")
        if not turn:
            raise EditorialCheckRequiredError(check)
        self._require_editorial_delivery(check)
        result = turn["result"]
        check.validate(result)
        if check.independent_units:
            stored = self._editorial_unit_receipts(check)
            accepted_ids, pending_ids = self._editorial_unit_status(check, stored)
            if pending_ids or result["unit_reviews"] != [stored[unit_id]["review"] for unit_id in accepted_ids]:
                raise ValueError("editorial completion requires all individually signed units")
        return result

    @staticmethod
    def _editorial_evidence(sources):
        originals, literal_checks = [], []
        for source_id, source in sorted(sources.items()):
            if _is_original_material(source):
                originals.append({**source, "content": source["content"].decode("utf-8")})
            elif source["metadata"].get("metadata", {}).get("check_type") == "closed-text-1":
                proof = json.loads(source["content"])
                literal_checks.append(
                    {
                        "source_id": source_id,
                        "sha256": source["sha256"],
                        "side": source["snapshot_side"],
                        **{key: proof[key] for key in ("glob", "literal", "complete", "case_sensitive")},
                        "match_count": len(proof["matches"]),
                        "file_count": len(proof["files"]),
                    }
                )
        return originals, literal_checks

    def _require_shared_inference_check(
        self,
        task,
        verdict,
        text,
        amendment,
        sources,
        inferences,
        body_inferences,
        fields,
        *,
        has_title,
        editorial_disposition,
        allow_body_alignment,
    ) -> None:
        baseline = amendment["approved_baseline"]
        prior = fields.get("prior_approval_review") or {}
        target = (
            "candidate"
            if verdict == "accept"
            else "approved_baseline"
            if prior.get("disposition") == "retain"
            else None
        )
        units = (
            amendment["candidate_units"]
            if target == "candidate"
            else amendment.get("baseline_units", [])
            if target
            else []
        )
        if target == "approved_baseline":
            has_title = bool(
                self.get_finding_revision(task["finding_id"], baseline["finding_revision"])["claim"].get("title")
            )
        originals, literal_checks = self._editorial_evidence(sources)
        evidence_ids = {source["id"] for source in originals} | {source["source_id"] for source in literal_checks}
        uses = inference_uses(fields, inferences)
        validate_inferences(inferences, body_inferences, uses, units, sources, evidence_ids)
        check_premises = bool(target and self.binding.decisive_premise_public_text)
        if check_premises and not any(row["inference_ids"] for row in body_inferences):
            raise ValueError(
                "body_inferences must link at least one exact assertion in the public text to its evidence"
            )
        condition_objections = (
            {"allow_condition_objections": True}
            if check_premises and self.binding.condition_objection_public_text
            else {}
        )
        nodes = {item["inference_id"]: item for item in inferences}
        if verdict == "accept":
            basis = fields["approval_basis"]["reachable_trigger"]
            if not any(_is_pinned_original(sources[sid]) for sid in nodes[basis]["source_ids"]):
                raise ValueError(
                    "approval_basis.reachable_trigger requires a linked inference with pinned original code"
                )
            for premise in fields.get("premise_reviews") or []:
                if (
                    premise["disposition"] == "supported"
                    and premise["source_id"] not in nodes[premise["reason"]]["source_ids"]
                ):
                    raise ValueError(
                        f"premise {premise['premise_id']} requires its inference to cite "
                        "the source of the exact proof excerpt"
                    )
        if editorial_disposition:
            return
        identity = {
            "finding_id": task["finding_id"],
            "finding_revision": task["finding_revision"],
            "verification_id": task["id"],
        }
        disputes = [
            {key: item[key] for key in ("premise_id", "missing_fact", "recovery_condition")}
            for item in amendment["inherited_premises"]
        ]
        recovery_review = fields.get("recovery_review")
        if recovery_review:
            recovery = self.verification_recovery(task["id"])
            recovery_review = {
                **recovery_review,
                **{
                    key: recovery[key]
                    for key in ("missing_fact", "recovery_condition", "disputed_premise", "revision_request")
                    if key in recovery
                },
            }
        check = EditorialCheck(
            {
                **identity,
                "target": "inferences",
                "phase": SHARED_INFERENCE_CHECK,
                "verdict": verdict,
                "public_text": text,
                "approved_baseline_text": baseline["text"] if baseline else None,
                "inferences": inferences,
                "uses": uses,
                "obligations": {
                    "changes": amendment["changes"],
                    "inherited_premises": disputes,
                    **({"recovery_review": recovery_review} if recovery_review else {}),
                    **{
                        key: fields[key]
                        for key in (
                            "approval_basis",
                            "change_reviews",
                            "premise_reviews",
                            "prior_approval_review",
                            "absence_claims",
                            "revision_request",
                        )
                    },
                },
                "originals": originals,
                "literal_checks": literal_checks,
                **(
                    {"units": units, "body_inferences": body_inferences, "allow_body_alignment": allow_body_alignment}
                    if target and self.binding.body_alignment_public_text
                    else {}
                ),
                **({"check_decisive_premises": True} if check_premises else {}),
                **condition_objections,
            }
        )
        result = self._editorial_result(check)
        if result["verdict"] != "supported":
            raise EditorialTextWithheldError(check, result)
        if target:
            paragraph = EditorialCheck(
                {
                    **identity,
                    "target": target,
                    "units": units,
                    "inferences": inferences,
                    "body_inferences": body_inferences,
                    "disputes": disputes,
                    "originals": originals,
                    "literal_checks": literal_checks,
                    **(
                        {"independent_units": True, "signed_graph_session_id": check.session_id}
                        if self.binding.independent_work
                        else {}
                    ),
                    **({"condition_bindings": result["condition_bindings"]} if check_premises else {}),
                    **condition_objections,
                }
            )
            mechanism_ids = (
                fields["approval_basis"]["trigger_source_ids"] if target == "candidate" else prior["source_ids"]
            )
            self._require_paragraph_editorial_checks(
                paragraph.inference_paragraphs(
                    mechanism_ids, has_title=has_title, complete_envelope=self.binding.body_alignment_public_text
                )
            )

    def _require_decision_reason_check(self, task, verdict, text, baseline, sources, fields) -> None:
        assessed = operative_fields(fields)
        if not assessed:
            return
        originals, literal_checks = self._editorial_evidence(sources)
        check = EditorialCheck(
            {
                "target": "decision_reason",
                "phase": DECISION_REASON_CHECK,
                "finding_id": task["finding_id"],
                "finding_revision": task["finding_revision"],
                "verification_id": task["id"],
                "verdict": verdict,
                "public_text": text,
                "approved_baseline_text": baseline["text"] if baseline else None,
                "fields": assessed,
                "originals": originals,
                "literal_checks": literal_checks,
            }
        )
        result = self._editorial_result(check)
        if result["verdict"] != "supported":
            raise EditorialTextWithheldError(check, result)

    def pause_verification(self, task_id: str) -> None:
        with self._tx():
            self.db.execute("UPDATE verifications SET status='paused' WHERE id=? AND status='open'", (task_id,))

    def get_outbox(self, finding_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT o.*,c.retry_not_before FROM outbox o LEFT JOIN delivery_cooldowns c USING(finding_id) "
            "WHERE o.finding_id=?",
            (finding_id,),
        ).fetchone()
        return self._outbox_view(row) if row else None

    def _outbox_view(self, row: sqlite3.Row) -> dict[str, Any]:
        result = self._decode(row)
        if self._pending_correction(result):
            approval = self.db.execute(
                "SELECT v.id AS verdict_id,v.finding_revision FROM verdicts AS v "
                "JOIN findings AS f ON f.id=v.finding_id AND f.revision=v.finding_revision "
                "WHERE f.id=? AND v.verdict='accept' AND f.state='accept'",
                (result["finding_id"],),
            ).fetchone()
            if approval:
                result["deferred_approval"] = dict(approval)
        return result

    def list_outbox(self) -> list[dict[str, Any]]:
        return [
            self._outbox_view(row)
            for row in self.db.execute(
                "SELECT o.*,c.retry_not_before FROM outbox o LEFT JOIN delivery_cooldowns c USING(finding_id) "
                "ORDER BY o.rowid"
            )
        ]

    def _current_outbox(self, finding_id: str, finding_revision: int, verdict_id: str | None) -> dict[str, Any]:
        item = self.get_outbox(finding_id)
        finding = self.get_finding(finding_id)
        if item is None or item["finding_revision"] != finding_revision:
            raise ValueError("stale or absent accepted outbox")
        if verdict_id is not None and item["verdict_id"] != verdict_id:
            raise ValueError("outbox verdict changed")
        if finding["revision"] == finding_revision and (
            finding["state"] == "accept" or (finding["state"] in CORRECTION_VERDICTS and item["remote_id"])
        ):
            return item
        # An authoritative notice about an earlier public comment can still be
        # sent while the revised draft is under verification.
        if (
            self.binding.exact_public_text
            and finding["revision"] > finding_revision
            and item["remote_id"]
            and self.get_verdict(item["verdict_id"])["verdict"] in CORRECTION_VERDICTS
        ):
            return item
        raise ValueError("stale or absent accepted outbox")

    def freeze_outbox(
        self, finding_id: str, finding_revision: int, body: str, *, verdict_id: str | None = None
    ) -> dict[str, Any]:
        _nonempty(body, "body")
        with self._tx():
            item = self._current_outbox(finding_id, finding_revision, verdict_id)
            if item["body"] is not None and item["body"] != body:
                raise ValueError("body already frozen")
            self.db.execute("UPDATE outbox SET body=? WHERE finding_id=?", (body, finding_id))
            return {**item, "body": body}

    def transition_outbox(
        self,
        finding_id: str,
        finding_revision: int,
        expected_status: str,
        status: str,
        remote_id: int | None = None,
        retry_not_before: float | None = None,
        *,
        verdict_id: str | None = None,
    ) -> dict[str, Any]:
        if status not in {"intended", "delivered", "uncertain", "head_changed"}:
            raise ValueError("invalid outbox status")
        if remote_id is not None and (not isinstance(remote_id, int) or isinstance(remote_id, bool) or remote_id <= 0):
            raise ValueError("invalid remote comment id")
        if retry_not_before is not None and (
            expected_status != "uncertain"
            or status != "intended"
            or isinstance(retry_not_before, bool)
            or not isinstance(retry_not_before, (int, float))
            or not math.isfinite(retry_not_before)
            or retry_not_before <= 0
        ):
            raise ValueError("invalid retry cooldown")
        with self._tx():
            item = self._current_outbox(finding_id, finding_revision, verdict_id)
            if item["status"] != expected_status:
                raise ValueError("outbox status changed")
            if expected_status == "intended" and status == "uncertain":
                if item["retry_not_before"] is not None and item["retry_not_before"] > time.time():
                    raise ValueError("delivery retry cooldown active")
                self.db.execute("DELETE FROM delivery_cooldowns WHERE finding_id=?", (finding_id,))
            if retry_not_before is not None:
                self.db.execute(
                    "INSERT INTO delivery_cooldowns VALUES (?,?) ON CONFLICT(finding_id) "
                    "DO UPDATE SET retry_not_before=MAX(retry_not_before,excluded.retry_not_before)",
                    (finding_id, retry_not_before),
                )
            if status == "delivered" and not (remote_id or item["remote_id"]):
                raise ValueError("delivered requires remote comment id")
            if status == "delivered" and not item["body"]:
                raise ValueError("delivered requires frozen body")
            if remote_id and item["remote_id"] and remote_id != item["remote_id"]:
                raise ValueError("remote comment id changed")
            self.db.execute(
                "UPDATE outbox SET status=?,remote_id=COALESCE(?,remote_id), "
                "last_delivered_body=CASE WHEN (?='delivered' OR (?='head_changed' AND ? IS NOT NULL)) "
                "AND COALESCE(?,remote_id) IS NOT NULL AND body IS NOT NULL "
                "THEN body ELSE last_delivered_body END WHERE finding_id=?",
                (status, remote_id, status, status, remote_id, remote_id, finding_id),
            )
            confirmed = status == "delivered" or (status == "head_changed" and remote_id is not None)
            if self.binding.amendment_public_text and confirmed and item["body"]:
                decision = self.get_verdict(item["verdict_id"])
                if decision["verdict"] == "accept":
                    self.db.execute(
                        "UPDATE finding_amendment_approvals SET approval_id=?,public_approval_id=?,"
                        "receipt_verdict_id=?,receipt_status=?,correction_id=NULL WHERE finding_id=?",
                        (decision["id"], decision["id"], decision["id"], status, finding_id),
                    )
                else:
                    self.db.execute(
                        "UPDATE finding_amendment_approvals SET receipt_verdict_id=?,receipt_status=? "
                        "WHERE finding_id=?",
                        (decision["id"], status, finding_id),
                    )
                    deferred = item.get("deferred_approval")
                    if deferred:
                        receipt = self.get_outbox(finding_id)
                        self._intend_accepted_publication(self.get_finding(finding_id), deferred["verdict_id"])
                        return receipt  # type: ignore[return-value]
            return self.get_outbox(finding_id)  # type: ignore[return-value]
