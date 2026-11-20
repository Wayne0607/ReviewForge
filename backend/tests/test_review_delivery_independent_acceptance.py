"""Offline product acceptance with scripted replies and frozen Python PR snapshots."""

import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import ToolMessage

from reviewforge.core.config import PipelineV4Config
from reviewforge.core.state import StateStore
from reviewforge.engine.orchestrator import Orchestrator
from reviewforge.review_delivery.contracts import (
    CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT,
    INDEPENDENT_WORKFLOW,
    PUBLIC_TEXT_ENV,
    WORKFLOW_ENV,
)
from reviewforge.review_delivery.shared_inferences import SHARED_INFERENCE_CHECK, SHARED_INFERENCE_PARAGRAPH
from reviewforge.review_delivery.store import DeliveryStore
from tests.test_review_delivery_absence import Snapshot
from tests.test_review_delivery_decisive_premises import approve, source_witness
from tests.test_review_delivery_entry import NativeModel, call, source_id
from tests.test_review_delivery_proof_references import support_inferences
from tests.test_review_delivery_public_text import last_result, public_text
from tests.test_review_delivery_publication import Github


@pytest.fixture
def independent_profile(tmp_path, monkeypatch):
    monkeypatch.setenv(WORKFLOW_ENV, INDEPENDENT_WORKFLOW)
    monkeypatch.setenv(PUBLIC_TEXT_ENV, CONDITION_OBJECTION_PUBLIC_TEXT_CONTRACT)
    monkeypatch.setenv("REVIEWFORGE_DELIVERY_STATE_DIR", str(tmp_path))


class CommentSink(Github):
    def __init__(self, repo, number):
        super().__init__()
        self.repo = repo
        self.number = number
        self.base = f"{number:040x}"
        self.head = f"{number + 1:040x}"

    async def get_pr_info(self, repo, number):
        assert (repo, number) == (self.repo, self.number)
        pr = await super().get_pr_info(repo, number)
        pr["base"]["sha"] = self.base
        return pr

    async def get_authenticated_user_id(self):
        return 123

    async def get_comparison_base(self, repo, base, head_repo, head):
        assert (repo, base, head_repo, head) == (self.repo, self.base, self.repo, self.head)
        return base


def product(monkeypatch, github, files, lead, verifier):
    base = Snapshot({path: before.encode() for path, (before, _) in files.items()})
    base.head_sha = github.base
    head = Snapshot({path: after.encode() for path, (_, after) in files.items()})
    head.head_sha = github.head
    monkeypatch.setattr("reviewforge.review_delivery.integration.PRHeadWorkspace.build", AsyncMock(return_value=base))
    models = {"v42_reviewer": lead, "v42_verifier": verifier}
    entry = object.__new__(Orchestrator)
    entry._db = None
    entry._gateway = SimpleNamespace(
        _github=github, workspace_for=AsyncMock(return_value=head), cleanup_workspace=AsyncMock()
    )
    entry._model_router = SimpleNamespace(get_llm=models.__getitem__)
    entry._pipeline_v4_config = PipelineV4Config(
        mode="review_delivery", output_language="en", v42_provider_max_attempts=1
    )
    entry._events = SimpleNamespace(set_run_id=lambda _: None, emit=lambda *_: None)
    state = StateStore(
        repo=github.repo,
        pr_number=github.number,
        base_sha=github.base,
        head_sha=github.head,
        pr_title="Update request processing",
        pr_body="Simplify the affected paths.",
        linked_issue_context={
            "schema": "review-v42-no-external-context",
            "repo": github.repo,
            "pr_number": github.number,
            "head_sha": github.head,
            "status": "excluded-historical-leakage",
            "issues": [],
        },
    )
    return entry, state


@pytest.mark.parametrize(
    ("repo", "number", "blocked", "approved"),
    [
        (
            "fixtures/invoicing",
            17,
            (
                "invoice.py",
                "def invoice(net, tax):\n    return net + tax\n",
                "def invoice(net, tax):\n    return net - tax\n",
                {
                    "title": "Check invoice totals",
                    "body": "The function subtracts tax. This understates invoices with positive tax.",
                },
                "return net - tax",
            ),
            (
                "receipts.py",
                "def receipt_copies(copies):\n    return list(copies)\n",
                "def receipt_copies(copies):\n    return list(copies)[1:]\n",
                {"title": "Keep the first receipt copy", "body": "The slice discards the first receipt copy."},
                "list(copies)[1:]",
            ),
        ),
        (
            "fixtures/library",
            41,
            (
                "loan.py",
                "def can_renew(remaining):\n    return remaining > 0\n",
                "def can_renew(remaining):\n    return remaining >= 0\n",
                {
                    "title": "Check exhausted renewals",
                    "body": "Zero passes the renewal check. This permits a renewal after the limit.",
                },
                "return remaining >= 0",
            ),
            (
                "catalog.py",
                "def display(label, suffix):\n    return label.removesuffix(suffix)\n",
                "def display(label, suffix):\n    return label.removeprefix(suffix)\n",
                {
                    "title": "Strip the catalog suffix",
                    "body": "The function strips a matching prefix from the display label.",
                },
                "label.removeprefix(suffix)",
            ),
        ),
    ],
)
async def test_independent_product_drains_other_findings_and_reopens_without_sampling(
    tmp_path, monkeypatch, independent_profile, repo, number, blocked, approved
):
    github = CommentSink(repo, number)
    files = {path: (before, after) for path, before, after, _, _ in (blocked, approved)}
    candidates = {claim["title"]: (path, claim, quote) for path, _, _, claim, quote in (blocked, approved)}
    queued = []
    input_sources = {}
    paragraph_requests = []
    blocked_attempts = []

    def reviewer(messages, turn):
        task = json.loads(messages[1].content)
        assert {region["path"] for region in task["changed_regions"]} == set(files)
        assert all(claim["body"] not in messages[1].content for _, claim, _ in candidates.values())
        if turn == 1:
            return call("read_discovery_scope", {}, turn)
        if turn == 2:
            assert last_result(messages)["counts"]["unseen"] == 2
        if turn in {4, 6}:
            receipt = last_result(messages)
            assert receipt["verification"]["status"] == "queued"
            queued.append(receipt["finding_id"])
            assert not github.calls
            assert not any(path == blocked[0] and paragraph == "title" for path, paragraph, _ in paragraph_requests)
        if turn in {2, 4}:
            path = blocked[0] if turn == 2 else approved[0]
            return call("read_source", {"path": path}, turn)
        if turn in {3, 5}:
            claim = blocked[3] if turn == 3 else approved[3]
            input_sources[claim["title"]] = source_id(messages)
            return call("submit_finding", {"claim": claim, "source_ids": [input_sources[claim["title"]]]}, turn)
        if blocked_attempts:
            assert last_result(messages)["error"] == (
                "Challenge this paused verification with a relevant new original before drafting a revision."
            )
            return call("finish_review", {"summary": "Checked the changed request paths", "gaps": []}, turn)
        with closing(DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))) as ledger:
            (first_task,) = [item for item in ledger.list_verifications() if item["finding_id"] == queued[0]]
        if first_task["status"] == "paused":
            original = blocked[3]
            paraphrased = {
                "invoice.py": "The invoice calculation subtracts tax. This understates invoices with positive tax.",
                "loan.py": "The renewal check accepts zero. This permits a renewal after the limit.",
            }[blocked[0]]
            blocked_attempts.append(first_task["id"])
            return call(
                "update_finding",
                {
                    "finding_id": queued[0],
                    "claim": {**original, "body": paraphrased},
                    "source_ids": [input_sources[original["title"]]],
                    "same_defect_reason": "Rephrase the same behavior with the same original evidence.",
                },
                turn,
            )
        assert turn < 22, "the predeclared editorial pause did not occur during discovery"
        return call(
            "set_progress",
            {"focus": f"Discovery pass {turn}", "next_steps": "Continue reviewing the changed request paths."},
            turn,
        )

    def independent(messages, turn):
        task = json.loads(messages[1].content)
        if task.get("phase") == SHARED_INFERENCE_CHECK:
            return call("submit_inference_check", {**support_inferences(task), "condition_bindings": []}, turn)
        if task.get("phase") == SHARED_INFERENCE_PARAGRAPH:
            path, claim, quote = candidates[task["public_units"][0]["text"].strip().strip("*")]
            (original,) = task["originals"]
            assert original["metadata"]["path"] == path
            assert original["content"] == files[path][1]
            assert claim["body"] not in messages[0].content
            blocked_paragraph = claim == blocked[3] and task["paragraph_id"] == "body:1"
            units = task["units"]
            if any(isinstance(msg, ToolMessage) for msg in messages[2:]):
                pending = last_result(messages)["pending_unit_ids"]
                units = [unit for unit in units if unit["unit_id"] in pending]
            reviewed = []
            for unit in units:
                row = {"unit_id": unit["unit_id"], "verdict": "non_assertive"}
                if unit["text"].strip() != f"**{claim['title']}**":
                    row = {
                        "unit_id": unit["unit_id"],
                        "verdict": "supported",
                        "reason": "The current function implementation directly determines this behavior.",
                        "premise_checks": [source_witness("The returned expression", original["id"], quote)],
                    }
                    if blocked_paragraph and unit["text"].lstrip().startswith("This"):
                        # Deliberately send the same extraneous field as the historical mechanical failures.
                        row["inference_ids"] = ["reachable"]
                reviewed.append(row)
            paragraph_requests.append((path, task["paragraph_id"], tuple(row["unit_id"] for row in reviewed)))
            return call("submit_inference_paragraph", {"unit_reviews": reviewed}, turn)

        sid = task["lead_source_ids"][0]
        if not any(isinstance(msg, ToolMessage) for msg in messages[2:]):
            return call("read_saved_source", {"source_id": sid}, turn)
        _, claim, quote = candidates[task["claim"]["title"]]
        return approve(
            task, claim["body"], turn, non_assertive=f"**{claim['title']}**", limit=f"The proof is scoped to `{quote}`."
        )

    lead, verifier = NativeModel(reviewer), NativeModel(independent)
    entry, state = product(monkeypatch, github, files, lead, verifier)
    result = await entry.run(state)
    assert result["status"] == "partial", result["runtime"]
    assert result["workflow_contract"] == INDEPENDENT_WORKFLOW
    assert result["discovery_scope"]["counts"]["partial"] == 2
    assert result["total_findings"] == 2, result["runtime"]
    assert result["confirmed"] == result["comments_sent"] == len(github.calls) == 1, result["runtime"]
    (verdict,) = result["verdicts"]
    assert verdict["finding_id"] == queued[1]
    assert verdict["approved_text"] == public_text(approved[3])
    (comment,) = github.comments
    assert public_text(approved[3]) in comment["body"]
    assert f"/blob/{github.head}/{approved[0]}" in comment["body"]
    assert blocked[3]["body"] not in comment["body"]

    blocked_requests = [
        units for path, paragraph, units in paragraph_requests if (path, paragraph) == (blocked[0], "body:1")
    ]
    first, *corrections = blocked_requests
    assert len(first) == 2 and corrections == [(first[1],)] * 3
    assert any(path == blocked[0] and paragraph == "title" for path, paragraph, _ in paragraph_requests)
    (unresolved,) = result["runtime"]["unresolved_verifications"]
    assert unresolved["finding_id"] == queued[0]
    assert unresolved["status"] == "paused"
    assert blocked_attempts == [unresolved["id"]]
    (unit_gap,) = unresolved["pause"]["unresolved_editorial_units"]
    assert unit_gap["paragraph_id"] == "body:1"
    assert unit_gap["pending_unit_ids"] == [first[1]]
    assert result["runtime"]["revision_work"] == []
    with closing(DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))) as ledger:
        assert ledger.get_finding(queued[0])["revision"] == 1
        assert ledger.get_outbox(queued[0]) is None
        assert [
            item["id"] for item in ledger.list_verifications() if item["finding_id"] == queued[0]
        ] == blocked_attempts

    def forbidden(*_):
        raise AssertionError("reopening settled work must not request model responses")

    reopened, fresh_state = product(monkeypatch, github, files, NativeModel(forbidden), NativeModel(forbidden))
    again = await reopened.run(fresh_state)
    assert again["status"] == "partial"
    assert again["runtime"] == result["runtime"]
    assert again["findings"] == result["findings"]
    assert again["metrics"] == result["metrics"]
    assert again["deliveries"] == result["deliveries"]
    assert len(github.calls) == 1


async def test_independent_product_finishes_an_equivalent_change_without_findings(
    tmp_path, monkeypatch, independent_profile
):
    github = CommentSink("fixtures/queue", 63)
    path = "queueing.py"
    before = "def has_item(item):\n    if item is None:\n        return False\n    return True\n"
    after = "def has_item(item):\n    return item is not None\n"
    files = {path: (before, after)}
    evidence = []

    def reviewer(messages, turn):
        if turn == 1:
            return call("read_source", {"path": path, "side": "base"}, turn)
        if turn == 2:
            evidence.append(source_id(messages))
            return call("read_source", {"path": path, "side": "head"}, turn)
        if turn == 3:
            evidence.append(source_id(messages))
            return call("read_discovery_scope", {}, turn)
        assert turn == 4
        assert last_result(messages)["counts"] == {"delivered": 1, "partial": 0, "unseen": 0, "unsupported": 0}
        return call("finish_review", {"summary": "The presence check is behaviorally equivalent", "gaps": []}, turn)

    def forbidden(*_):
        raise AssertionError("a completed review with no findings requires no model responses")

    verifier = NativeModel(forbidden)
    entry, state = product(monkeypatch, github, files, NativeModel(reviewer), verifier)
    result = await entry.run(state)
    assert result["status"] == "completed", result["runtime"]
    assert result["discovery_scope"]["outstanding"] == []
    assert result["total_findings"] == result["comments_sent"] == 0
    assert result["metrics"]["usage"]["physical_requests"] == 4
    assert not verifier._inputs and not github.calls
    with closing(DeliveryStore.reopen(next(tmp_path.rglob("review.sqlite")))) as ledger:
        base, head = (ledger.get_source(identity) for identity in evidence)
        assert (base["snapshot_side"], base["content"]) == ("base", before.encode())
        assert (head["snapshot_side"], head["content"]) == ("head", after.encode())
        assert ledger.list_verifications() == []

    reopened, fresh_state = product(monkeypatch, github, files, NativeModel(forbidden), verifier)
    assert await reopened.run(fresh_state) == result
    assert not verifier._inputs and not github.calls
