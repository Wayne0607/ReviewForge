from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

PUBLIC_TEXT_CONTRACT = "public-text-1"
PUBLIC_TEXT_ENV = "REVIEWFORGE_DELIVERY_VERDICT_TEXT"
CORRECTION_VERDICTS = frozenset({"reject", "needs_evidence", "revise"})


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
    def exact_public_text(self) -> bool:
        return (
            isinstance(self.model_config, dict)
            and self.model_config.get("verdict_text_contract") == PUBLIC_TEXT_CONTRACT
        )
