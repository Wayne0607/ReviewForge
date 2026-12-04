import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { createInterface } from "node:readline";
import { resolve } from "node:path";

/** Only framed product operations cross this boundary; Pi owns the agent loop. */
export class HostClient {
  private readonly child: ChildProcessWithoutNullStreams;
  private sequence = 0;
  private readonly pending = new Map<number, { resolve: (value: any) => void; reject: (error: Error) => void }>();
  private closed = false;

  constructor(python: string, backendSource: string) {
    this.child = spawn(python, ["-m", "reviewforge.pi_host"], {
      env: { ...process.env, PYTHONUTF8: "1", PYTHONUNBUFFERED: "1", PYTHONPATH: resolve(backendSource) },
      stdio: ["pipe", "pipe", "pipe"],
      windowsHide: true,
    });
    // Diagnostics are sanitized by the Python host; stdout is protocol-only.
    this.child.stderr.on("data", (chunk) => process.stderr.write(chunk));
    const fail = (error: Error) => {
      this.closed = true;
      for (const waiter of this.pending.values()) waiter.reject(error);
      this.pending.clear();
    };
    this.child.on("error", fail);
    this.child.on("exit", (code) => fail(new Error(`Python host exited (${code})`)));
    createInterface({ input: this.child.stdout }).on("line", (line) => {
      try {
        const reply = JSON.parse(line);
        const waiter = this.pending.get(reply.id);
        if (!waiter) return;
        this.pending.delete(reply.id);
        if (reply.error) waiter.reject(new Error(`${reply.error.type}: ${reply.error.message}`));
        else waiter.resolve(reply.result);
      } catch {
        fail(new Error("Python host returned an invalid protocol frame"));
        this.child.kill();
      }
    });
  }

  call<T = any>(method: string, params: object = {}): Promise<T> {
    if (this.closed) return Promise.reject(new Error("Python host is closed"));
    const id = ++this.sequence;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.child.stdin.write(JSON.stringify({ id, method, params }) + "\n", (error) => {
        if (error) { this.pending.delete(id); reject(error); }
      });
    });
  }

  async close(): Promise<void> {
    if (this.closed) return;
    await new Promise<void>((done) => {
      const timer = setTimeout(() => this.child.kill(), 5000);
      this.child.once("exit", () => { clearTimeout(timer); done(); });
      this.child.stdin.end();
    });
  }
}
