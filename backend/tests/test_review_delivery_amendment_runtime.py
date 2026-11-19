import json

import pytest

from reviewforge.review_delivery.contracts import PUBLIC_TEXT_ENV
from tests.test_review_delivery_entry import HEAD, NativeModel, Workspace, call, product, source_id, state
from tests.test_review_delivery_public_text import last_result, public_text


def approve(sid, trigger, limitation, compatibility, **amendment):
    return {
        "source_ids": [sid],
        "absence_claims": [],
        "reason": compatibility,
        "approval_basis": {
            "reachable_trigger": trigger,
            "trigger_source_ids": [sid],
            "limiting_case": limitation,
            "limiting_source_ids": [sid],
            "compatibility": compatibility,
        },
        **amendment,
    }


def propose_update(result, claim, sid, reason, turn):
    return call(
        "update_finding",
        {
            "finding_id": result["finding_id"],
            "claim": claim,
            "source_ids": [sid],
            "same_defect_reason": reason,
        },
        turn,
    )


@pytest.mark.parametrize("challenge_approval", [False, True])
async def test_amendment_retains_exact_comment_until_the_approval_itself_is_refuted(
    tmp_path, monkeypatch, challenge_approval
):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, "public-text-4")
    head_code = b"def milliseconds(seconds):\n    return seconds * 100\n"
    base_code = b"def milliseconds(seconds):\n    return seconds * 1000\n"
    route = (
        b"from logic import milliseconds\n\n"
        b"def schedule(seconds):\n    if seconds < 60:\n"
        b"        raise ValueError('duration must be at least one minute')\n"
        b"    return milliseconds(seconds)\n"
    )

    def read_file(workspace, path):
        if path == "api.py":
            return route
        assert path == "logic.py"
        return head_code if workspace.head_sha == HEAD else base_code

    monkeypatch.setattr(Workspace, "read_bytes", read_file)
    monkeypatch.setattr(Workspace, "list_paths", lambda workspace: ["api.py", "logic.py"])
    initial = {
        "title": "Incorrect seconds-to-milliseconds conversion",
        "body": "An input of 1 to schedule returns 100 ms instead of 1000 ms."
        if challenge_approval
        else "An input of 1 returns 100 ms instead of 1000 ms.",
    }
    expanded = {
        **initial,
        "body": initial["body"] + " Every converted duration is shorter. This function multiplies seconds by 100.",
    }
    kept_comment = {}
    finding_id = None
    route_sid = None

    def reviewer(messages, turn):
        nonlocal finding_id, route_sid
        assert "Keep an accurate approved comment as written" in messages[0].content
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": initial, "source_ids": [source_id(messages)]}, turn)
        result = last_result(messages)
        if turn == 3:
            assert result["verification"]["approved_text"] == public_text(initial)
            finding_id = result["finding_id"]
            kept_comment.update(remote["comments"][0])
            return propose_update(
                result, expanded, result["verification"]["source_ids"][0], "Clarify the impact.", turn
            )
        if turn == 4:
            assert result["verification"]["verdict"] == "reject"
            return call("list_findings", {}, turn)
        if turn == 5:
            assert result["findings"][0]["approved_baseline"]["text"] == public_text(initial)
            assert remote["comments"] == [kept_comment] and remote["patches"] == 0
            if challenge_approval:
                return call("read_source", {"path": "api.py"}, turn)
        if turn == 6:
            route_sid = source_id(messages)
            return call(
                "challenge_finding",
                {
                    "finding_id": finding_id,
                    "reason": "The actual schedule entry point rejects inputs below 60 before calling the converter.",
                    "source_ids": [route_sid],
                },
                turn,
            )
        if turn == 7:
            assert result["verification"]["verdict"] == "reject"
        return call("finish_review", {"summary": "Checked the affected conversion", "gaps": []}, turn)

    def verifier(messages, turn):
        assert "Recalculate any example" in messages[0].content
        assert "The continued existence of the core defect does not establish added claims" in messages[0].content
        task = json.loads(messages[1].content)
        amendment = task["amendment"]
        if task["revision"] == 3:
            baseline = amendment["approved_baseline"]
            assert amendment["previous_candidate"]["text"] == public_text(expanded)
            assert baseline["text_from"] == "public_text" and task["public_text"] == public_text(initial)
            assert route_sid in task["lead_source_ids"]
            if turn == 6:
                return call("read_saved_source", {"source_id": route_sid}, turn)
            assert any("if seconds < 60:" in str(message.content) for message in messages)
            return call(
                "submit_verdict",
                {
                    "verdict": "reject",
                    "source_ids": [route_sid],
                    "reason": "schedule(1) rejects the requested duration before invoking milliseconds.",
                    "prior_approval_review": {
                        "verdict_id": baseline["verdict_id"],
                        "disposition": "invalidate",
                        "reason": "The published call cannot return a converted duration.",
                        "source_ids": [route_sid],
                        "affected_text": initial["body"],
                    },
                },
                turn,
            )
        if turn in {1, 3}:
            return call("read_saved_source", {"source_id": task["lead_source_ids"][0]}, turn)
        sid = task["lead_source_ids"][0]
        assert any("return seconds * 100" in str(message.content) for message in messages)
        if task["revision"] == 1:
            assert not amendment["changes"]
            # The challenge variant scripts a historical acceptance that followed the converter but missed its caller.
            return call(
                "approve_public_text",
                approve(sid, "1 * 100 = 100 ms", "Zero converts to zero", "The exact text describes the input of one."),
                turn,
            )
        baseline = amendment["approved_baseline"]
        assert baseline["text"] == public_text(initial)
        previous = amendment["previous_candidate"]
        assert previous["text_from"] == "approved_baseline"
        assert previous["verdict"] == {"verdict_id": baseline["verdict_id"], "same_as": "approved_baseline"}
        assert amendment["last_public_approval"] == previous["verdict"]
        assert baseline["published"]
        assert task["public_text"] == public_text(expanded)
        changes = amendment["changes"]
        scope_change = next(change for change in changes if "Every converted duration is shorter." in change["after"])
        supporting_change = next(change for change in changes if "multiplies seconds by 100" in change["after"])
        assert scope_change["id"] != supporting_change["id"]
        assert all(change["against"] == "approved_baseline" for change in changes)
        decision = {
            "verdict": "reject",
            "source_ids": [sid],
            "reason": "The proposal's claim that every converted duration is shorter fails for zero. "
            "Multiplication by 100 yields the same zero as multiplication by 1000.",
        }
        if turn == 5:
            assert "prior approval" in last_result(messages)["error"]
            assert remote["comments"] == [kept_comment] and remote["patches"] == 0
            decision["prior_approval_review"] = {
                "verdict_id": baseline["verdict_id"],
                "disposition": "retain",
                "reason": "The approved text only describes input of one. The zero counterexample is outside it.",
                "source_ids": [sid],
            }
        return call("submit_verdict", decision, turn)

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        report = await entry.run(state())
        expected_verdicts = ["accept", "reject", "reject"] if challenge_approval else ["accept", "reject"]
        assert [v["verdict"] for v in report["verdicts"]] == expected_verdicts, report["runtime"]
        assert report["status"] == "completed", report["runtime"]
        assert remote["posts"] == 1 and remote["patches"] == int(challenge_approval)
        assert report["confirmed"] == int(not challenge_approval)
        approval = report["findings"][0]["effective_approval"]
        if challenge_approval:
            assert approval is None
            assert remote["comments"][0]["id"] == kept_comment["id"]
            assert remote["comments"][0]["body"] != kept_comment["body"]
            assert remote["comments"][0]["body"].startswith("**Retracted")
        else:
            assert report["comments_sent"] == 1
            assert remote["comments"] == [kept_comment]
            assert approval == {"finding_revision": 1, "verdict_id": report["verdicts"][0]["id"], "published": True}
        lead._forbidden = independent._forbidden = True
        again = await entry.run(state())
        assert again["verdicts"] == report["verdicts"]
        assert remote["posts"] == 1 and remote["patches"] == int(challenge_approval)
    finally:
        await github.close()


@pytest.mark.parametrize("had_approval", [False, True])
async def test_amendment_verifies_the_corrected_example_against_the_originals(tmp_path, monkeypatch, had_approval):
    monkeypatch.setenv(PUBLIC_TEXT_ENV, "public-text-4")
    head_code = b"def pages(total):\n    return 1 + total // 50\n"
    base_code = b"def pages(total):\n    return (total + 49) // 50\n"
    monkeypatch.setattr(
        Workspace, "read_bytes", lambda workspace, path: head_code if workspace.head_sha == HEAD else base_code
    )
    initial = {
        "title": "An empty page for 50 users",
        "body": "For 50 users, `(49 // 50)` gave one page and now a second page is empty.",
    }
    corrected = {**initial, "body": initial["body"].replace("49 // 50", "99 // 50")}
    counterexample = "For 50 users, the previous numerator is 50 + 49 = 99, and 49 // 50 is zero."
    published_id = None
    base_sid = None

    def reviewer(messages, turn):
        nonlocal published_id
        if turn == 1:
            return call("read_source", {"path": "logic.py"}, turn)
        if turn == 2:
            return call("submit_finding", {"claim": initial, "source_ids": [source_id(messages)]}, turn)
        result = last_result(messages)
        if turn == 3:
            assert remote["posts"] == int(had_approval)
            if had_approval:
                published_id = remote["comments"][0]["id"]
            sid = result["verification"]["source_ids"][0]
            return propose_update(result, corrected, sid, "Correct the previous numerator in the example.", turn)
        assert result["verification"]["approved_text"] == public_text(corrected)
        return call("finish_review", {"summary": "Verified the corrected example", "gaps": []}, turn)

    def verifier(messages, turn):
        nonlocal base_sid
        task = json.loads(messages[1].content)
        if turn in {1, 4}:
            return call("read_saved_source", {"source_id": task["lead_source_ids"][0]}, turn)
        if turn in {2, 5}:
            return call("read_source", {"path": "logic.py", "side": "base"}, turn)
        sid = task["lead_source_ids"][0]
        if turn in {3, 6}:
            base_sid = source_id(messages)
        assert any("return (total + 49) // 50" in str(message.content) for message in messages)
        trigger = "For 50 users the new result is 1 + 50 // 50 = 2, and the previous result is 99 // 50 = 1."
        limitation = "51 users occupy two pages in both versions, so the second page has a record."
        if task["revision"] == 1 and not had_approval:
            return call(
                "request_finding_revision",
                {
                    "source_ids": [sid, base_sid],
                    "absence_claims": [],
                    "affected_text": "`(49 // 50)` gave one page",
                    "counterexample": counterexample,
                    "revision_direction": "Use the actual previous numerator for 50 users.",
                    "narrower_defect": trigger,
                    "narrower_source_ids": [sid, base_sid],
                },
                turn,
            )
        decision = approve(
            sid, trigger, limitation, "The comment speaks to the 50-user input and resulting page count."
        )
        decision["source_ids"].append(base_sid)
        decision["approval_basis"]["trigger_source_ids"].append(base_sid)
        if task["revision"] == 1:
            # Reproduce an already-approved historical arithmetic error with the scripted model.
            return call("approve_public_text", decision, turn)
        amendment = task["amendment"]
        previous = amendment["previous_candidate"]
        assert bool(amendment["approved_baseline"]) == had_approval
        if had_approval:
            assert previous["text_from"] == "approved_baseline"
            assert amendment["approved_baseline"]["text"] == public_text(initial)
        else:
            assert previous["text"] == public_text(initial)
            assert previous["verdict"]["revision_request"]["counterexample"] == counterexample
            assert previous["verdict"]["revision_request"]["narrower_defect"] == trigger
        assert task["public_text"] == public_text(corrected)
        changes = amendment["changes"]
        assert changes and all("99 // 50" in change["after"] for change in changes)
        decision["change_reviews"] = [
            {
                "change_id": change["id"],
                "reason": "The changed example replaces `49 // 50` with `99 // 50`. " + trigger,
                "source_ids": [sid, base_sid],
            }
            for change in changes
        ]
        if had_approval and turn != 7:
            decision["prior_approval_review"] = {
                "verdict_id": amendment["approved_baseline"]["verdict_id"],
                "disposition": "replace",
                "affected_text": "`(49 // 50)` gave one page",
                "reason": "For 50 users the approved expression evaluates to zero rather than the stated one page. "
                "The new expression uses the actual numerator 99, giving one page on base and two on head.",
                "source_ids": [sid, base_sid],
            }
        if turn == 6:
            decision["change_reviews"].append(decision["change_reviews"][0])
        if turn == 7:
            assert "exactly one review for every frozen text change" in last_result(messages)["error"]
            assert remote["posts"] == int(had_approval) and remote["patches"] == 0
        if turn == 8:
            assert "prior approval" in last_result(messages)["error"]
            assert remote["posts"] == 1 and remote["patches"] == 0
        return call("approve_public_text", decision, turn)

    lead, independent = NativeModel(reviewer), NativeModel(verifier)
    entry, remote, github = product(tmp_path, monkeypatch, lead, independent)
    try:
        report = await entry.run(state())
        assert report["status"] == "completed", report["runtime"]
        assert [v["verdict"] for v in report["verdicts"]] == ["accept" if had_approval else "revise", "accept"]
        assert len(report["findings"]) == remote["posts"] == 1
        assert remote["patches"] == int(had_approval)
        assert remote["comments"][0]["body"].startswith(public_text(corrected) + "\n\n")
        if had_approval:
            assert remote["comments"][0]["id"] == published_id
        lead._forbidden = independent._forbidden = True
        again = await entry.run(state())
        assert again["verdicts"] == report["verdicts"]
        assert remote["posts"] == 1 and remote["patches"] == int(had_approval)
    finally:
        await github.close()
