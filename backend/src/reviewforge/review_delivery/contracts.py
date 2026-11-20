from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

PUBLIC_TEXT_CONTRACT = "public-text-1"
GROUNDED_PUBLIC_TEXT_CONTRACT = "public-text-2"
GROUNDED_REVISION_PUBLIC_TEXT_CONTRACT = "public-text-3"
AMENDMENT_PUBLIC_TEXT_CONTRACT = "public-text-4"
INHERITED_PREMISE_PUBLIC_TEXT_CONTRACT = "public-text-5"
EDITORIAL_PUBLIC_TEXT_CONTRACT = "public-text-6"
FOCUSED_EDITORIAL_PUBLIC_TEXT_CONTRACT = "public-text-7"
PARAGRAPH_EDITORIAL_PUBLIC_TEXT_CONTRACT = "public-text-8"
DECISION_REASON_PUBLIC_TEXT_CONTRACT = "public-text-9"
SHARED_INFERENCE_PUBLIC_TEXT_CONTRACT = "public-text-10"
BODY_ALIGNMENT_PUBLIC_TEXT_CONTRACT = "public-text-11"
RECOVERY_PROOF_PUBLIC_TEXT_CONTRACT = "public-text-12"
DECISIVE_PREMISE_PUBLIC_TEXT_CONTRACT = "public-text-13"
CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT = "public-text-14"
PARAGRAPH_EDITORIAL_PUBLIC_TEXT_CONTRACTS = frozenset(
    {
        PARAGRAPH_EDITORIAL_PUBLIC_TEXT_CONTRACT,
        DECISION_REASON_PUBLIC_TEXT_CONTRACT,
        SHARED_INFERENCE_PUBLIC_TEXT_CONTRACT,
        BODY_ALIGNMENT_PUBLIC_TEXT_CONTRACT,
        RECOVERY_PROOF_PUBLIC_TEXT_CONTRACT,
        DECISIVE_PREMISE_PUBLIC_TEXT_CONTRACT,
        CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT,
    }
)
EDITORIAL_PUBLIC_TEXT_CONTRACTS = frozenset(
    {EDITORIAL_PUBLIC_TEXT_CONTRACT, FOCUSED_EDITORIAL_PUBLIC_TEXT_CONTRACT, *PARAGRAPH_EDITORIAL_PUBLIC_TEXT_CONTRACTS}
)
INHERITED_PREMISE_PUBLIC_TEXT_CONTRACTS = frozenset(
    {INHERITED_PREMISE_PUBLIC_TEXT_CONTRACT, *EDITORIAL_PUBLIC_TEXT_CONTRACTS}
)
AMENDMENT_PUBLIC_TEXT_CONTRACTS = INHERITED_PREMISE_PUBLIC_TEXT_CONTRACTS | {AMENDMENT_PUBLIC_TEXT_CONTRACT}
GROUNDED_REVISION_PUBLIC_TEXT_CONTRACTS = frozenset(
    {GROUNDED_REVISION_PUBLIC_TEXT_CONTRACT, *AMENDMENT_PUBLIC_TEXT_CONTRACTS}
)
GROUNDED_PUBLIC_TEXT_CONTRACTS = GROUNDED_REVISION_PUBLIC_TEXT_CONTRACTS | {GROUNDED_PUBLIC_TEXT_CONTRACT}
PUBLIC_TEXT_CONTRACTS = GROUNDED_PUBLIC_TEXT_CONTRACTS | {PUBLIC_TEXT_CONTRACT}
PUBLIC_TEXT_ENV = "REVIEWFORGE_DELIVERY_VERDICT_TEXT"
WORKFLOW_ENV = "REVIEWFORGE_DELIVERY_WORKFLOW"
INDEPENDENT_WORKFLOW = "independent-work-1"
REVISION_SESSION_PREFIX = "revision_"
CORRECTION_VERDICTS = frozenset({"reject", "needs_evidence", "revise"})
REVISION_REQUEST_FIELDS = ("affected_text", "counterexample", "revision_direction")


def binding_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def delivery_kernel_digest() -> str:
    return binding_digest(
        {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(Path(__file__).parent.glob("*.py"))
        }
    )


class FindingRevisionConflictError(ValueError):
    def __init__(self, finding: dict[str, Any]):
        self.current_finding = {
            "finding_id": finding["id"],
            "finding_revision": finding["revision"],
            "state": finding["state"],
        }
        super().__init__(
            f"stale finding revision: {finding['id']} is at revision {finding['revision']} ({finding['state']})"
        )


def render_public_text(claim: dict[str, Any]) -> str:
    """Render the finding Markdown shared by verification and publication."""
    body_keys = ("body", "statement", "trigger", "impact")
    if not isinstance(claim, dict) or not claim or set(claim) - {"title", *body_keys}:
        raise ValueError("approved claim cannot be rendered without losing fields")
    if any(not isinstance(value, str) or not value.strip() for value in claim.values()):
        raise ValueError("approved claim contains an unrenderable field")
    if not any(key in claim for key in body_keys):
        raise ValueError("approved claim has no description")
    parts = [f"**{claim['title']}**"] if "title" in claim else []
    parts.extend(claim[key] for key in body_keys if key in claim)
    return "\n\n".join(parts)


@dataclass(frozen=True)
class Binding:
    """Frozen identity of one review and its immutable source environment."""

    run_id: str
    repo: str
    pr_number: int
    base_sha: str
    head_sha: str
    source_environment: Any
    model_config: Any

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def independent_work(self) -> bool:
        return (
            isinstance(self.model_config, dict) and self.model_config.get("workflow_contract") == INDEPENDENT_WORKFLOW
        )

    @property
    def verdict_text_contract(self) -> str | None:
        profile = self.model_config.get("verdict_text_contract") if isinstance(self.model_config, dict) else None
        return profile if isinstance(profile, str) else None

    @property
    def exact_public_text(self) -> bool:
        return self.verdict_text_contract in PUBLIC_TEXT_CONTRACTS

    @property
    def grounded_public_text(self) -> bool:
        return self.verdict_text_contract in GROUNDED_PUBLIC_TEXT_CONTRACTS

    @property
    def grounded_revision(self) -> bool:
        return self.verdict_text_contract in GROUNDED_REVISION_PUBLIC_TEXT_CONTRACTS

    @property
    def amendment_public_text(self) -> bool:
        return self.verdict_text_contract in AMENDMENT_PUBLIC_TEXT_CONTRACTS

    @property
    def inherited_premises(self) -> bool:
        return self.verdict_text_contract in INHERITED_PREMISE_PUBLIC_TEXT_CONTRACTS

    @property
    def editorial_public_text(self) -> bool:
        return self.verdict_text_contract in EDITORIAL_PUBLIC_TEXT_CONTRACTS

    @property
    def focused_editorial_public_text(self) -> bool:
        return self.verdict_text_contract == FOCUSED_EDITORIAL_PUBLIC_TEXT_CONTRACT

    @property
    def paragraph_editorial_public_text(self) -> bool:
        return self.verdict_text_contract in PARAGRAPH_EDITORIAL_PUBLIC_TEXT_CONTRACTS

    @property
    def decision_reason_public_text(self) -> bool:
        return self.verdict_text_contract == DECISION_REASON_PUBLIC_TEXT_CONTRACT

    @property
    def shared_inference_public_text(self) -> bool:
        return self.verdict_text_contract in {
            SHARED_INFERENCE_PUBLIC_TEXT_CONTRACT,
            BODY_ALIGNMENT_PUBLIC_TEXT_CONTRACT,
            RECOVERY_PROOF_PUBLIC_TEXT_CONTRACT,
            DECISIVE_PREMISE_PUBLIC_TEXT_CONTRACT,
            CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT,
        }

    @property
    def body_alignment_public_text(self) -> bool:
        return self.verdict_text_contract in {
            BODY_ALIGNMENT_PUBLIC_TEXT_CONTRACT,
            RECOVERY_PROOF_PUBLIC_TEXT_CONTRACT,
            DECISIVE_PREMISE_PUBLIC_TEXT_CONTRACT,
            CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT,
        }

    @property
    def recovery_proof_public_text(self) -> bool:
        return self.verdict_text_contract in {
            RECOVERY_PROOF_PUBLIC_TEXT_CONTRACT,
            DECISIVE_PREMISE_PUBLIC_TEXT_CONTRACT,
            CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT,
        }

    @property
    def decisive_premise_public_text(self) -> bool:
        return self.verdict_text_contract in {
            DECISIVE_PREMISE_PUBLIC_TEXT_CONTRACT,
            CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT,
        }

    @property
    def condition_objection_public_text(self) -> bool:
        return self.verdict_text_contract == CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT

    @property
    def revision_request_fields(self) -> tuple[str, ...]:
        if self.grounded_revision:
            return (*REVISION_REQUEST_FIELDS, "narrower_defect", "narrower_source_ids")
        return REVISION_REQUEST_FIELDS
