"""Bind an independent paragraph judgment to the exact basis for its material claims."""

from __future__ import annotations

from .tools import STR

CONDITION_BINDINGS_PROMPT = """

When signing this proof, include condition_bindings. For each unit whose assertion is expressly
limited by words in the public comment, copy each applicable condition from its exact unit ID
and text. Include conditions within the assertion and earlier conditions that explicitly govern
it, even across paragraphs. List all parts needed for a compound condition. Keep unrelated
conditions and conditions stated only in an inference out of this list. Use [] when there are
no expressed conditions. Your bindings will accompany the paragraph check."""

CONDITION_BINDING_SCOPE_PROMPT = """

A factual statement about what exists or occurs is an assertion to substantiate. Do not turn it
into an assumed condition because a conclusion depends on it. Bind only wording that expressly
limits the assertion being checked. The independent paragraph reviewer can object to a misclassified
binding when withholding the paragraph."""

DECISIVE_PREMISES_PROMPT = """

For each factual unit, identify the premises whose failure would change the conclusion.
For every such premise, include one premise_checks entry with a short premise description
and exactly one basis: original_excerpt (source_id and verbatim original text), or
public_condition (unit_id and verbatim condition actually limiting this assertion). If neither
establishes a necessary premise, use missing: true and withhold support. If a narrower defect
survives, return revise with its exact affected wording, supported alternative and original
code. Otherwise return needs_evidence. A direct code fact can be checked with one decisive
excerpt. Another reviewer's inference is never an original excerpt. For support, use excerpts
from the originals of the unit's linked inferences. Even for an explicitly conditional claim,
quote an original that establishes the consequence and explain in reason why the consequence
follows from those facts under the exact stated conditions. Do not introduce assumptions
that merely make the consequence possible.

For each bound condition of this unit, copy the exact unit_id and text from condition_bindings
into a public_condition entry. If a condition spans several passages, account for each one.
You may add another exact condition when the public wording actually makes it applicable.
For revise, construct the counterexample with all those conditions in force. For each public
condition state the concrete fact of the scenario that satisfies it in application. Exclude
counterexamples that remove any declared condition. If the actual consequence follows under
the stated conditions, support the conditional claim even when a particular deployment's
inputs are unknown. Leave governing_conditions empty or omit it; use premise_checks instead.
Non-assertive and binding_gap rows retain their original shapes."""

CONDITION_OBJECTIONS_PROMPT = """

One exception to copying each signed binding into premise_checks: if a bound phrase does not
actually limit this assertion, you may object to it on a revise or needs_evidence row. In
condition_objections, copy the exact unit_id and text from this row's condition_bindings and
explain in reason why those words do not govern the assertion. A factual assertion to substantiate
cannot become an assumed fact by being bound to itself. Keep the disputed phrase out of
premise_checks.public_condition. Every other signed condition still applies and each revise
counterexample must satisfy them. An objection cannot support the paragraph."""

PUBLIC_CONDITION = {
    "type": "object",
    "properties": {"unit_id": STR, "text": STR},
    "required": ["unit_id", "text"],
    "additionalProperties": False,
}

CONDITION_BINDINGS = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"unit_id": STR, "conditions": {"type": "array", "minItems": 1, "items": PUBLIC_CONDITION}},
        "required": ["unit_id", "conditions"],
        "additionalProperties": False,
    },
}

CONDITION_OBJECTIONS = {
    "type": "array",
    "minItems": 1,
    "items": {
        "type": "object",
        "properties": {**PUBLIC_CONDITION["properties"], "reason": STR},
        "required": [*PUBLIC_CONDITION["required"], "reason"],
        "additionalProperties": False,
    },
}

PREMISE_CHECKS = {
    "type": "array",
    "minItems": 1,
    "items": {
        "type": "object",
        "properties": {
            "premise": STR,
            "original_excerpt": {
                "type": "object",
                "properties": {"source_id": STR, "text": STR},
                "required": ["source_id", "text"],
                "additionalProperties": False,
            },
            "public_condition": PUBLIC_CONDITION,
            "missing": {"const": True},
            "application": STR,
        },
        "required": ["premise"],
        "additionalProperties": False,
    },
}


def _condition_location(condition):
    return condition["unit_id"], condition["text"]


def _checked_condition_location(condition, positions, unit_id):
    condition_id, text = _condition_location(condition)
    location = positions.get(condition_id)
    if not location or location[0] > positions[unit_id][0] or not text.strip() or text not in location[1]:
        raise ValueError(
            f"{unit_id} public_condition must quote exact wording in its own or an earlier public unit; "
            f"check unit ID {condition_id!r} and copy the full applicable phrase."
        )
    return condition_id, text


def validate_condition_bindings(result, units):
    if result["verdict"] != "supported":
        if "condition_bindings" in result:
            raise ValueError("condition_bindings are only recorded when supporting the frozen proof")
        return
    if "condition_bindings" not in result:
        raise ValueError("supported requires condition_bindings; use [] when no public condition governs any unit")
    positions = {unit["unit_id"]: (index, unit["text"]) for index, unit in enumerate(units)}
    covered = set()
    for row in result["condition_bindings"]:
        unit_id, conditions = row["unit_id"], row["conditions"]
        if unit_id not in positions or unit_id in covered:
            raise ValueError(f"condition_bindings requires distinct frozen unit IDs; invalid ID {unit_id!r}")
        locations = {_checked_condition_location(condition, positions, unit_id) for condition in conditions}
        if not locations or len(locations) != len(conditions):
            raise ValueError(f"{unit_id} requires distinct public condition quotations")
        covered.add(unit_id)


def _condition_objections(task, row, required_conditions):
    if "condition_objections" not in row:
        return set()
    unit_id = row["unit_id"]
    if not task.get("allow_condition_objections") or row["verdict"] not in {"revise", "needs_evidence"}:
        raise ValueError(
            f"{unit_id} condition_objections are only accepted in a revise or needs_evidence decision "
            "under this contract"
        )
    objections = row["condition_objections"]
    locations = {_condition_location(objection) for objection in objections}
    if not locations or len(locations) != len(objections) or not locations.issubset(required_conditions):
        raise ValueError(
            f"{unit_id} condition_objections must each quote a distinct signed condition for this unit; "
            f"available conditions {sorted(required_conditions)}"
        )
    if any(not objection["reason"].strip() for objection in objections):
        raise ValueError(f"{unit_id} condition_objections require a reason for each disputed binding")
    return locations


def validate_decisive_premises(task, row, linked_inference_ids):
    unit_id, verdict = row["unit_id"], row["verdict"]
    required_conditions = {
        _condition_location(condition)
        for entry in task["condition_bindings"]
        if entry["unit_id"] == unit_id
        for condition in entry["conditions"]
    }
    objected_conditions = _condition_objections(task, row, required_conditions)
    if verdict == "non_assertive":
        if required_conditions or "premise_checks" in row:
            raise ValueError(f"{unit_id} cannot skip a bound condition or include premise_checks as non_assertive")
        return
    checks = row.get("premise_checks", [])
    if not checks or not row.get("reason", "").strip():
        raise ValueError(f"{unit_id} {verdict} requires reason and nonempty premise_checks for the decisive premises")
    if row.get("governing_conditions"):
        raise ValueError(f"{unit_id} place the governing conditions in premise_checks[].public_condition")
    allowed_ids = (
        {
            source_id
            for inference in task["inferences"]
            if inference["inference_id"] in linked_inference_ids
            for source_id in inference["source_ids"]
        }
        if verdict == "supported"
        else set(row.get("source_ids", []))
    )
    originals = {source["id"]: source["content"] for source in task["originals"] if source["id"] in allowed_ids}
    positions = {unit["unit_id"]: (index, unit["text"]) for index, unit in enumerate(task["public_units"])}
    conditions = set()
    for check in checks:
        basis = {"original_excerpt", "public_condition", "missing"} & check.keys()
        if not check["premise"].strip() or len(basis) != 1:
            raise ValueError(f"{unit_id} each premise_check requires a premise and exactly one basis")
        if "application" in check and (verdict != "revise" or "public_condition" not in basis):
            raise ValueError(f"{unit_id} application is only used to test a revise counterexample under a condition")
        if "missing" in basis and (verdict == "supported" or check["missing"] is not True):
            raise ValueError(f"{unit_id} cannot support a missing decisive premise; use revise or needs_evidence")
        if "original_excerpt" in basis:
            excerpt = check["original_excerpt"]
            if not excerpt["text"].strip() or excerpt["text"] not in originals.get(excerpt["source_id"], ""):
                raise ValueError(
                    f"{unit_id} premise_check must quote an exact independently supplied original in scope; "
                    f"available original IDs {sorted(originals)}"
                )
        if "public_condition" in basis:
            location = _checked_condition_location(check["public_condition"], positions, unit_id)
            if verdict == "revise" and not check.get("application", "").strip():
                raise ValueError(f"{unit_id} explain how the concrete counterexample satisfies each public_condition")
            conditions.add(location)
    if conflicting := objected_conditions & conditions:
        raise ValueError(f"{unit_id} cannot both apply and object to public conditions {sorted(conflicting)}")
    if omitted := required_conditions - conditions - objected_conditions:
        raise ValueError(f"{unit_id} omitted exact bound public conditions {sorted(omitted)}")
    if verdict == "supported" and not any("original_excerpt" in check for check in checks):
        raise ValueError(f"{unit_id} supported requires an exact linked original_excerpt establishing the consequence")
