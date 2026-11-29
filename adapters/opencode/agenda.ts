// Agenda, OpenCode (v2) adapter: adds the per-turn due list to the system prompt.
// The `agenda` tool comes from the MCP server (bin/agenda mcp); see the README for the opencode.json entry.
import { execFile } from "node:child_process";
import { fileURLToPath } from "node:url";

const BIN = process.env.AGENDA_BIN || fileURLToPath(new URL("../../bin/agenda", import.meta.url));

function due(): Promise<string> {
  return new Promise((resolve) =>
    execFile(BIN, ["hook", "text"], { encoding: "utf8", timeout: 10000 }, (err, out) => resolve(err ? "" : out.trim())),
  );
}

export default {
  id: "agenda",
  async setup(ctx: any) {
    // The system prompt is rebuilt for every model request, so this sends the full list each time.
    // It only changes when the list does, so the prompt cache holds.
    await ctx.session.hook("context", async (input: any) => {
      const text = await due();
      if (text) input.system.push({ type: "text", text });
    });
  },
};
