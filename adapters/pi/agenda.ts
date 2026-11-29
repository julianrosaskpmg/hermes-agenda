// Agenda, Pi adapter: the `agenda` tool and the per-turn due list, both from the shared core via bin/agenda.
// Load it with `pi install git:github.com/zzzubair/hermes-agenda` or `pi -e adapters/pi/agenda.ts`.
import { execFile, execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const BIN = process.env.AGENDA_BIN || fileURLToPath(new URL("../../bin/agenda", import.meta.url));

function run(args: string[]): Promise<string> {
  return new Promise((resolve, reject) =>
    execFile(BIN, args, { encoding: "utf8", timeout: 15000 }, (err, out) => (err ? reject(err) : resolve(out.trim()))),
  );
}

export default function (pi: any) {
  const schema = JSON.parse(execFileSync(BIN, ["schema"], { encoding: "utf8" }));

  pi.registerTool({
    name: "agenda",
    label: "Agenda",
    description: schema.description,
    parameters: schema.parameters,
    async execute(_id: string, params: Record<string, unknown>) {
      const text = await run(["call", JSON.stringify(params)]);
      return { content: [{ type: "text", text }], details: {} };
    },
  });

  // The injected message is kept in the session, so the core only returns a new or changed list.
  pi.on("before_agent_start", async (event: any, ctx: any) => {
    if (event.messageType !== "user") return;
    const sid = ctx.sessionManager?.getSessionId?.() ?? "default";
    const text = await run(["hook", "text", `pi:${sid}`]).catch(() => "");
    if (text) return { message: { customType: "agenda", content: text, display: false } };
  });
}
