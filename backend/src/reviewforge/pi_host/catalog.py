"""One tool contract shared by the Python gateway and the Pi SDK."""

from __future__ import annotations

import json
from copy import deepcopy
from importlib.resources import files

from jsonschema import Draft202012Validator

CATALOG = json.loads(files(__package__).joinpath("tool_catalog.json").read_text(encoding="utf-8"))["tools"]


def investigation_catalog() -> list[dict]:
    catalog = deepcopy(CATALOG)
    by_name = {tool["name"]: tool for tool in catalog}
    read = by_name["read_work"]
    read["description"] += " Discovery can page investigations, or read exchange/feedback for one work_id."
    read["parameters"]["properties"]["work_id"] = {"type": "string"}
    read["parameters"]["properties"]["view"]["enum"] += ["investigations", "exchange", "feedback"]
    comparison = {
        name: {"type": "string", "minLength": 1, "maxLength": 800}
        for name in ("trigger", "base_behavior", "head_behavior", "impact")
    }
    question = by_name["save_question"]["parameters"]
    question["properties"]["work_id"] = {"type": "string"}
    question["required"].append("work_id")
    for name in ("submit_candidate", "revise_candidate", "resolve_question"):
        tool = by_name[name]
        tool["description"] += " Include a short causal comparison. State uncertainty explicitly."
        params = tool["parameters"]
        params["properties"]["hypothesis"] = {
            "type": "object",
            "properties": comparison,
            "required": list(comparison),
            "additionalProperties": False,
        }
        if name != "resolve_question":
            params["required"].append("hypothesis")
    revise = by_name["revise_candidate"]
    revise["description"] = (
        "Correct an existing candidate or add materially new delivered evidence after independent feedback. "
        "Copy candidate_id and expected_revision from its feedback entry. The host increments the revision, "
        "returns next_revision, and sends the new draft for independent verification. "
        "Give the specific correction or new fact. An unchanged claim and originals cannot restart verification. "
        "Include a short causal comparison. State uncertainty explicitly."
    )
    params = revise["parameters"]
    params["properties"]["expected_revision"] = {
        **params["properties"].pop("revision"),
        "description": "Revision of the draft being replaced, copied unchanged from feedback. For draft 1 send 1.",
    }
    params["required"][params["required"].index("revision")] = "expected_revision"
    by_name["submit_candidate"]["parameters"]["properties"]["question_key"] = {"type": "string"}
    by_name["submit_candidate"]["description"] += " Optionally hand off an existing question using question_key."
    finish = by_name["finish_review"]
    finish["description"] = (
        "Checkpoint this perspective during initial investigation. During closure, finish it and list necessary gaps. "
        "Only saved work assessments and independent verdicts establish completion."
    )
    catalog.append(
        {
            "name": "record_investigation",
            "description": (
                "Save a work item observation or disposition. Assessed needs original lines for each changed path "
                "on applicable base/head sides. Use observed for partial facts and blocked with the missing fact. "
                "Observation is a short source-grounded fact usable by the other perspective during exchange."
            ),
            "roles": ["discovery"],
            "parameters": {
                "type": "object",
                "properties": {
                    "work_id": {"type": "string"},
                    "outcome": {"enum": ["observed", "assessed", "blocked"]},
                    "reason": {"type": "string", "maxLength": 1200},
                    "observation": {"type": "string", "maxLength": 800},
                    "next_evidence": {"type": "string", "maxLength": 600},
                    "evidence_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 16},
                },
                "required": ["work_id", "outcome", "reason", "evidence_ids"],
                "additionalProperties": False,
            },
        }
    )
    return catalog


CATALOGS = {False: CATALOG, True: investigation_catalog()}
VALIDATORS = {
    (mode, tool["name"]): Draft202012Validator(tool["parameters"])
    for mode, catalog in CATALOGS.items()
    for tool in catalog
}


def tools_for(role: str, investigation: bool = False) -> list[dict]:
    return [
        {key: tool[key] for key in ("name", "description", "parameters")}
        for tool in CATALOGS[investigation]
        if role in tool["roles"]
    ]


def validate_tool(role: str, name: str, args: dict, investigation: bool = False) -> None:
    if name not in {tool["name"] for tool in tools_for(role, investigation)}:
        raise ValueError("tool is unavailable for this session role")
    error = next(VALIDATORS[investigation, name].iter_errors(args), None)
    if error:
        location = ".".join(map(str, error.path)) or "arguments"
        # The validator's full message can echo untrusted argument content.
        raise ValueError("tool arguments violate the advertised schema at " + location)
