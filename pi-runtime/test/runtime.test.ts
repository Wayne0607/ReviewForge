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

async function fixture() {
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
    await host.call("initialize", { repo: directory, base, head, repo_name: "fixture/repo", state_dir: stateDir, policy });
    return host;
  };
  return { directory, stateDir, createHost, base, head };
}

const call = (id: string, name: string, args: Record<string, any>) => ({ type: "toolCall" as const, id, name, arguments: args });
function scripted(answers: Array<(context: any) => any[]>, requests: any[]): ProviderStream {
  return ((model, context, options) => {
    requests.push(structuredClone(context));
    const next = answers.shift();
    assert(next, "unexpected extra provider request");
    const content = next(context);
    const message: AssistantMessage = {
      role: "assistant", api: model.api, provider: model.provider, model: model.id,
      content, stopReason: content.some((c) => c.type === "toolCall") ? "toolUse" : "stop", timestamp: Date.now(),
      usage: { input: 900, output: 100, cacheRead: 0, cacheWrite: 0, totalTokens: 1000,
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
      () => [call("finish", "finish_review", { summary: "已比较变更与调用契约。", gaps: [] })],
      (context) => {
        assert(!JSON.stringify(context).includes("已比较变更与调用契约"), "verifier inherited discovery reasoning");
        assert(!context.messages.flatMap((m: any) => m.role === "system" ? m.toolsAdded ?? [] : []).some((t: any) => t.name === "submit_candidate"));
        const originals = records(context);
        return [call("verdict", "record_verdict", {
          outcome: "confirmed", reason: "双侧原文证实原加法被改成减法，导致调用结果错误。",
          citations: Object.keys(originals).map((source_id) => ({ source_id, start_line: 2, end_line: 2 })), missing_evidence: [],
        })];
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
    assert.equal(result.sessions.length, 1);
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
