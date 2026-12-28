// Passive OMP extension. Never forward content, tool arguments or error messages.
import { spawn } from "node:child_process";
import { homedir } from "node:os";
import { join } from "node:path";

export default function register(api) {
  api.on("message_end", (event, ctx) => {
    try {
      const m = event.message;
      if (m?.role !== "assistant" || !ctx?.cwd) return;
      const record = {
        event: "message_end", cwd: ctx.cwd,
        session: ctx.sessionManager?.getSessionId?.(),
        messageId: m.id, model: m.model,
        effort: api.getThinkingLevel?.(),
        status: ["error","aborted"].includes(m.stopReason) ? "failed" : "completed",
        usage: { totalTokens: m.usage?.totalTokens },
      };
      const path = join(homedir(), "Library", "Application Support", "AgentOS", "quota-advisor", "receipts.py");
      const child = spawn("/opt/homebrew/bin/python3", ["-I", "-B", path, "omp"],
        { stdio: ["pipe","ignore","ignore"], timeout: 2500, env: { HOME: homedir() } });
      child.on("error", () => {});
      child.stdin.on("error", () => {});
      child.stdin.end(JSON.stringify(record));
      child.unref();
    } catch { /* Telemetry must not change the caller's result. */ }
  });
}
