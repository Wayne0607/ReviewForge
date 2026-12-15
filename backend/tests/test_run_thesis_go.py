"""Exercise the Go experiment harness without credentials or provider traffic."""

import io
import json
import tarfile
from argparse import Namespace
from unittest.mock import AsyncMock

import httpx
import pytest
from langchain_core.messages import AIMessage

from scripts import run_thesis_go as go


def outbound(url=go.BASE, model=go.MODEL):
    return httpx.Request(
        "POST",
        url + "/chat/completions",
        headers={"authorization": "dummy-authorization"},
        json={"model": model, "messages": [{"content": "dummy-source"}]},
    )


def reply(model=go.MODEL, source="go", cost=0):
    return httpx.Response(
        200,
        json=dict(
            model=model,
            choices=[{"finish_reason": "stop"}],
            usage={"total_tokens": 123, "opencode": {"billing_source": source}, "cost": cost},
        ),
    )


async def test_rejected_input_precedes_settings(tmp_path, monkeypatch):
    def forbidden(path):
        pytest.fail("must check frozen inputs first")

    monkeypatch.setattr(go, "settings", forbidden)
    path = tmp_path / "manifest.json"
    path.write_text('{"prs":[]}')
    with pytest.raises(ValueError, match="frozen"):
        await go.main(Namespace(inputs=path, pr=[1], settings=tmp_path))


def test_missing_settings_do_not_create_keys(tmp_path):
    with pytest.raises(ValueError, match="Missing encrypted"):
        go.settings(tmp_path)

    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("request_args", [{"url": "https://example.org"}, {"model": go.MODEL + "-free"}])
async def test_unexpected_routes_stop_before_send(tmp_path, monkeypatch, request_args):
    send = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    meter = go.Receipts(tmp_path, 2)
    with pytest.raises(RuntimeError, match="Unexpected provider"):
        await meter.send(outbound(**request_args))
    with pytest.raises(RuntimeError, match="provider stop"):
        await meter.send(outbound())
    send.assert_not_awaited()


@pytest.mark.parametrize("overrides", [{"source": "other"}, {"cost": 0.01}, {"model": go.MODEL + "-free"}])
async def test_bad_receipt_latches_stop(tmp_path, monkeypatch, overrides):
    send = AsyncMock(return_value=reply(**overrides))
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    meter = go.Receipts(tmp_path, 2)
    with pytest.raises(RuntimeError, match="not confirmed"):
        await meter.send(outbound())
    with pytest.raises(RuntimeError, match="provider stop"):
        await meter.send(outbound())
    assert send.await_count == 1
    assert not json.loads((tmp_path / "01.json").read_bytes())["ok"]


async def test_meter_stops_on_disconnect_and_counts_unknown_usage(tmp_path, monkeypatch):
    send = AsyncMock(side_effect=httpx.ConnectError("offline"))
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    meter = go.Receipts(tmp_path, 2)
    with pytest.raises(httpx.ConnectError):
        await meter.send(outbound())
    assert meter.stopped and meter.count == 1
    row = json.loads((tmp_path / "01.json").read_bytes())
    assert row["error"] == "ConnectError" and "usage" not in row


async def test_meter_bounds_requests_and_keeps_only_metadata(tmp_path, monkeypatch):
    send = AsyncMock(return_value=reply())
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    meter = go.Receipts(tmp_path, 1)
    await meter.send(outbound())
    assert send.await_args.args[0].headers["x-opencode-session"] == meter.session
    assert not meter.stopped
    with pytest.raises(RuntimeError, match="limit"):
        await meter.send(outbound())
    assert send.await_count == 1
    assert all("dummy-" not in file.read_text() for file in tmp_path.iterdir())
    with pytest.raises(FileExistsError):
        go.write(tmp_path / "01.json", {})


async def test_single_sees_only_patch_and_pipeline_has_pinned_dependency():
    item = {
        "input_sha256": "abc",
        "sources": {"change.py": "foo()", "rules.py": "def foo(): pass"},
        "file_diffs": {"change.py": "+foo()"},
    }

    class Model:
        def get_llm(self, role):
            assert role == "correctness_reviewer"
            return self

        async def ainvoke(self, messages):
            assert messages[1].content == "### change.py\n+foo()"
            return AIMessage(content='{"findings":[]}')

    assert (await go.single(item, Model()))["comments"] == []
    github = go.FixtureGitHub(item)
    with pytest.raises(ValueError, match="revision"):
        await github.get_repo_tarball("demo/test", "old")
    archive = await github.get_repo_tarball("demo/test", "abc")
    with tarfile.open(fileobj=io.BytesIO(archive)) as snapshot:
        assert snapshot.extractfile("fixtures/rules.py").read() == b"def foo(): pass"
    await github.post_review_comment("demo/test", 1, "abc", "change.py", 1, "local")
    assert github.posted_comments == [dict(file="change.py", line=1, body="local")]


def test_receipt_audit_rejects_missing_responses_and_unexpected_model(tmp_path):
    from scripts.audit_thesis_go import verify_usage

    go.write(tmp_path / "01.request.json", dict(model=go.MODEL))
    with pytest.raises(ValueError, match="Unmatched"):
        verify_usage(tmp_path, 1)
    go.write(tmp_path / "01.json", dict(ok=True, status=200, model=go.MODEL + "-free", usage={}))
    with pytest.raises(ValueError, match="Unverified"):
        verify_usage(tmp_path, 1)


@pytest.mark.parametrize("partial", [True, False])
def test_terminal_audit_separates_legacy_health_from_coverage(tmp_path, partial):
    from scripts.audit_thesis_go import audit

    go.write(tmp_path / "01.request.json", dict(model=go.MODEL))
    go.write(
        tmp_path / "01.json",
        dict(
            ok=True,
            status=200,
            model=go.MODEL,
            usage=dict(
                opencode=dict(billing_source="go", allowance=0.00000123),
                cost=0,
                total_tokens=15,
                prompt_tokens=10,
                completion_tokens=5,
            ),
        ),
    )
    summary = dict(total_findings=0)
    if partial:
        summary["status"] = "partial"
    go.write(
        tmp_path / "result.json",
        dict(
            input_sha256="sha",
            provider_stop=False,
            requests=1,
            status=summary.get("status", "unknown"),
            summary=summary,
            findings=[],
            comments=[],
            seconds=1,
        ),
    )
    events = tmp_path / "events"
    events.mkdir()
    log = events / "run.jsonl"
    records = [
        dict(_event="planner.completed", round=0, task_count=0),
        dict(
            _event="evaluation.telemetry",
            failures=dict(operationally_incomplete=partial),
            coverage=dict(status="incomplete"),
        ),
        dict(_event="review.completed"),
    ]
    log.write_text("\n".join(map(json.dumps, records)))
    answer = dict(name="abc", input_sha256="sha", pr_number=1, repaired=True)
    result = audit(tmp_path, "v500", answer)
    assert result["status"] == ("partial" if partial else "completed")
    assert result["v3_coverage"] == "incomplete" and result["go_allowance_usd"] == "0.00000123"
    log.write_text("\n".join(map(json.dumps, records[:-1])))
    with pytest.raises(ValueError, match="terminal state"):
        audit(tmp_path, "v500", answer)


async def test_single_cli_uses_guarded_transport_and_isolated_output(tmp_path, monkeypatch):
    import hashlib

    from reviewforge.core.config import LLMConfig

    cfg = LLMConfig(base_url=go.BASE, api_key="test-only", model=go.MODEL)
    monkeypatch.setattr(go, "settings", lambda _: Namespace(llm=cfg))
    inputs = tmp_path / "inputs.json"
    go.write(inputs, {"prs": [dict(pr_number=1, input_sha256="abc", file_diffs={"change.py": "+f()"})]})
    monkeypatch.setattr(go, "INPUTS", hashlib.sha256(inputs.read_bytes()).hexdigest())

    async def offline(transport, request):
        assert request.headers["x-opencode-session"].startswith("reviewforge-thesis-")
        body = reply().json()
        body["choices"][0].update(index=0, message={"role": "assistant", "content": '{"findings":[]}'})
        return httpx.Response(200, json=body)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    args = Namespace(
        pr=[1], mode="single", limit_optional_retries=False, inputs=inputs, out=tmp_path / "runs", settings=tmp_path
    )
    await go.main(args)
    summary = json.loads((args.out / "single-01" / "result.json").read_bytes())
    assert summary["requests"] == 1 and not summary["provider_stop"]
    with pytest.raises(FileExistsError):
        await go.main(args)


def test_optional_history_counts_repeated_focus_not_attempt_label(tmp_path):
    from scripts.audit_optional_retries import audit_slot

    go.write(
        tmp_path / "binding.json",
        dict(model=go.MODEL, pipeline="legacy", v3=dict(enabled=True, coverage_max_attempts=2)),
    )
    events = tmp_path / "events"
    bodies = tmp_path / "wire-bodies"
    events.mkdir()
    bodies.mkdir()
    checks = []
    wire = []
    for i, unit in enumerate(("a", "b", "a")):
        checks.append(
            dict(
                _event="v3.coverage.cell_reviewed",
                unit_id=unit,
                dimension="performance",
                unit_specific_findings=int(i == 2),
                attempt=2,
            )
        )
        wire.append(dict(phase="started", id=str(i)))
        wire.append(
            dict(phase="finished", id=str(i), actual_model=go.MODEL, complete=True, usage=dict(total_tokens=i + 1))
        )
        focus = f"Targeted coverage closure. Focus on: path=demo.py, symbol={unit}, lines=1-2, dimension=performance."
        go.write(bodies / f"{i}-request.json", dict(messages=[{}, dict(content=focus)], model=go.MODEL))
    (tmp_path / "wire.jsonl").write_text("\n".join(map(json.dumps, wire)))
    log = events / "events.jsonl"
    log.write_text("\n".join(map(json.dumps, checks)))
    perf, compat = list(audit_slot(tmp_path))
    assert perf["first"] == 2 and perf["repeated"] == perf["repeated_with_unit_findings"] == 1
    assert perf["repeat_tokens"] == 3 and not compat["repeat_tokens"]
    log.write_text("\n".join(map(json.dumps, checks[:-1])))
    with pytest.raises(ValueError, match="counts disagree"):
        list(audit_slot(tmp_path))


def test_retry_comparison_checks_policy_and_skipped_dimensions(tmp_path, monkeypatch):
    from scripts import audit_thesis_go as audit

    old, new = tmp_path / "baseline", tmp_path / "limited"
    old.mkdir()
    (new / "events").mkdir(parents=True)
    go.write(old / "result.json", {})
    go.write(new / "result.json", dict(limit_optional_retries=True))
    for folder in (old, new):
        go.write(folder / "01.request.json", dict(sha256="same"))
        go.write(folder / "02.request.json", dict(sha256=folder.name))
    monkeypatch.setattr(
        audit, "audit", lambda *_: dict(requests=2, findings=0, comments=0, tokens=23, v3_coverage="incomplete")
    )
    log = new / "events" / "test.jsonl"
    events = [
        dict(_event="v3.coverage.cell_reviewed", unit_id="a", dimension="performance", unit_specific_findings=0),
        dict(_event="v3.coverage.optional_retry_skipped", unit_id="a", dimension="performance", wave=1),
    ]
    log.write_text("\n".join(map(json.dumps, events)))
    result = audit.retry_comparison(old, new, {})
    assert result["identical_prefix"] == 1 and result["skipped"] == "performance"
    with pytest.raises(ValueError, match="original full-budget"):
        audit.retry_comparison(new, old, {})
    log.write_text(log.read_text().replace("performance", "correctness"))
    with pytest.raises(ValueError, match="Inconsistent optional"):
        audit.retry_comparison(old, new, {})


async def test_public_run_read_timeout_is_local_and_preserves_other_timeouts(tmp_path, monkeypatch):
    send = AsyncMock(side_effect=[httpx.ReadTimeout("slow"), reply(), reply(cost=0.1)])
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    meter = go.Receipts.for_public_pr(tmp_path)
    req = outbound()
    req.extensions["timeout"] = {"read": 120, "connect": 7, "pool": 4, "write": 8}
    with pytest.raises(httpx.ReadTimeout):
        await meter.send(req)
    assert req.extensions["timeout"] == {"read": 900, "connect": 7, "pool": 4, "write": 8}
    assert not meter.stopped and meter.limit is None
    assert json.loads((tmp_path / "01.json").read_bytes())["error"] == "ReadTimeout"
    assert (await meter.send(outbound())).is_success
    with pytest.raises(RuntimeError, match="not confirmed"):
        await meter.send(outbound())
    assert meter.stopped and meter.count == 3
    with pytest.raises(RuntimeError, match="provider stop"):
        await meter.send(outbound())
    assert send.await_count == 3


@pytest.mark.parametrize("status", [502, 503, 504])
async def test_public_gateway_error_reaches_sdk_and_does_not_block_sibling(tmp_path, monkeypatch, status):
    gateway_error = httpx.Response(status, text="upstream unavailable")
    send = AsyncMock(side_effect=[gateway_error, reply()])
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    meter = go.Receipts.for_public_pr(tmp_path)
    assert await meter.send(outbound()) is gateway_error
    first = json.loads((tmp_path / "01.json").read_bytes())
    assert first["status"] == status and not first["ok"] and not first["usage"]
    assert not meter.stopped
    assert (await meter.send(outbound())).is_success
    assert send.await_count == 2
