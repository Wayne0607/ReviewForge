import assert from "node:assert/strict";
import { test } from "node:test";
import { execFileSync } from "node:child_process";
import { mkdtemp, readFile, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { createAssistantMessageEventStream, type AssistantMessage } from "@earendil-works/pi-ai";
import { SessionManager } from "@earendil-works/pi-coding-agent";
import { HostClient } from "../src/rpc.js";
import { ENDPOINT, MODEL, receiptedStream, runReview, type ProviderStream, type RuntimeConfig } from "../src/runtime.js";

const root = fileURLToPath(new URL("../../", import.meta.url));
const python = process.env.REVIEWFORGE_TEST_PYTHON ?? "python";
const policy = { model: MODEL, endpoint: ENDPOINT, max_requests: 48, max_tokens: 320000, max_output_tokens: 2048, sdk: "1.7.0-test" };

async function fixture(extraPolicy: Record<string, unknown> = {}) {
  const directory = await mkdtemp(join(tmpdir(), "reviewforge-pi-"));
  const git = (...args: string[]) => execFileSync("git", ["-c", "commit.gpgsign=false", ...args], { cwd: directory, encoding: "utf8" }).trim();
  git("init", "-q");
  git("config", "user.name", "Pi fixture");
  git("config", "user.email", "fixture@example.test");
  await writeFile(join(directory, "app.py"), "def total(value):\n    return value + 1\n");
  git("add", "."); git("commit", "-qm", "before");
  const base = git("rev-parse", "HEAD");
  await writeFile(join(directory, "app.py"), "def total(value):\n    return value - 1\n");
  git("commit", "-qam", "after");
  const head = git("rev-parse", "HEAD");
  const stateDir = join(directory, "state");
  const createHost = async () => {
    const host = new HostClient(python, resolve(root, "backend/src"));
    await host.call("initialize", { repo: directory, base, head, repo_name: "fixture/repo", state_dir: stateDir, policy: { ...policy, ...extraPolicy } });
    return host;
  };
  return { directory, stateDir, createHost, base, head };
}

const call = (id: string, name: string, args: Record<string, any>) => ({ type: "toolCall" as const, id, name, arguments: args });
function scripted(answers: Array<(context: any) => any[]>, requests: any[], inputTokens = 900): ProviderStream {
  return ((model, context, options) => {
    requests.push(structuredClone(context));
    const next = answers.shift();
    assert(next, "unexpected extra provider request");
    const content = next(context);
    const message: AssistantMessage = {
      role: "assistant", api: model.api, provider: model.provider, model: model.id,
      content, stopReason: content.some((c) => c.type === "toolCall") ? "toolUse" : "stop", timestamp: Date.now(),
      usage: { input: inputTokens, output: 100, cacheRead: 0, cacheWrite: 0, totalTokens: inputTokens + 100,
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
    };
    const stream = createAssistantMessageEventStream();
    queueMicrotask(() => {
      stream.push({ type: "start", partial: message });
      stream.push({ type: "done", reason: message.stopReason as "toolUse" | "stop", message });
      stream.end();
    });
    return stream;
  }) as ProviderStream;
}

function records(context: any): Record<string, any> {
  const all: Record<string, any> = {};
  function scan(value: any) {
    if (typeof value === "string") { try { scan(JSON.parse(value)); } catch {} }
    else if (Array.isArray(value)) value.forEach(scan);
    else if (value && typeof value === "object") for (const [key, item] of Object.entries(value)) {
      if (key.startsWith("source_") && typeof (item as any)?.text === "string") all[key] = item;
      scan(item);
    }
  }
  scan(context);
  return all;
}

test("full Coding Agent performs discovery, independent verification and zero-request terminal restart", async () => {
  const f = await fixture();
  const requests: any[] = [];
  const config: RuntimeConfig = {
    stateDir: f.stateDir, apiKey: "offline-test-key", maxOutputTokens: 2048, thinkingLevel: "off",
    providerStream: scripted([
      (context) => {
        const tools = context.messages.flatMap((m: any) => m.role === "system" ? m.toolsAdded ?? [] : []);
        assert(tools.length > 0);
        assert(tools.every((t: any) => !["bash", "write", "edit", "post_comment"].includes(t.name)));
        return [call("base", "read_source", { path: "app.py", side: "base" }), call("head", "read_source", { path: "app.py", side: "head" })];
      },
      (context) => {
        const originals = records(context);
        assert.equal(Object.keys(originals).length, 2);
        assert(Object.values(originals).some((s) => s.text.includes("value + 1")));
        assert(Object.values(originals).some((s) => s.text.includes("value - 1")));
        return [call("candidate", "submit_candidate", {
          candidate: { file: "app.py", line: 2, severity: "warning", category: "correctness", message: "正数输入现在得到错误的减法结果。" },
          evidence_ids: Object.keys(originals),
        })];
      },
      (context) => {
        assert(!JSON.stringify(context).includes("已比较变更与调用契约"), "verifier inherited discovery reasoning");
        assert(!context.messages.flatMap((m: any) => m.role === "system" ? m.toolsAdded ?? [] : []).some((t: any) => t.name === "submit_candidate"));
        const originals = records(context);
        return [call("verdict", "record_verdict", {
          outcome: "confirmed", reason: "双侧原文证实原加法被改成减法，导致调用结果错误。",
          approval: JSON.parse(context.messages.find((m: any) => m.role === "user").content[0].text).approval,
          citations: Object.keys(originals).map((source_id) => ({ source_id, start_line: 2, end_line: 2 })), missing_evidence: [],
        })];
      },
      (context) => {
        assert(JSON.stringify(context).includes("Independent verdict navigation"));
        return [call("finish", "finish_review", { summary: "已比较变更与调用契约。", gaps: [] })];
      },
    ], requests),
  };
  let host = await f.createHost();
  try {
    const result = await runReview(host, config);
    assert.equal(result.status, "completed", JSON.stringify(result));
    assert.equal(result.review_comments.length, 1);
    assert.equal(result.usage.requests, 4);
    assert.equal(result.usage.known_tokens, 4000);
    assert.equal(result.usage.uncertain_requests, 0);
    assert.equal(requests.length, 4);
    assert.equal(result.sessions.length, 2);
    assert(result.sessions.every((s: any) => s.file.endsWith(".jsonl")));
  } finally { await host.close(); }
  const before = await readFile(join(f.stateDir, "review.sqlite"));
  const reportBefore = await stat(join(f.stateDir, "result.json"));
  host = await f.createHost();
  try {
    const again = await runReview(host, { ...config, apiKey: "", providerStream: () => { throw new Error("terminal restart called provider"); } });
    assert.equal(again.review_comments.length, 1);
    assert.equal(requests.length, 4);
  } finally { await host.close(); }
  assert.deepEqual(await readFile(join(f.stateDir, "review.sqlite")), before);
  assert.equal((await stat(join(f.stateDir, "result.json"))).mtimeMs, reportBefore.mtimeMs);
});

test("independent revision feedback corrects the same candidate before discovery finishes", async () => {
  const f = await fixture();
  const host = await f.createHost();
  const requests: any[] = [];
  let candidateId = "";
  const corrected = "输入1现在返回0，原先返回2。";
  try {
    const result = await runReview(host, {
      stateDir: f.stateDir, apiKey: "offline", maxOutputTokens: 2048, thinkingLevel: "off",
      providerStream: scripted([
        () => [call("read", "read_source", { path: "app.py" })],
        (context) => [call("candidate", "submit_candidate", { candidate: { file: "app.py", line: 2, severity: "warning", category: "correctness", message: "所有正数都得到负数。" }, evidence_ids: Object.keys(records(context)) })],
        (context) => {
          const initial = JSON.parse(context.messages.find((m: any) => m.role === "user").content[0].text);
          candidateId = initial.claim.id;
          assert(!JSON.stringify(context).includes("verification_feedback"));
          return [call("correct", "record_verdict", { outcome: "revise", reason: "输入1返回0；原稿不能声称所有正数均变负数。", citations: Object.keys(records(context)).map((source_id) => ({ source_id, start_line: 2, end_line: 2 })), missing_evidence: [] })];
        },
        (context) => {
          assert(JSON.stringify(context).includes("原稿不能声称所有正数"));
          return [call("revise", "revise_candidate", { candidate_id: candidateId, revision: 1, reason: "修正算例", candidate: { file: "app.py", line: 2, severity: "warning", category: "correctness", message: corrected }, evidence_ids: Object.keys(records(context)) })];
        },
        (context) => [call("approve", "record_verdict", { outcome: "confirmed", approval: JSON.parse(context.messages.find((m: any) => m.role === "user").content[0].text).approval, reason: "原文支持修正后的具体算例。", citations: Object.keys(records(context)).map((source_id) => ({ source_id, start_line: 2, end_line: 2 })), missing_evidence: [] })],
        () => [call("finish", "finish_review", { summary: "改稿经独立批准", gaps: [] })],
      ], requests),
    });
    assert.equal(result.status, "completed", JSON.stringify(result));
    assert.equal(result.review_comments[0].id, candidateId);
    assert.equal(result.review_comments[0].body, corrected);
    assert.equal(result.sessions.length, 3);
    assert.equal(requests.length, 6);
  } finally { await host.close(); }
});

test("native compaction is receipted and creates a durable source-exposure epoch", async () => {
  const f = await fixture({ max_tokens: 10000000 });
  const host = await f.createHost();
  const requests: any[] = [];
  const main = scripted([
    () => [{ type: "text", text: "investigation context ".repeat(7000) }, call("read", "read_source", { path: "app.py" })],
    () => [call("finish", "finish_review", { summary: "压缩后结束", gaps: [] })],
  ], requests, 30000);
  const provider: ProviderStream = ((model, context, options) => {
    if (JSON.stringify(context).includes("You are a context summarization assistant")) {
      return scripted([() => [{ type: "text", text: "Changed arithmetic was inspected. No unresolved question. Original IDs must be reread before citation." }]], requests)(model, context, options);
    }
    return main(model, context, options);
  }) as ProviderStream;
  try {
    const result = await runReview(host, { stateDir: f.stateDir, apiKey: "offline", maxOutputTokens: 2048, thinkingLevel: "off", contextTargetTokens: 24000, providerStream: provider });
    assert.equal(result.status, "completed", JSON.stringify(result));
    const entries = (await readFile(result.sessions[0].file, "utf8")).trim().split("\n").map((line) => JSON.parse(line));
    assert(entries.some((entry) => entry.type === "compaction"), "SDK never compacted");
    assert(requests.some((context) => JSON.stringify(context).includes("You are a context summarization assistant")));
    assert.equal(result.usage.requests, requests.length, "summary bypassed accounting");
    const epoch = execFileSync(python, ["-c", "import sqlite3,sys; d=sqlite3.connect(sys.argv[1]); print(d.execute('select max(epoch) from epochs').fetchone()[0])", join(f.stateDir, "review.sqlite")], { encoding: "utf8" }).trim();
    assert.equal(epoch, "1");
  } finally { await host.close(); }
});

test("SDK uses one continuous discovery session and preserves explicit unresolved questions", async () => {
  const f = await fixture();
  const host = await f.createHost();
  const requests: any[] = [];
  try {
    const result = await runReview(host, {
      stateDir: f.stateDir, apiKey: "offline", maxOutputTokens: 2048, thinkingLevel: "off",
      providerStream: scripted([
        () => [call("q", "save_question", { key: "caller", question: "调用方是否依赖正数？", next_evidence: "caller.py 的原文" })],
        (context) => {
          assert(JSON.stringify(context).includes("调用方是否依赖正数"));
          return [call("f", "finish_review", { summary: "缺少调用契约", gaps: ["调用方尚未取得"] })];
        },
      ], requests),
    });
    assert.equal(result.status, "partial");
    assert.equal(result.review_comments.length, 0);
    assert.equal(result.sessions.length, 1);
    assert.equal(result.sessions[0].result.open_questions.length, 1);
    assert.equal(requests.length, 2);
  } finally { await host.close(); }
});

test("saved response replay bypasses provider while an uncertain request never reissues", async () => {
  const f = await fixture();
  const host = await f.createHost();
  try {
    await host.call("open_session", { identity: "discovery", role: "discovery", candidate: "" });
    const context: any = { messages: [{ role: "user", content: [{ type: "text", text: "fixed input" }], timestamp: 100 }], tools: [] };
    const admitted = await host.call("reserve", { session: "discovery", context, output_tokens: 2048 });
    const stream = receiptedStream(host, "discovery", {
      stateDir: f.stateDir, apiKey: "offline", maxOutputTokens: 2048,
      providerStream: () => { throw new Error("must not dispatch"); },
    });
    const { getBuiltinModel } = await import("@earendil-works/pi-ai/providers/all");
    const model = getBuiltinModel("opencode-go", MODEL);
    const uncertain = await stream(model, context).result();
    assert.equal(uncertain.stopReason, "error");
    assert.match(uncertain.errorMessage ?? "", /unknown outcome/);
    const response: AssistantMessage = { ...uncertain, errorMessage: undefined, stopReason: "stop", content: [{ type: "text", text: "durable" }] };
    await host.call("receipt", { identity: admitted.id, response, raw_usage: { total_tokens: 1000 } });
    const saved = await stream(model, context).result();
    assert.deepEqual(saved.content, response.content);
    assert.equal((await host.call("result")).usage.requests, 1);
  } finally { await host.close(); }
});

test("a process-loss tool checkpoint resumes the exact native session and replays its committed receipt", async () => {
  const f = await fixture();
  let host = await f.createHost();
  const opened = await host.call("open_session", { identity: "discovery", role: "discovery", candidate: "" });
  const manager = SessionManager.create(join(f.stateDir, "pi-config"), join(f.stateDir, "sessions"));
  const user: any = { role: "user", content: [{ type: "text", text: JSON.stringify(opened.initial) }], timestamp: 10 };
  manager.appendMessage(user);
  const assistant: AssistantMessage = {
    role: "assistant", api: "openai-completions", provider: "opencode-go", model: MODEL,
    content: [call("committed-read", "read_source", { path: "app.py" })], stopReason: "toolUse", timestamp: 11,
    usage: { input: 900, output: 100, cacheRead: 0, cacheWrite: 0, totalTokens: 1000,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
  };
  const request = await host.call("reserve", { session: "discovery", context: { messages: [user] }, output_tokens: 2048 });
  await host.call("receipt", { identity: request.id, response: assistant, raw_usage: { total_tokens: 1000 } });
  manager.appendMessage(assistant);
  await host.call("set_session_file", { identity: "discovery", file: manager.getSessionFile() });
  await host.call("tool", { session: "discovery", call_id: "committed-read", name: "read_source", args: { path: "app.py" } });
  // Simulate loss after the SQLite tool transaction, before its native transcript receipt.
  await host.close();
  host = await f.createHost();
  const requests: any[] = [];
  try {
    const result = await runReview(host, {
      stateDir: f.stateDir, apiKey: "offline", maxOutputTokens: 2048, thinkingLevel: "off",
      providerStream: scripted([
        (context) => {
          assert.equal(context.messages.filter((m: any) => m.role === "toolResult" && m.toolCallId === "committed-read").length, 1);
          assert.equal(Object.keys(records(context)).length, 1);
          return [call("finish-recovered", "finish_review", { summary: "从原始工具回执恢复并完成检查。", gaps: [] })];
        },
      ], requests),
    });
    assert.equal(result.status, "completed");
    assert.equal(result.sessions[0].file, manager.getSessionFile());
    assert.equal(result.usage.requests, 2);
    assert.equal(requests.length, 1);
  } finally { await host.close(); }
});

test("interrupting a review retains saved candidates and starts no later verification request", async () => {
  const f = await fixture();
  const host = await f.createHost();
  const controller = new AbortController();
  const requests: any[] = [];
  try {
    const result = await runReview(host, {
      stateDir: f.stateDir, apiKey: "offline", maxOutputTokens: 2048,
      thinkingLevel: "off", signal: controller.signal,
      providerStream: scripted([
        () => [call("read", "read_source", { path: "app.py" })],
        (context) => [call("candidate", "submit_candidate", {
          candidate: { file: "app.py", line: 2, severity: "warning", category: "correctness", message: "待独立核验的错误结果。" },
          evidence_ids: Object.keys(records(context)),
        })],
        () => {
          controller.abort();
          return [{ type: "text", text: "用户中断调查。" }];
        },
      ], requests),
    });
    assert.equal(result.status, "partial");
    assert.equal(result.findings.length, 1);
    assert.equal(result.review_comments.length, 0);
    assert.equal(result.sessions.length, 2);
    assert.equal(requests.length, 3);
  } finally { await host.close(); }
});

test("CLI freezes a declared PR file list separately from commit-tree comparison without model calls", async () => {
  const f = await fixture();
  const manifest = join(f.directory, "pr-scope.json");
  await writeFile(manifest, JSON.stringify({ version: 1, repo: "fixture/repo", base_sha: f.base, head_sha: f.head,
    file_list_complete: true, files: [{ filename: "app.py", status: "modified" }] }));
  const output = execFileSync(process.execPath, ["--import", "tsx", "src/cli.ts", "--repo", f.directory,
    "--base", f.base, "--head", f.head, "--repo-name", "fixture/repo", "--change-manifest", manifest,
    "--state-dir", f.stateDir, "--python", python, "--preflight"], {
    cwd: resolve(root, "pi-runtime"), encoding: "utf8", env: { ...process.env, REVIEWFORGE_PI_API_KEY: "" },
  });
  assert.equal(JSON.parse(output).model_requests, 0);
  const binding = JSON.parse(execFileSync(python, ["-c",
    "import sqlite3,sys; db=sqlite3.connect(sys.argv[1]); print(db.execute('select binding from run').fetchone()[0])",
    join(f.stateDir, "review.sqlite")], { encoding: "utf8" }));
  assert.equal(binding.snapshot.change_scope.kind, "declared-pr");
  assert.deepEqual(Object.keys(binding.snapshot.changes), ["app.py"]);
  assert.deepEqual(binding.snapshot.initial_change_navigation.unavailable_patches, ["app.py"]);
});

test("the SDK uses the effective output ceiling and retains an explained truncated response", async () => {
  const f = await fixture();
  const host = await f.createHost();
  let requests = 0;
  let sdkCeiling = 0;
  try {
    const result = await runReview(host, {
      stateDir: f.stateDir, apiKey: "offline", maxOutputTokens: 2048, thinkingLevel: "off",
      providerStream: ((model, _context, options) => {
        requests++;
        sdkCeiling = model.maxTokens;
        assert.equal(options?.maxTokens, 2048);
        const message: AssistantMessage = {
          role: "assistant", api: model.api, provider: model.provider, model: model.id,
          content: [{ type: "thinking", thinking: "Analysis stopped at the configured output ceiling." }],
          stopReason: "length", timestamp: Date.now(),
          usage: { input: 900, output: 2048, cacheRead: 0, cacheWrite: 0, totalTokens: 2948,
            cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
        };
        const stream = createAssistantMessageEventStream();
        queueMicrotask(() => {
          stream.push({ type: "start", partial: message });
          stream.push({ type: "done", reason: "length", message });
          stream.end();
        });
        return stream;
      }) as ProviderStream,
    });
    assert.equal(sdkCeiling, 2048);
    assert.equal(requests, 1);
    assert.equal(result.status, "partial");
    assert.match(result.sessions[0].result.gaps[0], /output limit.*2048/);
    const entries = (await readFile(result.sessions[0].file, "utf8")).trim().split("\n").map((line) => JSON.parse(line));
    assert(entries.some((entry: any) => entry.message?.stopReason === "length"));
    assert(!entries.some((entry: any) => entry.type === "context_edit"));
    assert.equal(result.usage.known_tokens, 2948);
  } finally { await host.close(); }
});

for (const mode of ["independent", "collaborative"]) {
  test(`${mode} Pi perspectives revise the exact feedback target during one bounded closure`, async () => {
    const f = await fixture({ investigation_mode: mode, max_tokens: 500000 });
    const requests: any[] = [];
    const steps = { contract: 0, consumer: 0, verifier: 0 };
    const hypothesis = {
      trigger: "A caller uses total(1)", base_behavior: "Returns 2", head_behavior: "Returns 0",
      impact: "The returned count is two below the existing contract",
    };
    const finding = {
      file: "app.py", line: 2, severity: "warning", category: "correctness", message: "计数结果现在总是负数。",
    };
    const corrected = { ...finding, message: "输入 1 的计数结果从 2 变成 0。" };
    let revisionArgs: Record<string, any>;
    const trace: string[] = [];
    const provider: ProviderStream = (model, context, opts) => {
      const first = context.messages.find((message) => message.role === "user") as any;
      const initial = JSON.parse(first.content[0].text);
      const text = JSON.stringify(context);
      if (initial.claim) {
        steps.verifier++;
        trace.push("verification");
        assert(!text.includes("consumer-private-marker"));
        assert(!text.includes("base contract observation"));
        assert(!text.includes("record_investigation"));
        const citations = Object.keys(records(context)).map((source_id) => ({ source_id, start_line: 2, end_line: 2 }));
        assert.equal(citations.length, 2);
        assert.equal(initial.revision, steps.verifier);
        if (initial.revision === 1) {
          assert.equal(initial.claim.message, finding.message);
          return scripted([() => [call("request-revision", "record_verdict", {
            outcome: "revise", reason: "输入 1 时返回 0，请修正原稿中的总是负数。", citations, missing_evidence: [],
          })]], requests)(model, context, opts);
        }
        assert.equal(initial.revision, 2);
        assert.equal(initial.claim.id, revisionArgs.candidate_id);
        assert.equal(initial.claim.message, corrected.message);
        assert.equal(initial.approval.revision, 2);
        return scripted([() => [call("approve", "record_verdict", {
          outcome: "confirmed", reason: "同输入条件下由加一改成减一。", approval: initial.approval,
          citations, missing_evidence: [],
        })]], requests)(model, context, opts);
      }
      const worker = initial.perspective.startsWith("Compare") ? "contract" : "consumer";
      const step = steps[worker]++;
      const work_id = initial.investigations.items[0].work_id;
      const closure = context.messages.some((message) => {
        if (message.role !== "user" || typeof message.content === "string") return false;
        const part = message.content[0];
        return part?.type === "text" && JSON.parse(part.text).phase === "closure";
      });
      if (step < 2) assert(!closure);
      const answers: Array<(ctx: any) => any[]> = [() => {
        if (step === 0) return [
          call("read-base", "read_source", { path: "app.py", side: "base" }),
          call("read-head", "read_source", { path: "app.py", side: "head" }),
        ];
        if (step === 1) {
          const evidence_ids = Object.keys(records(context));
          assert.equal(evidence_ids.length, 2);
          assert(!text.includes("base contract observation") && !text.includes("consumer-private-marker"));
          const observation = worker === "contract" ? "base contract observation" : "consumer reaches total(1)";
          return [
            call("observe", "record_investigation", { work_id, outcome: "assessed", observation,
              reason: worker === "contract" ? "compared behavior" : "consumer-private-marker", evidence_ids }),
            ...(worker === "contract" ? [call("submit", "submit_candidate", { candidate: finding, hypothesis, evidence_ids })] : []),
            call("checkpoint", "finish_review", { summary: "First pass saved", gaps: [] }),
          ];
        }
        if (step === 2) {
          trace.push(`${worker}-closure`);
          assert(closure);
          assert.equal(steps.verifier, 1);
          assert(!text.includes("consumer-private-marker") || worker === "consumer");
          return [call("exchange", "read_work", { view: "exchange", work_id }),
            call("feedback", "read_work", { view: "feedback", work_id })];
        }
        const resultFor = (id: string) => context.messages.find(
          (message: any) => message.role === "toolResult" && message.toolCallId === id,
        ) as any;
        const payload = (id: string) => JSON.parse(resultFor(id).content[0].text);
        if (step === 3) {
          const received = payload("exchange").peer_observations;
          assert.equal(received.length, mode === "collaborative" ? 1 : 0);
          if (received.length) {
            assert.equal(received[0].observation, worker === "contract" ? "consumer reaches total(1)" : "base contract observation");
            assert(!Object.hasOwn(received[0], "reason"));
          }
          const feedback = payload("feedback").feedback;
          assert.equal(feedback.length, worker === "contract" ? 1 : 0);
          assert(!text.includes("consumer-private-marker") || worker === "consumer");
          if (worker === "contract") {
            const { candidate_id, expected_revision, outcome } = feedback[0];
            assert.equal(outcome, "revise");
            assert.equal(expected_revision, 1);
            assert(!Object.hasOwn(feedback[0], "revision"));
            revisionArgs = {
              candidate_id, expected_revision, reason: "修正受影响的算例", candidate: corrected,
              evidence_ids: Object.keys(records(context)), hypothesis,
            };
            return [call("future-revision", "revise_candidate", { ...revisionArgs, expected_revision: 2 })];
          }
        }
        if (step === 4) {
          assert(resultFor("future-revision").isError);
          assert.match(resultFor("future-revision").content[0].text, /expected_revision=1/);
          return [call("revise", "revise_candidate", revisionArgs)];
        }
        if (step === 5) {
          const receipt = payload("revise");
          assert.equal(receipt.candidate_id, revisionArgs.candidate_id);
          assert.equal(receipt.next_revision, 2);
          return [call("stale-revision", "revise_candidate", revisionArgs)];
        }
        if (step === 6) {
          assert(resultFor("stale-revision").isError);
          assert.match(resultFor("stale-revision").content[0].text, /expected_revision=2/);
        }
        assert.equal(step, worker === "contract" ? 6 : 3);
        return [call("finish", "finish_review", { summary: "Checked scope and feedback", gaps: [] })];
      }];
      return scripted(answers, requests)(model, context, opts);
    };
    const config: RuntimeConfig = { stateDir: f.stateDir, apiKey: "offline", maxOutputTokens: 2048,
      thinkingLevel: "off", providerStream: provider };
    let host = await f.createHost();
    let result: any;
    try {
      result = await runReview(host, config);
      assert.equal(result.status, "completed", JSON.stringify(result.sessions));
      assert.equal(result.review_comments.length, 1);
      assert.equal(result.review_comments[0].body, corrected.message);
      assert.equal(result.findings.length, 1);
      assert.deepEqual(steps, { contract: 7, consumer: 4, verifier: 2 });
      assert.equal(trace[0], "verification");
      assert.equal(result.usage.requests, 13);
      assert.equal(result.usage.uncertain_requests, 0);
      assert.equal(result.investigation.mode, mode);
      for (const perspective of result.investigation.perspectives) {
        assert.equal(result.investigation.initial_checkpoints[perspective].summary, "First pass saved");
        const file = result.sessions.find((s: any) => s.id === perspective).file;
        const entries = (await readFile(file, "utf8")).trim().split("\n").map((row) => JSON.parse(row));
        assert.equal(entries.filter((entry) => entry.customType === "investigation_closure").length, 1);
      }
    } finally { await host.close(); }
    const files: string[] = [join(f.stateDir, "review.sqlite"), join(f.stateDir, "result.json"),
      ...result.sessions.map((s: any) => s.file)];
    const identify = async () => Promise.all(files.map(async (path) => ({ bytes: await readFile(path), mtime: (await stat(path)).mtimeMs })));
    const before = await identify();
    host = await f.createHost();
    try {
      assert.deepEqual(await runReview(host, { ...config, apiKey: "", providerStream: () => { throw new Error("terminal restart dispatched") } }), result);
    } finally { await host.close(); }
    assert.deepEqual(await identify(), before);
  });
}

test("a budget checkpoint survives a host restart at the closure boundary", async () => {
  const f = await fixture({ investigation_mode: "collaborative", max_requests: 12, max_tokens: 500000 });
  const initialRequests = new Map<string, number>();
  const closureRequests = new Set<string>();
  const provider: ProviderStream = (model, context, options) => {
    const parts = context.messages.flatMap((message) => message.role === "user"
      ? typeof message.content === "string" ? [message.content] : message.content.flatMap((part) => part.type === "text" ? [part.text] : [])
      : []);
    const first = JSON.parse(parts[0]);
    const perspective = first.perspective as string;
    assert(perspective);
    const closure = parts.some((text) => JSON.parse(text).phase === "closure");
    const step = initialRequests.get(perspective) ?? 0;
    if (closure) {
      assert.equal(step, 3);
      assert(!closureRequests.has(perspective));
      closureRequests.add(perspective);
      return scripted([() => [call("complete", "finish_review", { summary: "Saved closure", gaps: [] })]], [])(model, context, options);
    }
    initialRequests.set(perspective, step + 1);
    const actions = [
      () => [call("base", "read_source", { path: "app.py", side: "base" })],
      () => [call("head", "read_source", { path: "app.py", side: "head" })],
      () => [call("assess", "record_investigation", { work_id: first.investigations.items[0].work_id,
        outcome: "assessed", evidence_ids: Object.keys(records(context)),
        observation: "The return expression now subtracts", reason: "Both originals were read" })],
    ];
    assert(actions[step], "first-pass allowance should stop dispatch");
    return scripted([actions[step]], [])(model, context, options);
  };
  const config: RuntimeConfig = { stateDir: f.stateDir, apiKey: "offline", maxOutputTokens: 2048,
    thinkingLevel: "off", providerStream: provider };
  let host = await f.createHost();
  const originals = host.call.bind(host);
  host.call = async <T = any>(method: string, params = {}): Promise<T> => {
    const result = await originals<T>(method, params);
    if (method === "begin_closure") throw new Error("simulated host restart after closure checkpoint");
    return result;
  };
  let checkpointFiles: string[];
  try {
    await assert.rejects(runReview(host, config), /simulated host restart/);
    const saved = await host.call("result");
    assert.equal(saved.investigation.closure_started, true);
    assert.equal(saved.usage.requests, 6);
    checkpointFiles = saved.sessions.map((entry: { file: string }) => entry.file);
    assert.equal(closureRequests.size, 0);
    for (const checkpoint of Object.values(saved.investigation.initial_checkpoints) as Array<{ gaps: string[] }>) {
      assert.match(checkpoint.gaps[0], /allowance cannot admit/);
    }
  } finally { await host.close(); }
  host = await f.createHost();
  try {
    const result = await runReview(host, config);
    assert.equal(result.status, "completed", JSON.stringify(result.sessions));
    assert.equal(result.usage.requests, 8);
    assert.equal(closureRequests.size, 2);
    assert.deepEqual(result.sessions.map((entry: { file: string }) => entry.file), checkpointFiles);
  } finally { await host.close(); }
});

test("two in-flight discovery requests drain before the interrupted run is finalized", async () => {
  const f = await fixture({ investigation_mode: "collaborative", max_tokens: 500000 });
  const controller = new AbortController();
  const host = await f.createHost();
  let dispatched = 0;
  let drained = 0;
  const provider: ProviderStream = (model, _context, options) => {
    const stream = createAssistantMessageEventStream();
    const signal = options?.signal;
    assert(signal && !signal.aborted);
    signal.addEventListener("abort", () => {
      drained++;
      const message: AssistantMessage = {
        role: "assistant", api: model.api, provider: model.provider, model: model.id, content: [],
        stopReason: "aborted", timestamp: Date.now(), errorMessage: "interrupted",
        usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0,
          cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
      };
      stream.push({ type: "error", reason: "aborted", error: message });
      stream.end();
    }, { once: true });
    if (++dispatched === 2) queueMicrotask(() => controller.abort());
    return stream;
  };
  try {
    const result = await runReview(host, { stateDir: f.stateDir, apiKey: "offline", maxOutputTokens: 2048,
      thinkingLevel: "off", providerStream: provider, signal: controller.signal });
    assert.equal(dispatched, 2);
    assert.equal(drained, 2);
    assert.equal(result.usage.requests, 2);
    assert.equal(result.usage.unknown_usage, 2);
    assert.equal(result.usage.uncertain_requests, 0);
    assert.equal(result.investigation.closure_started, false);
    assert.equal(result.status, "partial");
  } finally { controller.abort(); await host.close(); }
});
