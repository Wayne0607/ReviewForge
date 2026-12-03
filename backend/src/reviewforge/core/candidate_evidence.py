"""Durable, snapshot-bound handoff between discovery and independent review.

An intact excerpt proves only its stated range, never repository-wide absence.
Evidence and decisions belong to a particular claim, not its display coordinate.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def claim_digest(finding: Any) -> str:
    value = finding if isinstance(finding, dict) else finding.to_dict()
    return digest(
        {key: value.get(key, "") for key in ("file", "line", "severity", "category", "message", "suggestion")}
    )


def snapshot(state: Any) -> dict[str, str]:
    return {
        "repo": state.repo,
        "head_repo": state.head_repo or state.repo,
        "base_sha": state.base_sha,
        "head_sha": state.head_sha,
    }


def stage_original(session: dict[str, Any], identity: str) -> None:
    """A host read is pending until a successful model request includes it."""
    if identity not in session["presented_ids"]:
        pending = session.setdefault("pending_source_ids", [])
        if identity not in pending:
            pending.append(identity)


def acknowledge_originals(session: dict[str, Any]) -> None:
    """Commit source exposure together with the response consuming the request.

    Native tool batches may contain a read and a verdict. Executing the read
    must not let that same response cite bytes it has never received.
    """
    session["presented_ids"] = list(dict.fromkeys([*session["presented_ids"], *session.pop("pending_source_ids", [])]))


class SourceExcerpt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str = Field(min_length=1)
    sha: str = Field(min_length=1)
    side: Literal["base", "head"]
    path: str = Field(min_length=1)
    start: int = Field(ge=1)
    end: int = Field(ge=0)
    text: str
    sha256: str
    complete: bool

    @model_validator(mode="after")
    def check_content(self):
        # Same identity as discovery_context.source_record; completeness is a
        # receipt property, not a claim that the entire file/domain was read.
        original = self.model_dump(exclude={"sha256", "complete"})
        if digest(original) != self.sha256:
            raise ValueError("source content/identity mismatch")
        if self.complete and (not self.text.strip() or self.end < self.start):
            raise ValueError("complete source needs a nonempty intact range")
        return self


class EvidencePacket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    snapshot: dict[str, str]
    claim_sha256: str
    origin: str = ""
    sources: dict[str, SourceExcerpt] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_sources(self):
        if set(self.snapshot) != {"repo", "head_repo", "base_sha", "head_sha"} or not all(self.snapshot.values()):
            raise ValueError("evidence needs fixed base/head and repository binding")
        for identity, source in self.sources.items():
            expected_repo = self.snapshot["repo" if source.side == "base" else "head_repo"]
            if source.repo != expected_repo or source.sha != self.snapshot[source.side + "_sha"]:
                raise ValueError("source belongs to another repository/snapshot")
            if identity != "source_" + source.sha256[:24]:
                raise ValueError("source id does not match its original")
        return self


class Citation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str = Field(min_length=1)
    start_line: int | None = Field(default=None, ge=1, description="Original one-based line, within this source")
    end_line: int | None = Field(default=None, ge=1, description="Inclusive original line, within this source")
    quote: str = Field(default="", description="Optional verbatim alternative to the line range; no ellipses")


class CandidateDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Literal["confirmed", "refuted", "needs_evidence", "error", "duplicate", "withheld"]
    stage: str
    reason: str = Field(min_length=1)
    claim_sha256: str
    evidence_sha256: str
    presented_ids: list[str] = Field(default_factory=list)
    deferred_ids: list[str] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)
    representative_id: str = ""


def packet_for(finding: Any, state: Any, sources: dict[str, Any] | None = None, *, origin: str = "") -> dict:
    return EvidencePacket(
        snapshot=snapshot(state), claim_sha256=claim_digest(finding), sources=sources or {}, origin=origin
    ).model_dump()


def check_packet(finding: Any, state: Any) -> EvidencePacket:
    packet = EvidencePacket.model_validate(finding.evidence)
    if packet.snapshot != snapshot(state) or packet.claim_sha256 != claim_digest(finding):
        raise ValueError("candidate, original evidence and current snapshot are not the same revision")
    return packet


def check_approval(finding: Any, state: Any) -> None:
    """Last boundary before an external comment; a previous tag is not proof."""
    check_packet(finding, state)
    decision = CandidateDecision.model_validate(finding.assessment)
    if (
        decision.outcome != "confirmed"
        or decision.claim_sha256 != claim_digest(finding)
        or decision.evidence_sha256 != digest(finding.evidence)
    ):
        raise ValueError("publication has no approval for this exact candidate/evidence revision")


def decision_for(finding: Any, outcome: str, stage: str, reason: str, **kwargs) -> dict:
    return CandidateDecision(
        outcome=outcome,
        stage=stage,
        reason=reason,
        claim_sha256=claim_digest(finding),
        evidence_sha256=digest(finding.evidence),
        **kwargs,
    ).model_dump()


def project_packet(packet: EvidencePacket, *, max_chars: int = 24000) -> tuple[str, list[str], list[str]]:
    """Deliver whole originals; never turn a clipped prefix into a proof.

    Cross-file originals precede overlapping excerpts of the same path. All
    deferred receipts remain in the host packet and can be read by exact ID.
    """
    chosen: dict[str, dict] = {}
    deferred = []
    pending = list(packet.sources.items())
    seen: set[tuple[str, str]] = set()
    order = []
    while pending:
        for index, (identity, source) in enumerate(pending):
            key = (source.path, source.side)
            if key not in seen:
                break
        identity, source = pending.pop(index)
        seen.add((source.path, source.side))
        order.append((identity, source))
    for identity, source in order:
        candidate = {**chosen, identity: source.model_dump()}
        text = json.dumps(candidate, ensure_ascii=False)
        if source.complete and len(text) <= max_chars:
            chosen = candidate
        else:
            deferred.append(identity)
    return json.dumps(chosen, ensure_ascii=False), list(chosen), deferred


def _normalize_quote(text: str) -> str:
    text = "\n".join(re.sub(r"^\s*\d+\s*:\s?", "", line) for line in text.splitlines())
    return re.sub(r"\s+", " ", text).strip()


def quote_in_source(quote: str, source: SourceExcerpt) -> bool:
    normalized = _normalize_quote(quote)
    return source.complete and bool(normalized) and normalized in _normalize_quote(source.text)


def resolve_citation(citation: Citation, source: SourceExcerpt) -> Citation:
    """Let the host quote its immutable original instead of making a model copy it.

    A range is resolved only within the actual intact excerpt. Disjoint facts
    require separate citations, and an optional quote must still match the range.
    """
    if not source.complete:
        raise ValueError("citation needs an intact original")
    if citation.start_line is not None or citation.end_line is not None:
        first, last = citation.start_line, citation.end_line
        rows = source.text.splitlines()
        actual_end = min(source.end, source.start + len(rows) - 1)
        if first is None or last is None or first < source.start or last > actual_end or first > last:
            raise ValueError(f"citation range must be within delivered lines {source.start}-{actual_end}")
        text = "\n".join(rows[first - source.start : last - source.start + 1])
        if not text.strip():
            raise ValueError("citation range contains no original content")
        if citation.quote and _normalize_quote(citation.quote) not in _normalize_quote(text):
            raise ValueError("optional quote does not match the cited line range")
        return citation.model_copy(update={"quote": text})
    if not quote_in_source(citation.quote, source):
        raise ValueError("use source_id and start_line/end_line, or a nonempty contiguous verbatim quote")
    return citation
