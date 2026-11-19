import json
from collections import Counter

import pytest

from reviewforge.review_delivery.contracts import PUBLIC_TEXT_ENV
from tests.test_review_delivery_amendment_runtime import approve, propose_update
from tests.test_review_delivery_entry import NativeModel, Workspace, call, product, source_id, state
from tests.test_review_delivery_public_text import last_result, public_text


@pytest.mark.parametrize("resolution", ["held", "conditional", "new_original"])
async def test_prior_missing_fact_survives_revision_at_product_entry(tmp_path, monkeypatch, resolution):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, "public-text-5")
    logic = "def decode(token: int | str):\n    return token.strip()\n"
    commitment = "The supported rollout sends integer tokens from old workers until all readers are upgraded."
    monkeypatch.setattr(Workspace, "list_paths", lambda _: ["logic.py", "rollout.md"])
    monkeypatch.setattr(
        Workspace, "read_bytes", lambda _, path: {"logic.py": logic, "rollout.md": commitment}[path].encode()
    )
    missing_fact = "Whether the supported mixed-version rollout sends integer tokens to new readers."
    recovery_condition = "Provide the applicable rollout contract for old workers and new readers."
    trigger = "If a caller passes integer 5, `decode()` calls `.strip()` and raises `AttributeError`."
    initial = {"title": "Integer tokens break a supported rollout", "body": commitment + " " + trigger}
    overbroad = {**initial, "body": "Every call to `decode()` raises `AttributeError`. " + trigger}
    narrower = {"title": "Integer inputs fail to decode", "body": trigger}
    still_dependent = {**initial, "body": "During the supported rollout, old workers send integer tokens. " + trigger}
    candidate = narrower if resolution == "conditional" else still_dependent
    counts = Counter()
    premise_id = None
    retained = None

    def reviewer(messages, turn):
        nonlocal premise_id, retained
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": initial, "source_ids": [source_id(messages)]}, turn)
        result = last_result(messages)
        verdict = result["verification"]
        if turn == 3:
            assert verdict["verdict"] == "needs_evidence"
            premise_id = verdict["id"]
            return propose_update(result, overbroad, verdict["source_ids"][0], "Restate the expected impact.", turn)
        if turn == 4:
            assert verdict["verdict"] == "revise"
            workspace = next(m.content for m in messages if m.content.startswith("Current session working set"))
            finding = json.loads(workspace.split(": ", 1)[1])["finding_index"][0]
            assert finding["id"] == result["finding_id"] and finding["state"] == "revise"
            assert finding["inherited_premises"] == [
                {
                    "premise_id": premise_id,
                    "finding_revision": 1,
                    "missing_fact": missing_fact,
                    "recovery_condition": recovery_condition,
                }
            ]
            return propose_update(result, candidate, verdict["source_ids"][0], "Clarify the triggering input.", turn)
        if turn == 5:
            assert verdict["verdict"] == ("needs_evidence" if resolution == "held" else "accept")
            if resolution == "conditional":
                retained = remote["comments"][0].copy()
                return propose_update(result, still_dependent, verdict["source_ids"][0], "Add rollout detail.", turn)
        if turn == 6:
            assert verdict["verdict"] == "reject"
            assert remote["comments"] == [retained]
        return call("finish_review", {"summary": "Checked input handling", "gaps": []}, turn)

    def verifier(messages, turn):
        task = json.loads(messages[1].content)
        revision = task["revision"]
        amendment = task["amendment"]
        counts[revision] += 1
        step = counts[revision]
        sid = task["lead_source_ids"][0]
        assert "A qualified trigger in one sentence" in messages[0].content
        premises = amendment["inherited_premises"]
        if revision == 1:
            assert premises == []
        else:
            assert len(premises) == 1 and premises[0]["premise_id"] == premise_id
            assert premises[0]["finding_revision"] == 1
            assert premises[0]["missing_fact"] == missing_fact
            assert premises[0]["recovery_condition"] == recovery_condition
            assert premises[0]["prior_text"] == public_text(initial)
            assert sid in premises[0]["source_ids"]
        if revision == 3:
            assert amendment["previous_candidate"]["verdict"]["verdict"] == "revise"
            assert amendment["approved_baseline"] is None
        if step == 1:
            return call("read_saved_source", {"source_id": sid}, turn)
        if revision == 1 or (revision == 3 and step == 3 and resolution == "held"):
            return call(
                "submit_verdict",
                {
                    "verdict": "needs_evidence",
                    "source_ids": [sid],
                    "reason": "The decoder says how the conversion behaves, but gives no applicable rollout contract.",
                    "missing_fact": missing_fact,
                    "recovery_condition": recovery_condition,
                },
                turn,
            )
        if revision == 2:
            return call(
                "request_finding_revision",
                {
                    "source_ids": [sid],
                    "absence_claims": [],
                    "affected_text": "Every call to `decode()` raises `AttributeError`.",
                    "counterexample": '`decode("5")` returns the string `"5"`.',
                    "revision_direction": "Describe the failure on an allowed integer input.",
                    "narrower_defect": trigger,
                    "narrower_source_ids": [sid],
                },
                turn,
            )
        if revision == 4:
            assert "only affirm claims you independently established" in messages[0].content
            baseline = amendment["approved_baseline"]
            assert baseline["text"] == public_text(narrower)
            return call(
                "submit_verdict",
                {
                    "verdict": "reject",
                    "reason": "The rollout elaboration is unsupported. The API annotation permits integers and "
                    "the conversion raises for 5, regardless of what actual workers send.",
                    "source_ids": [sid],
                    "prior_approval_review": {
                        "verdict_id": baseline["verdict_id"],
                        "disposition": "retain",
                        "reason": "The published text expressly limits the error to a caller supplying an integer.",
                        "source_ids": [sid],
                    },
                },
                turn,
            )

        decision = approve(
            sid,
            trigger,
            '`decode("5")` returns the string `"5"`.',
            "The reported error concerns an integer, not a string.",
            change_reviews=[
                {
                    "change_id": change["id"],
                    "reason": "Recheck the stated impact on the integer input.",
                    "source_ids": [sid],
                }
                for change in amendment["changes"]
            ],
        )
        if step == 2:
            # Even a structurally valid v4 approval cannot bypass inheritance.
            return call("approve_public_text", decision, turn)
        if step == 3:
            assert "premise" in last_result(messages)["error"]
            assert remote["posts"] == remote["patches"] == 0
        if resolution == "new_original":
            if step == 3:
                decision["premise_reviews"] = [
                    {
                        "premise_id": premise_id,
                        "disposition": "supported",
                        "source_id": sid,
                        "source_excerpt": "return token.strip()",
                        "reason": "The earlier original is insufficient for the rollout claim.",
                    }
                ]
                return call("approve_public_text", decision, turn)
            if step == 4:
                assert "new" in last_result(messages)["error"] and remote["posts"] == 0
                return call("read_source", {"path": "rollout.md"}, turn)
            documentary_source = source_id(messages)
            assert any(commitment in str(message.content) for message in messages)
            decision["source_ids"].append(documentary_source)
            decision["approval_basis"]["trigger_source_ids"].append(documentary_source)
            decision["change_reviews"][0]["source_ids"].append(documentary_source)
            decision["premise_reviews"] = [
                {
                    "premise_id": premise_id,
                    "disposition": "supported",
                    "source_id": documentary_source,
                    "source_excerpt": commitment,
                    "reason": "The pinned rollout contract states that old workers send this input during upgrade.",
                }
            ]
        else:
            units = amendment["candidate_units"]
            assert "".join(unit["text"] for unit in units) == public_text(narrower)
            assert [unit["text"].strip() for unit in units] == ["**Integer inputs fail to decode**", trigger]
            if step == 4:
                assert "unit" in last_result(messages)["error"] and remote["posts"] == 0
            decision["premise_reviews"] = [
                {
                    "premise_id": premise_id,
                    "disposition": "dependency_removed",
                    "affected_text": commitment,
                    "reason": "The exact title and body describe an allowed local input without stating its origin.",
                    "unit_reviews": [
                        {
                            "unit_id": unit["unit_id"],
                            "disposition": "conditional",
                            "reason": "The integer annotation permits 5, whose value has no strip method.",
                            "source_ids": [sid],
                        }
                        for unit in (units[1:] if step == 3 else units)
                    ],
                }
            ]
        return call("approve_public_text", decision, turn)

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        report = await entry.run(state())
        expected = {
            "held": ["needs_evidence"],
            "conditional": ["accept", "reject"],
            "new_original": ["accept"],
        }
        assert [v["verdict"] for v in report["verdicts"]] == ["needs_evidence", "revise", *expected[resolution]], (
            report["runtime"]
        )
        assert report["status"] == ("partial" if resolution == "held" else "completed")
        assert len(report["findings"]) == 1
        assert remote["posts"] == int(resolution != "held") and remote["patches"] == 0
        if resolution != "held":
            assert remote["comments"][0]["body"].startswith(public_text(candidate) + "\n\n")
            reviews = report["verdicts"][2]["premise_reviews"]
            assert [review["premise_id"] for review in reviews] == [premise_id]
        lead._forbidden = independent._forbidden = True
        restarted = await entry.run(state())
        assert restarted["verdicts"] == report["verdicts"]
        assert remote["posts"] == int(resolution != "held") and remote["patches"] == 0
    finally:
        await github.close()
