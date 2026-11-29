// Agenda, OpenCode (v2) adapter. Install: `opencode plugin add github:zzzubair/hermes-agenda`.
// Registers the `agenda` MCP server (bin/agenda mcp) and adds the due list to the system prompt.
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
    await ctx.mcp.transform((editor: any) => {
      editor.set("agenda", { type: "local", command: [BIN, "mcp"] });
    });
    // The system prompt is rebuilt for every model request, so the full list goes each time;
    // it only changes when the list does, so the prompt cache holds.
    await ctx.session.hook("context", async (input: any) => {
      const text = await due();
      if (text) input.system.push({ type: "text", text });
    });
  },
};
