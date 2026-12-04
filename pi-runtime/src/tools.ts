import type { ToolDefinition } from "@earendil-works/pi-coding-agent";
import type { HostClient } from "./rpc.js";

interface ToolContract {
  name: string;
  description: string;
  parameters: ToolDefinition["parameters"];
}

/** Python advertises and enforces the same catalog; TypeScript only transports it. */
export function reviewTools(host: HostClient, session: string, catalog: ToolContract[]): ToolDefinition[] {
  return catalog.map(({ name, description, parameters }) => ({
    name, label: name, description, parameters,
    execute: async (call_id: string, args: unknown) => {
      const result = await host.call("tool", { session, call_id, name, args });
      return { content: [{ type: "text" as const, text: JSON.stringify(result) }], details: { saved: true }, terminate: result.finished === true };
    },
  }));
}
