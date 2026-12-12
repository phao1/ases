"""Run the bundled OpenCode through the same metered model route as ASES."""

from dataclasses import dataclass, field
from pathlib import Path

from ases import tokens
from ases.agents.local import json_events
from ases.agents.opencode import LocalOpenCodeRunner
from ases.agents.pi import PiConfig
from ases.eval_stream import EvalStream
from ases.eval_tools import MAX_OUTPUT
from ases.gateway.chat import encode_request, json_object
from ases.gateway.proxy import Upstream
from ases.models import ModelProfile
from ases.privacy import SecretRedactor

_SCOUT_PROMPT = (
    "You are the read-only repository scout for a coding agent. Use read, glob and grep to locate the "
    "implementation and its tests. Return a short evidence-based plan with paths and line numbers, "
    "uncertainties and a targeted test command. Do not edit anything. The original task follows."
)


def streaming_adapter(upstream: Upstream) -> Upstream:
    """OpenCode requests SSE. The Messages bridge can return a single JSON completion instead."""
    def forward(method: str, path: str, body: bytes | None, headers: dict) -> tuple[int, list, bytes]:
        response = upstream(method, path, body, headers)
        status, fields, payload = response
        if not 200 <= status < 300 or not payload.lstrip().startswith(b"{") or not json_object(body or b"").get("stream"):
            return response
        chunk = json_object(payload)
        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices:
            return response
        for index, choice in enumerate(choices):
            if not isinstance(choice, dict) or not isinstance(message := choice.pop("message", None), dict):
                return response
            for position, call in enumerate(message.get("tool_calls") or []):
                if isinstance(call, dict):
                    call.setdefault("index", position)
            choice.setdefault("index", index)
            choice["delta"] = message
        chunk["object"] = "chat.completion.chunk"
        fields = [(key, value) for key, value in fields if key.lower() not in {"content-type", "content-length"}]
        return status, [*fields, ("Content-Type", "text/event-stream")], b"data: " + encode_request(chunk) + b"\n\ndata: [DONE]\n\n"

    return forward


@dataclass
class OpenCodeRun:
    path: Path
    mode: str
    stream: EvalStream | None
    status: str = field(default="pending", init=False)
    steps: int = field(default=0, init=False)

    def _replay(self, log: Path) -> None:
        for event in json_events(log):
            kind, part = event.get("type"), event.get("part")
            if kind == "error":
                raise RuntimeError("OpenCode reported an execution error")
            if not isinstance(part, dict):
                continue
            if kind == "step_finish":
                self.steps += 1
                if self.stream and self.mode == "native":
                    self.stream.turns += 1
            elif kind == "tool_use" and self.stream:
                state = part.get("state")
                if not isinstance(state, dict) or state.get("status") not in ("completed", "error", "failed"):
                    continue
                error = state["status"] != "completed"
                output = state.get("error" if error else "output", "")
                args = state.get("input")
                # Keep OpenCode's read tool distinct from ASES's virtual-address read in ability counts.
                self.stream.opencode_tool(f"opencode_{part['tool']}", part["callID"],
                                          args if isinstance(args, dict) else {}, str(output), error)

    def run(self, prompt: str, workdir: Path, state_dir: Path, *, port: int, profile: ModelProfile,
            run_id: str, redact: SecretRedactor) -> str:
        if self.mode not in ("native", "scout"):
            raise ValueError("Unknown OpenCode role")
        scout = self.mode == "scout"
        cfg = PiConfig(window=profile.context_window, max_output=min(profile.max_output or MAX_OUTPUT, MAX_OUTPUT),
                       reserve_tokens=MAX_OUTPUT,
                       keep_recent_tokens=MAX_OUTPUT, timeout_s=300 if scout else 2900,
                       tools="read,grep,find" if scout else None, system_append=_SCOUT_PROMPT if scout else None)
        runner = LocalOpenCodeRunner(str(self.path), runs_dir=state_dir / "opencode-runs", port=port,
                                     profile=profile, redact=redact)
        self.status = "running"
        try:
            result = runner.run(workdir, prompt, cfg, run_id=f"{run_id}.opencode")
            self._replay(result.log_path)
            if result.timed_out:
                raise RuntimeError(f"OpenCode {self.mode} timed out after {cfg.timeout_s}s")
            if result.exit_code or not self.steps or not result.final_text.strip():
                raise RuntimeError(f"OpenCode {self.mode} did not complete (exit {result.exit_code})")
            text = result.final_text
            if scout:
                text = tokens.truncate_to(text, 2_000)
                if self.stream:
                    self.stream.opencode_plan(text)
            self.status = "succeeded"
            return text
        finally:
            if self.status == "running":
                self.status = "failed"
