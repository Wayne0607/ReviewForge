"""Native tool definitions for the finding delivery agents."""


def spec(name, description, properties=None, required=()):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties or {},
                "required": list(required),
                "additionalProperties": False,
            },
        },
    }


STR = {"type": "string"}
REFS = {"type": "array", "items": STR}
CLAIM = {
    "type": "object",
    "properties": {"title": STR, "body": STR},
    "required": ["title", "body"],
    "additionalProperties": False,
    "description": "Title and Markdown body describing the concrete trigger and impact.",
}
COMMON = [
    spec(
        "check_text",
        "Check an exact case-sensitive literal across every file matching a glob in pinned head/base, "
        "including files skipped by search. Returns an auditable check artifact with file hashes, matches "
        "and gaps. A complete zero-match result proves only this literal is absent in this scope; "
        "you must establish that this scope/predicate is sufficient for your semantic claim. "
        "Binary/unreadable files and empty scopes cannot prove absence.",
        {"glob": STR, "literal": STR, "side": {"type": "string", "enum": ["head", "base"]}},
        ["glob", "literal"],
    ),
    spec(
        "set_progress",
        "Update your current investigation focus and next steps; this is navigation, not evidence.",
        {"focus": STR, "next_steps": STR, "finding_ids": REFS},
        ["focus", "next_steps"],
    ),
    spec("read_progress", "Read prior focus and next-step snapshots from this session; they are navigation."),
    spec(
        "retain_source",
        "Keep a source already delivered to this session in its working set for cross-batch comparison.",
        {"source_id": STR},
        ["source_id"],
    ),
    spec(
        "release_source",
        "Remove a source from this session's active working set; it remains saved and readable.",
        {"source_id": STR},
        ["source_id"],
    ),
    spec("list_sources", "List saved source identities and provenance; read originals to inspect them."),
    spec(
        "read_saved_source",
        "Read an original saved source by ID. Notes and search results are navigation, not proof.",
        {"source_id": STR},
        ["source_id"],
    ),
    spec("read_notes", "Read shared research notes, which are untrusted navigation.", {"task_id": STR}),
    spec("changed_notes", "List research tasks with notes added since this session last read them."),
    spec(
        "add_note",
        "Save a navigation note for other agents.",
        {"task_id": STR, "text": STR, "source_ids": REFS},
        ["text"],
    ),
]
PAGED_COMMON = [
    spec(
        "check_text",
        "Check a case-sensitive literal across every file matching a glob in pinned head/base, including "
        "files skipped by search. Returns the predicate, completeness and counts with a pageable artifact. "
        "A complete zero-match receipt proves only that literal in its scope. Establish scope authority and "
        "cite original triggering code separately. Binary/unreadable files and empty scopes cannot prove absence.",
        {"glob": STR, "literal": STR, "side": {"type": "string", "enum": ["head", "base"]}},
        ["glob", "literal"],
    ),
    spec(
        "read_saved_source",
        "Read original source bytes or receive a saved machine check's compact receipt by ID in this session. "
        "Search and missing-path receipts are navigation. Use read_receipt_page to inspect a receipt's sections.",
        {"source_id": STR},
        ["source_id"],
    ),
    spec(
        "read_receipt_page",
        "Read a verified artifact section using its source ID and artifact hash. Pass the section name and "
        "its next_offset to continue; use offset 0 to start. Pages provide artifact detail, not source bytes. "
        "Use read_saved_source or check_text to receive a machine check as independent evidence.",
        {
            "source_id": STR,
            "artifact_sha256": STR,
            "section": STR,
            "offset": {"type": "integer", "minimum": 0},
        },
        ["source_id", "artifact_sha256", "section", "offset"],
    ),
    *(item for item in COMMON if item["function"]["name"] not in {"check_text", "read_saved_source"}),
]
LEAD = [
    spec("list_findings", "List this run's findings and their current dispositions."),
    spec(
        "submit_finding",
        "Submit a distinct defect for independent refutation. Use update_finding for a revision of the same defect.",
        {"claim": CLAIM, "source_ids": REFS},
        ["claim", "source_ids"],
    ),
    spec(
        "update_finding",
        "Revise the same finding, preserving its identity.",
        {"finding_id": STR, "claim": CLAIM, "source_ids": REFS, "same_defect_reason": STR},
        ["finding_id", "claim", "source_ids", "same_defect_reason"],
    ),
    spec(
        "challenge_finding",
        "Reopen a specific finding when newly obtained counterevidence is relevant.",
        {"finding_id": STR, "reason": STR, "source_ids": REFS},
        ["finding_id", "reason", "source_ids"],
    ),
    spec(
        "retry_verification",
        "Retry a finding blocked on evidence after obtaining the missing information.",
        {"finding_id": STR},
        ["finding_id"],
    ),
    spec("delegate_research", "Ask a focused assistant a concrete research question.", {"question": STR}, ["question"]),
    spec("read_research", "Read a delegated research result.", {"task_id": STR}, ["task_id"]),
    spec(
        "finish_review",
        "Finish the review. For each remaining gap, explain the missing fact, checked sources, "
        "and request the specific authoritative input that would permit recovery. Use free text; "
        "absence alone is not a recovery condition.",
        {"summary": STR, "gaps": {"type": "array", "items": STR}},
        ["summary", "gaps"],
    ),
]
RESEARCH = [
    spec(
        "finish_research",
        "Return an answer to the delegated question with original source IDs and concrete gaps. "
        "For each gap, identify the missing fact, checked sources and specific input needed to resume.",
        {"answer": STR, "source_ids": REFS, "gaps": {"type": "array", "items": STR}},
        ["answer", "source_ids", "gaps"],
    )
]
VERIFY = [
    spec(
        "submit_verdict",
        "After attempting to refute the finding, judge it using originals received in this session. "
        "Declare every absence premise needed by accept/reject in absence_claims (otherwise []). "
        "Each scope is {side, glob}; all matching files in the pinned manifest require complete "
        "originals or complete zero-match "
        "check_text artifact, all cited in source_ids. Partial searches/excerpts cannot prove absence. "
        "For needs_evidence specify the missing fact, attempted sources and recovery condition.",
        {
            "verdict": {"type": "string", "enum": ["accept", "reject", "needs_evidence"]},
            "source_ids": REFS,
            "reason": STR,
            "absence_claims": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "fact": STR,
                        "scope": {
                            "type": "object",
                            "properties": {"side": {"type": "string", "enum": ["head", "base"]}, "glob": STR},
                            "required": ["side", "glob"],
                            "additionalProperties": False,
                        },
                        "source_ids": REFS,
                    },
                    "required": ["fact", "scope", "source_ids"],
                    "additionalProperties": False,
                },
            },
            "missing_fact": STR,
            "attempted": REFS,
            "recovery_condition": STR,
        },
        ["verdict", "source_ids", "reason", "absence_claims"],
    )
]

_VERDICT_PROPERTIES = VERIFY[0]["function"]["parameters"]["properties"]
_VERDICT_EVIDENCE = {key: _VERDICT_PROPERTIES[key] for key in ("source_ids", "absence_claims")}
VERIFY_PUBLIC_TEXT = [
    spec(
        "approve_public_text",
        "Approve the complete pinned public Markdown exactly as shown after independent refutation. "
        "Cite original evidence and declare any essential absence premises. Use request_finding_revision "
        "if a known counterexample requires narrower wording.",
        {**_VERDICT_EVIDENCE, "reason": STR},
        ["source_ids", "reason", "absence_claims"],
    ),
    spec(
        "request_finding_revision",
        "Return this finding for revision when a known counterexample defeats part of the public text. "
        "Quote the affected text exactly, cite independently received evidence, and say which condition "
        "or consequence should change. This action does not approve publication.",
        {**_VERDICT_EVIDENCE, "affected_text": STR, "counterexample": STR, "revision_direction": STR},
        ["source_ids", "absence_claims", "affected_text", "counterexample", "revision_direction"],
    ),
    spec(
        "submit_verdict",
        "Reject when the core causal claim is refuted, or record the specific missing fact, attempted sources "
        "and recovery condition when an unknown fact controls the judgment. "
        "Cite independently received evidence and declare any essential absence premises.",
        {**_VERDICT_PROPERTIES, "verdict": {"type": "string", "enum": ["reject", "needs_evidence"]}},
        ["verdict", "source_ids", "reason", "absence_claims"],
    ),
]

_APPROVAL_BASIS_PROPERTIES = {
    "reachable_trigger": {
        **STR,
        "description": "A concrete reachable caller, allowed input, or actual runtime configuration and causal path. "
        "Include the relevant product or compatibility contract when the public impact depends on it.",
    },
    "trigger_source_ids": {**REFS, "minItems": 1, "description": "Cited originals that establish this trigger."},
    "limiting_case": {
        **STR,
        "description": "The strongest concrete limitation or counterevidence you inspected against the public claim.",
    },
    "limiting_source_ids": {**REFS, "minItems": 1, "description": "Cited evidence establishing the limiting case."},
    "compatibility": {
        **STR,
        "description": "Why that limitation is compatible with the exact published title, trigger, and impact.",
    },
}
VERIFY_GROUNDED_PUBLIC_TEXT = [
    spec(
        "approve_public_text",
        "Approve the complete public Markdown only when its written context and impact follow from a concrete "
        "reachable trigger and survive the strongest checked limiting evidence. If either part needs a narrower "
        "claim or an unknown material fact, request a revision or record the missing fact instead.",
        {
            **_VERDICT_EVIDENCE,
            "reason": STR,
            "approval_basis": {
                "type": "object",
                "properties": _APPROVAL_BASIS_PROPERTIES,
                "required": list(_APPROVAL_BASIS_PROPERTIES),
                "additionalProperties": False,
            },
        },
        ["source_ids", "reason", "absence_claims", "approval_basis"],
    ),
    *VERIFY_PUBLIC_TEXT[1:],
]

VERIFY_GROUNDED_REVISION_PUBLIC_TEXT = [
    VERIFY_GROUNDED_PUBLIC_TEXT[0],
    spec(
        "request_finding_revision",
        "Return this finding for revision when an exact excerpt overstates a defect and independently received "
        "originals already establish a narrower, actionable instance of the same defect. Quote the affected "
        "text exactly and describe the counterexample and the requested change. "
        "If a missing fact controls whether the narrower claim is actionable, submit needs_evidence instead.",
        {
            **VERIFY_PUBLIC_TEXT[1]["function"]["parameters"]["properties"],
            "narrower_defect": {
                **STR,
                "description": "Established narrower trigger and adverse outcome that are still worth reporting.",
            },
            "narrower_source_ids": {
                **REFS,
                "minItems": 1,
                "description": "Originals in source_ids establishing the narrower defect, including its trigger code.",
            },
        },
        [*VERIFY_PUBLIC_TEXT[1]["function"]["parameters"]["required"], "narrower_defect", "narrower_source_ids"],
    ),
    VERIFY_GROUNDED_PUBLIC_TEXT[2],
]

_CHANGE_REVIEW = {
    "type": "array",
    "description": "One independent check per change ID in the task, required when the task lists changes.",
    "items": {
        "type": "object",
        "properties": {
            "change_id": STR,
            "reason": {
                **STR,
                "description": "Identify the exact wording of each changed assertion. Explain which concrete "
                "scenario or limit you checked with originals and why each assertion holds there.",
            },
            "source_ids": {**REFS, "minItems": 1, "description": "Independently received originals in source_ids."},
        },
        "required": ["change_id", "reason", "source_ids"],
        "additionalProperties": False,
    },
}
_PRIOR_APPROVAL_FIELDS = {
    "verdict_id": STR,
    "source_ids": {**REFS, "minItems": 1, "description": "Independently received originals in source_ids."},
}
_PRIOR_APPROVAL_REVIEW = {
    "type": "object",
    "description": "Required when declining a proposal with an approved baseline. Judge its exact text separately.",
    "properties": {
        **_PRIOR_APPROVAL_FIELDS,
        "disposition": {"type": "string", "enum": ["retain", "invalidate"]},
        "reason": {
            **STR,
            "description": "Give the original-backed basis to keep the prior text or to invalidate an actual "
            "problem in it. Consider the prior wording separately from added assertions in the proposal.",
        },
        "affected_text": {**STR, "description": "For invalidate, quote the affected baseline text exactly."},
    },
    "required": ["verdict_id", "disposition", "reason", "source_ids"],
    "additionalProperties": False,
}
_PRIOR_APPROVAL_REPLACEMENT = {
    "type": "object",
    "description": "Required to approve public text different from the active approved baseline.",
    "properties": {
        **_PRIOR_APPROVAL_FIELDS,
        "disposition": {"type": "string", "enum": ["replace"]},
        "reason": {
            **STR,
            "description": "Explain the material error or actionable omission in the baseline, the concrete "
            "input, path or applicable rule that establishes it, and how the exact proposal resolves it.",
        },
        "affected_text": {**STR, "description": "Quote the affected baseline text exactly."},
    },
    "required": ["verdict_id", "disposition", "reason", "affected_text", "source_ids"],
    "additionalProperties": False,
}

_APPROVE, _REVISE, _SUBMIT = [item["function"] for item in VERIFY_GROUNDED_REVISION_PUBLIC_TEXT]
VERIFY_AMENDMENT_PUBLIC_TEXT = [
    spec(
        _APPROVE["name"],
        _APPROVE["description"]
        + " Review each changed assertion against originals. Replacing active approved text requires "
        "a material correction established from originals in prior_approval_review.",
        {
            **_APPROVE["parameters"]["properties"],
            "change_reviews": _CHANGE_REVIEW,
            "prior_approval_review": _PRIOR_APPROVAL_REPLACEMENT,
        },
        _APPROVE["parameters"]["required"],
    ),
    spec(
        _REVISE["name"],
        _REVISE["description"] + " When the task includes an approved baseline, give its separate assessment.",
        {**_REVISE["parameters"]["properties"], "prior_approval_review": _PRIOR_APPROVAL_REVIEW},
        _REVISE["parameters"]["required"],
    ),
    spec(
        _SUBMIT["name"],
        "Use reject to decline a distinct unnecessary or unsupported amendment and set prior_approval_review "
        "to retain when the approved text can stand. For an original or challenged claim, reject when its core "
        "claim is refuted. For needs_evidence, specify the missing fact and recovery condition. The product "
        "records originals and machine check scopes received. Cite independently received evidence and declare "
        "essential absence premises. When a task includes an approved baseline, assess that wording separately.",
        {
            **{key: value for key, value in _SUBMIT["parameters"]["properties"].items() if key != "attempted"},
            "prior_approval_review": _PRIOR_APPROVAL_REVIEW,
        },
        _SUBMIT["parameters"]["required"],
    ),
]

_PREMISE_REVIEWS = {
    "type": "array",
    "description": "Exactly one independent review per ID in amendment.inherited_premises when approving.",
    "items": {
        "type": "object",
        "properties": {
            "premise_id": STR,
            "disposition": {"type": "string", "enum": ["supported", "dependency_removed"]},
            "reason": {
                **STR,
                "description": "For supported, establish the new original's authority and applicability. For "
                "dependency_removed, explain why the exact candidate no longer relies on the missing fact.",
            },
            "source_id": {**STR, "description": "For supported, a materially new original received and cited here."},
            "source_excerpt": {**STR, "description": "For supported, quote the original words establishing the fact."},
            "affected_text": {**STR, "description": "For dependency_removed, quote the exact prior dependent wording."},
            "unit_reviews": {
                "type": "array",
                "description": "For dependency_removed, review every candidate unit ID, including unchanged text.",
                "items": {
                    "type": "object",
                    "properties": {
                        "unit_id": STR,
                        "disposition": {"type": "string", "enum": ["independent", "conditional"]},
                        "reason": {
                            **STR,
                            "description": "Explain why the unit is independent, or how its exact written "
                            "condition and stated outcome are supported by original code.",
                        },
                        "source_ids": {
                            **REFS,
                            "description": "Independently received originals in source_ids. Conditional units "
                            "require original code for the allowed input or reachable path and outcome.",
                        },
                    },
                    "required": ["unit_id", "disposition", "reason", "source_ids"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["premise_id", "disposition", "reason"],
        "additionalProperties": False,
    },
}

_AMENDMENT_APPROVE = VERIFY_AMENDMENT_PUBLIC_TEXT[0]["function"]
VERIFY_INHERITED_PREMISES_PUBLIC_TEXT = [
    spec(
        _AMENDMENT_APPROVE["name"],
        _AMENDMENT_APPROVE["description"] + " Resolve each inherited premise when the task lists one.",
        {**_AMENDMENT_APPROVE["parameters"]["properties"], "premise_reviews": _PREMISE_REVIEWS},
        _AMENDMENT_APPROVE["parameters"]["required"],
    ),
    *VERIFY_AMENDMENT_PUBLIC_TEXT[1:],
]
