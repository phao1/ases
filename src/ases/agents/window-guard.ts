// Window guard for small context windows: at most N tool calls per turn, and each
// tool result is truncated to a character budget with a hint to page via offset/limit.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const MAX_CALLS = Number(process.env.PI_GUARD_MAX_CALLS ?? "1");
const MAX_CHARS = Number(process.env.PI_GUARD_RESULT_CHARS ?? "9000");

export default function (pi: ExtensionAPI) {
  let callsThisTurn = 0;
  pi.on("turn_start", async () => { callsThisTurn = 0; });

  pi.on("tool_call", async (event) => {
    callsThisTurn += 1;
    if (callsThisTurn > MAX_CALLS) {
      return { block: true, reason:
        `window-guard: context window is small, so only ${MAX_CALLS} tool call(s) run per turn. ` +
        `This call (${event.toolName}) was skipped; issue it again in a later turn.` };
    }
  });

  pi.on("tool_result", async (event) => {
    const parts = (event.content ?? []) as Array<{ type: string; text?: string }>;
    const total = parts.reduce((n, p) => n + (p.type === "text" ? (p.text ?? "").length : 0), 0);
    if (total <= MAX_CHARS) return;
    let left = MAX_CHARS;
    const content = parts.map((p) => {
      if (p.type !== "text") return p;
      const t = (p.text ?? "").slice(0, Math.max(0, left)); left -= t.length; return { ...p, text: t };
    });
    const hint = event.toolName === "read"
      ? "Use read with offset/limit (line numbers) to page through the rest."
      : "Narrow the command or page its output.";
    content.push({ type: "text", text:
      `\n[window-guard: output truncated to ${MAX_CHARS} of ${total} chars. ${hint}]` });
    return { content };
  });
}
