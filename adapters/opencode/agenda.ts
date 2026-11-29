// Agenda, OpenCode (v2) adapter. Install: `opencode plugin add github:zzzubair/hermes-agenda`.
// Registers the `agenda` MCP server (bin/agenda mcp) and adds the due list to the system prompt.
import { execFile } from "node:child_process";
import { fileURLToPath } from "node:url";

const BIN = process.env.AGENDA_BIN || fileURLToPath(new URL("../../bin/agenda", import.meta.url));

// The due list of the project this OpenCode instance works in.
function due(dir?: string): Promise<string> {
  const args = dir ? ["hook", "text", "--cwd", dir] : ["hook", "text"];
  return new Promise((resolve) =>
    execFile(BIN, args, { encoding: "utf8", timeout: 10000 }, (err, out) => resolve(err ? "" : out.trim())),
  );
}

export default {
  id: "agenda",
  async setup(ctx: any) {
    // The MCP server starts outside the project, so tell it which project this is.
    const dir: string | undefined = ctx.location?.directory;
    await ctx.mcp.transform((editor: any) => {
      editor.set("agenda", { type: "local", command: [BIN, "mcp"], ...(dir ? { environment: { AGENDA_PROJECT: dir } } : {}) });
    });
    // The system prompt is rebuilt for every model request, so the full list goes each time;
    // it only changes when the list does, so the prompt cache holds.
    await ctx.session.hook("context", async (input: any) => {
      const text = await due(ctx.location?.directory);
      if (text) input.system.push({ type: "text", text });
    });
  },
};
