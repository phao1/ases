"""Headless OpenCode with a single provider routed through the ASES gateway."""

import json
import shutil
from pathlib import Path
from tempfile import mkdtemp
from threading import Event

from ases import config, platform
from ases.agents import windows
from ases.agents.isolation import Isolation
from ases.agents.local import AgentResult, executable_in_sandbox, json_events, node_package_command, run_local
from ases.agents.pi import PiConfig, _profile_config, agent_redactor
from ases.gateway.chat import strip_thinking
from ases.gateway.client import ReplyTruncated, gateway_base_url
from ases.models import ModelProfile
from ases.privacy import SecretRedactor

OPENCODE_PACKAGE = "opencode-ai"
OFFLINE_ENV = {
    "OPENCODE_DISABLE_AUTOUPDATE": "1",
    "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
    "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
    "OPENCODE_DISABLE_CLAUDE_CODE": "1",
    "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
    "OPENCODE_DISABLE_MODELS_FETCH": "1",
    "OPENCODE_DISABLE_LSP_DOWNLOAD": "1",
    "OPENCODE_DISABLE_TELEMETRY": "1",
    "DO_NOT_TRACK": "1",
}


def config_json(cfg: PiConfig, base_url: str, model: str) -> str:
    permissions = {"*": "allow", "external_directory": "deny", "webfetch": "deny", "websearch": "deny",
                   "codesearch": "deny"}
    if cfg.tools is not None:
        names = {"read": "read", "grep": "grep", "find": "glob", "ls": "list"}
        permissions = {"*": "deny", **{names[tool]: "allow" for tool in cfg.tools.split(",") if tool in names},
                       "external_directory": "deny", "webfetch": "deny", "websearch": "deny", "edit": "deny",
                       "write": "deny", "bash": "deny", "task": "deny"}
    return json.dumps({
        "enabled_providers": ["ases"],
        "provider": {"ases": {"npm": "@ai-sdk/openai-compatible", "name": "ASES gateway",
                              "options": {"baseURL": base_url, "apiKey": "dummy"},
                              "models": {model: {"name": model, "limit": {"context": cfg.window,
                                                                         "output": cfg.max_output}}}}},
        "permission": permissions, "autoupdate": False, "share": "disabled", "mcp": {},
        "instructions": [], "lsp": False, "formatter": False,
    })


def _final_text(log: Path) -> str:
    message_id = None
    segments: list[str] = []
    reason = None
    for event in json_events(log):
        part = event.get("part")
        if not isinstance(part, dict):
            continue
        if event.get("type") == "text" and isinstance(part.get("text"), str):
            current = part.get("messageID")
            if current is None or current != message_id:
                segments.clear()
            message_id = current
            segments.append(part["text"])
        elif event.get("type") == "step_finish":
            reason = part.get("reason")
    answer = strip_thinking("".join(segments))
    if not answer.strip() and reason == "length":
        raise ReplyTruncated()
    return answer


class LocalOpenCodeRunner:
    def __init__(self, opencode_bin: str, *, runs_dir: Path, port: int,
                 model: str | None = None, api_key: str | None = None, cancelled: Event | None = None,
                 profile: ModelProfile | None = None, redact: SecretRedactor | None = None,
                 isolation: Isolation = Isolation(), node_bin: Path | None = None) -> None:
        self.opencode_bin = opencode_bin
        self.node_bin = node_bin
        self.runs_dir = runs_dir
        self.port = port
        self.model = profile.model if profile is not None else (config.MODEL if model is None else model)
        self.cancelled = cancelled
        self.profile = profile
        self.redact = redact or agent_redactor(profile, api_key)
        self.isolation = isolation

    def run(self, workdir: Path, prompt: str, cfg: PiConfig, *, run_id: str) -> AgentResult:
        cfg = _profile_config(cfg, self.profile, run_id)
        found = (windows.native_executable(self.opencode_bin) if platform.WINDOWS and self.node_bin is None
                 else shutil.which(self.opencode_bin))
        if found is None:
            raise FileNotFoundError("OpenCode executable was not found")
        executable = Path(found).absolute()
        mounts = ()
        if self.isolation.bwrap:
            executable, mount = executable_in_sandbox(executable)
            mounts = (mount,)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        home = Path(mkdtemp(prefix="opencode-", dir=self.runs_dir.resolve())) / "home"
        home.mkdir(mode=0o700)
        url = gateway_base_url(run_id, cfg.window, self.port)
        bin_dirs = (self.node_bin.parent,) if self.node_bin is not None else ()
        env = {**self.isolation.environment(home, bin_dirs=bin_dirs), **OFFLINE_ENV,
               "OPENCODE_CONFIG_CONTENT": config_json(cfg, url, self.model)}
        command = node_package_command(executable, self.node_bin, OPENCODE_PACKAGE) if self.node_bin else [str(executable)]
        command += ["run", "--pure", "--format", "json", "--model", f"ases/{self.model}"]
        if cfg.system_append:
            prompt = f"{cfg.system_append}\n\n{prompt}"
        result = run_local(command, workdir, home, env, prompt=prompt.encode(), timeout_s=cfg.timeout_s,
                           cancelled=self.cancelled, redact=self.redact, isolation=self.isolation,
                           mounts=mounts, private=(self.runs_dir.parent,), final_text=_final_text)
        if result.exit_code == 0 and not result.final_text.strip():
            result.exit_code = 1
        return result
