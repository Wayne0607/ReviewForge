import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { readFile, readdir } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { HostClient } from "./rpc.js";
import { ENDPOINT, MODEL, runReview, SDK_VERSION } from "./runtime.js";

const { values } = parseArgs({ options: {
  repo: { type: "string" }, base: { type: "string" }, head: { type: "string" },
  "repo-name": { type: "string" }, "state-dir": { type: "string" },
  "change-manifest": { type: "string" },
  "probe-images": { type: "string" },
  "investigation-mode": { type: "string", default: "single" },
  "context-target-tokens": { type: "string", default: "96000" },
  python: { type: "string", default: process.env.REVIEWFORGE_PYTHON ?? "python" },
  "max-tokens": { type: "string", default: "15000000" },
  "max-requests": { type: "string", default: "200" },
  "max-output-tokens": { type: "string", default: "32768" },
  "request-timeout-seconds": { type: "string", default: "900" },
  preflight: { type: "boolean", default: false }, help: { type: "boolean", default: false },
} });

if (values.help) {
  console.log("npm run review -- --repo PATH --base FULL_SHA --head FULL_SHA --state-dir PATH [--change-manifest PATH] [--investigation-mode single|independent|collaborative] [--python PATH] [--preflight]");
} else {
  const root = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
  for (const field of ["repo", "base", "head", "state-dir"] as const) {
    if (!values[field]) throw new Error(`Missing --${field}; use --help`);
  }
  const investigationMode = values["investigation-mode"];
  if (investigationMode !== "single" && investigationMode !== "independent" && investigationMode !== "collaborative") {
    throw new Error("--investigation-mode must be single, independent, or collaborative");
  }
  const stateDir = resolve(values["state-dir"]!);
  const kernel = createHash("sha256");
  async function hashSources(relative: string): Promise<void> {
    const entries = await readdir(join(root, relative), { withFileTypes: true });
    for (const entry of entries.sort((a, b) => a.name.localeCompare(b.name))) {
      const path = join(relative, entry.name);
      if (entry.isDirectory() && entry.name !== "__pycache__") await hashSources(path);
      else if (entry.isFile() && /\.(ts|py|json)$/.test(entry.name)) {
        kernel.update(path.replaceAll("\\", "/")).update("\0").update(await readFile(join(root, path))).update("\0");
      }
    }
  }
  await hashSources("pi-runtime/src");
  await hashSources("backend/src/reviewforge");
  for (const relative of ["pi-runtime/package-lock.json", "backend/uv.lock", "backend/pyproject.toml"]) {
    kernel.update(relative).update("\0").update(await readFile(join(root, relative))).update("\0");
  }
  const config = {
    stateDir, apiKey: process.env.REVIEWFORGE_PI_API_KEY ?? "",
    maxOutputTokens: Number(values["max-output-tokens"]),
    requestTimeoutMs: Number(values["request-timeout-seconds"]) * 1000,
    contextTargetTokens: Number(values["context-target-tokens"]),
  };
  if (!Number.isInteger(config.requestTimeoutMs) || config.requestTimeoutMs < 1000) {
    throw new Error("--request-timeout-seconds must be a positive duration of at least one second");
  }
  if (!Number.isInteger(config.contextTargetTokens) || config.contextTargetTokens < 24000 || config.contextTargetTokens > 900000) {
    throw new Error("--context-target-tokens must be between 24000 and 900000");
  }
  const probeImages: Record<string, string> = values["probe-images"]
    ? JSON.parse(await readFile(resolve(values["probe-images"]), "utf8")) : {};
  if (!values["probe-images"]) {
    const candidates = { python: ["python:3.12-slim"], javascript: ["node:24-bookworm-slim", "public.ecr.aws/docker/library/node:24.14.0-bookworm-slim"], ruby: ["ruby:3.3-slim"], go: ["golang:1.27.3-bookworm"] };
    for (const [language, images] of Object.entries(candidates)) for (const name of images) {
      try {
        const identity = execFileSync("docker", ["image", "inspect", "--format={{.Id}}", name], { encoding: "utf8", timeout: 5000, stdio: ["ignore", "pipe", "ignore"], windowsHide: true }).trim();
        if (/^sha256:[a-f0-9]{64}$/.test(identity)) { probeImages[language] = identity; break; }
      } catch { /* An absent runtime is an explicit capability gap, never a host-shell fallback. */ }
    }
  }
  const host = new HostClient(values.python!, join(root, "backend/src"));
  try {
    const initial = await host.call("initialize", {
      repo: resolve(values.repo!), base: values.base, head: values.head, state_dir: stateDir,
      repo_name: values["repo-name"] ?? "",
      change_manifest: values["change-manifest"]
        ? JSON.parse(await readFile(resolve(values["change-manifest"]), "utf8")) : undefined,
      policy: { model: MODEL, endpoint: ENDPOINT, sdk: SDK_VERSION, kernel: kernel.digest("hex"),
        max_tokens: Number(values["max-tokens"]), max_requests: Number(values["max-requests"]),
        max_output_tokens: config.maxOutputTokens, request_timeout_ms: config.requestTimeoutMs,
        context_target_tokens: config.contextTargetTokens, probe_images: probeImages,
        thinking_level: "high", temperature: "provider-default",
        ...(investigationMode === "single" ? {} : { investigation_mode: investigationMode }) },
    });
    if (values.preflight) {
      console.log(JSON.stringify({ snapshot: initial.snapshot, status: "preflight_passed", model_requests: 0 }));
    } else {
      if (!initial.terminal && !config.apiKey) throw new Error("Set REVIEWFORGE_PI_API_KEY for the fixed Go endpoint");
      const result = await runReview(host, config);
      console.log(JSON.stringify(result, null, 2));
      process.exitCode = result.status === "completed" ? 0 : 2;
    }
  } finally { await host.close(); }
}
