"""Typed private assessments and admission forecasts for bounded discovery.

An assessment records the model's own judgement; empty lists are legitimate.
It does not manufacture candidates from reads or relax publication checks.
"""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, Field


class DiscoveryCandidate(BaseModel):
    file: str = Field(description="Changed file anchoring the introduced defect")
    line: int = Field(ge=0, description="One-based changed-code anchor; 0 only for a file-level issue")
    severity: Literal["info", "warning", "error"] = "warning"
    category: str = Field(default="correctness", max_length=50)
    message: str = Field(min_length=1, description="Concrete trigger, incorrect behavior and user-visible impact")
    suggestion: str = ""
    confidence: float = Field(default=0.5, ge=0, le=1)


class DiscoveryProposal(BaseModel):
    key: str = Field(min_length=1, description="Stable private identity for this specific defect")
    candidate: DiscoveryCandidate
    evidence_ids: list[str] = Field(description="Source IDs actually delivered to this session", min_length=1)


class DiscoveryHypothesis(BaseModel):
    key: str = Field(min_length=1)
    question: str = Field(min_length=1, description="Specific possible defect and the condition still to check")
    next_evidence: str = Field(default="", description="Concrete caller, contract or execution path needed next")


def request_characters(chat, tools) -> int:
    characters = sum(len(str(m.content)) + len(json.dumps(getattr(m, "tool_calls", []))) for m in chat)
    # Go forwards native reasoning history too. Empty visible content does
    # not make an 8k-token reasoning response free in the next input.
    characters += sum(len(str(getattr(m, "additional_kwargs", {}).get("reasoning_content") or "")) for m in chat)
    characters += sum(len(str(call.get("args") or "")) for m in chat for call in getattr(m, "invalid_tool_calls", []))
    characters += sum(len(json.dumps(t.args_schema.model_json_schema())) for t in tools)
    return max(1, characters)


def forecast_input(chat, tools, session) -> int:
    """Forecast, not a tokenizer or a claim of known provider usage."""
    characters = request_characters(chat, tools)
    # Calibrate against actual input receipts as history grows. Keep a floor
    # for protocol overhead and do not treat cached input as free tokens.
    rate = max(1 / 4, session.get("input_tokens_per_char", 0))
    return int(characters * rate) + 256


def request_phase(session, config, input_tokens: int) -> str:
    remaining = config.max_tokens - session["tokens"]
    # Leave room for another input and a useful assessment within the same
    # configured budget. No extra request is made after actual exhaustion.
    if session["steps"] >= config.max_steps - 1 or remaining <= 2 * (input_tokens + 2048):
        return "closing"
    if session["steps"] == 0 or session["steps"] - session.get("assessment_step", 0) >= 3:
        return "assessment"
    return "investigation"
