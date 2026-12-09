"""DeepSeek Harness headless adapter for the profiled ASES gateway."""

import json
import shutil
from pathlib import Path
from tempfile import mkdtemp
from threading import Event

from ases import platform
from ases.agents.isolation import HOME, Isolation, Mount
from ases.agents.local import AgentResult, executable_in_sandbox, json_events, node_package_command, run_local
from ases.agents.pi import PiConfig, _profile_config
from ases.gateway.chat import strip_thinking
from ases.gateway.client import gateway_base_url
from ases.models import ModelProfile
from ases.privacy import SecretRedactor

DSH_PACKAGE = "@deepseek-ai/dsh"


def _profile_patch(cfg: PiConfig, url: str, profile: ModelProfile) -> list[dict]:
    provider = {"api": "openai-completions", "baseURL": url, "apiKeyEnv": "ASES_DSH_GATEWAY_KEY",
                "models": [{"id": profile.model, "contextWindow": cfg.window, "maxTokens": cfg.max_output,
                            "input": list(profile.modalities) or ["text"]}],
                "retryPolicy": {"mode": "normal", "maxRetries": 0}}
    patches = [{"id": "agent-default-model", "config": {"provider": "ases", "model": profile.model}},
               {"id": "llm-pi-ai", "config": {"providers": {"ases": provider}}}]
    disabled = ["session-title-llm", "tool-web", "tool-subagent", "tool-subagent-fork",
                "tool-agent-team", "tool-plugin-manager", "tool-jobs"]
    if cfg.tools is not None:
        disabled.extend(("tool-bash", "tool-pwsh"))
        patches.append({"id": "tool-fs", "config": {"write": False, "edit": False, "applyPatch": False}})
    return patches + [{"id": name, "disabled": True} for name in disabled]


def _final_text(log: Path) -> str:
    return next((strip_thinking(event["text"]) for event in json_events(log)
                 if event.get("type") == "final" and isinstance(event.get("text"), str)), "")


class LocalDshRunner:
    def __init__(self, executable: Path, node: Path, *, runs_dir: Path, port: int, profile: ModelProfile,
                 redact: SecretRedactor, cancelled: Event | None, isolation: Isolation) -> None:
        self.executable, self.node = executable, node
        self.runs_dir, self.port, self.profile = runs_dir, port, profile
        self.redact, self.cancelled, self.isolation = redact, cancelled, isolation

    def run(self, workdir: Path, prompt: str, cfg: PiConfig, *, run_id: str) -> AgentResult:
        cfg = _profile_config(cfg, self.profile, run_id)
        if shutil.which(str(self.executable)) is None or shutil.which(str(self.node)) is None:
            raise FileNotFoundError("DeepSeek Harness or Node.js executable was not found")
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        home = Path(mkdtemp(prefix="dsh-", dir=self.runs_dir.resolve())) / "home"
        home.mkdir(mode=0o700)
        if self.isolation.bwrap:
            executable, mount = executable_in_sandbox(self.executable)
            visible = HOME
            bin_dir = Path("/opt/ases-node/bin")
            mounts = (mount, Mount(self.node.resolve(), bin_dir / "node"))
            command = [str(executable)]
        else:
            visible = home
            if platform.WINDOWS:
                bin_dir = self.node.parent
            else:
                bin_dir = home / "bin"
                bin_dir.mkdir()
                (bin_dir / "node").symlink_to(self.node)
            mounts = ()
            command = node_package_command(self.executable, self.node, DSH_PACKAGE)
        address = gateway_base_url(run_id, cfg.window, self.port)
        (home / "profile.json").write_text(json.dumps(_profile_patch(cfg, address, self.profile)), encoding="utf-8")
        mode = "read-only" if cfg.tools is not None else "workspace-write"
        env = {**self.isolation.environment(home, bin_dirs=(bin_dir,)), "DSH_HOME": str(visible / "dsh"),
               "DSH_PERMISSION_MODE": mode, "ASES_DSH_GATEWAY_KEY": "dummy", "DO_NOT_TRACK": "1"}
        command += ["--profile", "headless", "--patch", str(visible / "profile.json"), "--json",
                    "--permission-mode", mode, "--approval-policy", "never", "-"]
        if cfg.system_append:
            prompt = f"{cfg.system_append}\n\n{prompt}"
        result = run_local(command, workdir, home, env, prompt=prompt.encode(), timeout_s=cfg.timeout_s,
                           cancelled=self.cancelled, redact=self.redact, isolation=self.isolation,
                           mounts=mounts, private=(self.runs_dir.parent,), final_text=_final_text)
        if result.exit_code == 0 and not result.final_text.strip():
            result.exit_code = 1
        return result
