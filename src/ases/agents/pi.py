"""Run Pi with a capped gateway and window guard."""

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from typing import Any

from ases import config, platform
from ases.agents import windows
from ases.agents.isolation import HOME, Isolation, Mount
from ases.agents.local import AgentResult, executable_in_sandbox, json_events, run_local
from ases.gateway.chat import strip_thinking
from ases.gateway.client import ReplyTruncated, gateway_base_url
from ases.models import ModelProfile
from ases.privacy import SecretRedactor

_PROMPT_ENV = "ASES_PI_PROMPT"


@dataclass
class PiConfig:
    window: int
    max_output: int
    reserve_tokens: int
    keep_recent_tokens: int
    guard_max_calls: int = 1
    guard_result_chars: int = 6000
    tools: str | None = None
    system_append: str | None = None
    timeout_s: int = 600


def scaled(window: int, **overrides: Any) -> PiConfig:
    values = {
        # Small windows: one tool call per turn (parallel reads overflow, see experiments/00);
        # large windows can afford a few parallel calls.
        "guard_max_calls": 1 if window <= 16000 else 4,
        "max_output": window // 5,
        "reserve_tokens": window * 2500 // 10000,
        "keep_recent_tokens": window * 2000 // 10000,
        "guard_result_chars": window * 6000 // 10000,
        **overrides,
    }
    values["max_output"] = min(values["max_output"], 4096)
    return PiConfig(window=window, **values)


def models_json(cfg: PiConfig, base_url: str, model: str, profile: ModelProfile | None = None) -> str:
    definition = {"id": model, "contextWindow": cfg.window, "maxTokens": cfg.max_output}
    deepseek = model.lower().rsplit("/", 1)[-1].startswith("deepseek")
    if not deepseek:
        definition["reasoning"] = False
    if profile is not None and (not profile.builtin or not deepseek):
        definition["compat"] = {"maxTokensField": profile.token_param}
    return json.dumps({
        "providers": {
            "sca": {
                "baseUrl": base_url,
                "api": "openai-completions",
                "apiKey": "$SCA_MODEL_KEY",
                "models": [definition],
            },
        },
    }, indent=2)


def settings_json(cfg: PiConfig, *, shell: Path | None = None) -> str:
    settings = {
        "compaction": {
            "enabled": True,
            "reserveTokens": cfg.reserve_tokens,
            "keepRecentTokens": cfg.keep_recent_tokens,
        },
    }
    if shell is not None:
        settings["shellPath"] = str(shell)
    return json.dumps(settings, indent=2)


def _pi_args(cfg: PiConfig, home: Path, model: str) -> list[str]:
    args = [
        "--print", "--mode", "json", "--offline", "--no-approve", "--no-skills",
        "--no-prompt-templates", "--no-themes", "--no-mcp", "--no-context-files",
        "--no-extensions", "-e", str(home / "window-guard.ts"), "--provider", "sca",
        "--model", model,
    ]
    if cfg.tools is not None:
        args.extend(["--tools", cfg.tools])
    if cfg.system_append is not None:
        args.extend(["--append-system-prompt", cfg.system_append])
    return args


def _pi_env(cfg: PiConfig, home: Path) -> dict[str, str]:
    return {
        "HOME": str(home), "PI_CODING_AGENT_DIR": str(home / "pi"),
        "PI_OFFLINE": "1", "PI_TELEMETRY": "0", "SCA_MODEL_KEY": "dummy",
        "PI_GUARD_MAX_CALLS": str(cfg.guard_max_calls),
        "PI_GUARD_RESULT_CHARS": str(cfg.guard_result_chars),
    }


def _prepare_home(runs_dir: Path, cfg: PiConfig, base_url: str, model: str, profile: ModelProfile | None,
                  *, shell: Path | None = None) -> Path:
    runs_dir.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="pi-", dir=runs_dir.resolve()))
    home = run_dir / "home"
    pi_dir = home / "pi"
    pi_dir.mkdir(parents=True)
    (pi_dir / "models.json").write_text(models_json(cfg, base_url, model, profile), encoding="utf-8", newline="\n")
    (pi_dir / "settings.json").write_text(settings_json(cfg, shell=shell), encoding="utf-8", newline="\n")
    shutil.copyfile(Path(__file__).with_name("window-guard.ts"), home / "window-guard.ts")
    return home


def docker_cmd(cfg: PiConfig, *, workdir: Path, home: Path, run_id: str,
               prompt_env_name: str, base_url: str, model: str, image: str,
               name: str | None = None) -> list[str]:
    if platform.WINDOWS:
        raise ValueError("Pi Docker is unavailable in Windows source mode. Use --kernel pi.")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", prompt_env_name):
        raise ValueError("Prompt environment variable must be a shell identifier")

    container_home = Path("/agent")
    env = [arg for key, value in _pi_env(cfg, container_home).items() for arg in ("-e", f"{key}={value}")]
    script = f'printf "%s" "${{{prompt_env_name}}}" | pi "$@"'
    named = ["--name", name] if name is not None else []
    return [
        "docker", "run", "-d", *named, "--network", config.DOCKER_NETWORK, "--user", f"{os.getuid()}:{os.getgid()}",
        "--label", f"ases.run_id={run_id}", "--label", f"ases.base_url={base_url}",
        "-v", f"{workdir}:/work", "-v", f"{home}:/agent", "-w", "/work",
        "-e", prompt_env_name, *env,
        "--entrypoint", "sh", image, "-c", script, "sh", *_pi_args(cfg, container_home, model),
    ]


def _docker_env() -> dict[str, str]:
    names = {"PATH", "HOME", "USER", "SSH_AUTH_SOCK", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR"}
    return {name: value for name, value in os.environ.items() if name in names or name.startswith("DOCKER_")}


def _container_state(container: str, env: dict[str, str] | None = None) -> dict:
    result = subprocess.run(
        ["docker", "inspect", "--format", "{{json .State}}", container],
        check=True, capture_output=True, encoding="utf-8", errors="replace", env=env, timeout=10,
    )
    return json.loads(result.stdout)


def _final_text(log_path: Path) -> str:
    final_text = ""
    finish_reason = None
    for event in json_events(log_path):
        if event.get("type") in ("message_end", "turn_end"):
            messages = [event.get("message")]
        elif event.get("type") == "agent_end" and isinstance(event.get("messages"), list):
            messages = event["messages"]
        else:
            continue
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            finish_reason = message.get("stopReason", message.get("finish_reason"))
            content = message.get("content")
            if isinstance(content, str):
                final_text = content
            elif isinstance(content, list):
                final_text = "".join(
                    part["text"] for part in content
                    if isinstance(part, dict) and part.get("type") == "text"
                    and isinstance(part.get("text"), str)
                )
            else:
                final_text = ""
    text = strip_thinking(final_text)
    if not text.strip() and finish_reason == "length":
        raise ReplyTruncated()
    return text


def _profile_config(cfg: PiConfig, profile: ModelProfile | None, run_id: str) -> PiConfig:
    if profile is None:
        return cfg
    profile.check_window(run_id.split("-", 1)[0], cfg.window)
    output = min(cfg.window, max(profile.min_output, profile.max_output or cfg.max_output))
    return replace(cfg, max_output=output) if output != cfg.max_output else cfg


class PiRunner:
    """Store each invocation's Pi home and log in a dedicated run directory."""

    def __init__(self, port: int | None = None, *, runs_dir: Path | None = None,
                 image: str | None = None, cancelled: Event | None = None,
                 profile: ModelProfile | None = None, redact: SecretRedactor | None = None) -> None:
        self.port = port
        self.runs_dir = config.RUNS_DIR if runs_dir is None else runs_dir
        self.image = config.PI_IMAGE if image is None else image
        self.cancelled = cancelled
        self.profile = profile
        self.redact = redact or agent_redactor(profile)

    def availability_error(self) -> str:
        if platform.WINDOWS:
            return "infra: Docker executable is unavailable in Windows source mode"
        if shutil.which("docker") is None:
            return "infra: Docker executable is unavailable"
        try:
            result = subprocess.run(["docker", "image", "inspect", self.image],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=_docker_env(), timeout=6)
        except (OSError, subprocess.TimeoutExpired):
            return "infra: Docker daemon is unavailable"
        if result.returncode:
            if b"No such image" in result.stderr or b"No such object" in result.stderr:
                return "infra: Pi image is unavailable in Docker"
            return "infra: Docker daemon or Pi image is unavailable"
        return ""

    def run(self, workdir: Path, prompt: str, cfg: PiConfig, *, run_id: str) -> AgentResult:
        model = self.profile.model if self.profile is not None else config.MODEL
        cfg = _profile_config(cfg, self.profile, run_id)
        base_url = gateway_base_url(run_id, cfg.window, self.port).replace(
            "//127.0.0.1:", f"//{config.CONTAINER_GATEWAY_HOST}:", 1)
        home = _prepare_home(self.runs_dir, cfg, base_url, model, self.profile)
        log_path = home.parent / "agent.log"
        name = f"ases-{run_id}" if self.cancelled is not None else None
        if self.cancelled is not None and self.cancelled.is_set():
            return AgentResult("", -signal.SIGTERM, 0, log_path, False)

        command = docker_cmd(
            cfg, workdir=workdir.resolve(), home=home, run_id=run_id,
            prompt_env_name=_PROMPT_ENV, base_url=base_url, model=model, image=self.image, name=name,
        )
        started = time.monotonic()
        container = name
        host_env = _docker_env() if name or self.profile is not None else None
        timed_out = False
        deadline = started + cfg.timeout_s
        try:
            result = subprocess.run(command, check=True, capture_output=True, encoding="utf-8", errors="replace",
                                    env={**(os.environ if host_env is None else host_env), _PROMPT_ENV: prompt},
                                    timeout=15 if name else None)
            container = result.stdout.strip() or name
            if not container:
                raise RuntimeError("Docker did not return a Pi container ID")
            state = _container_state(container, host_env)
            while state["Running"]:
                remaining = deadline - time.monotonic()
                timed_out = remaining <= 0
                stopped = self.cancelled is not None and self.cancelled.wait(max(0, min(0.2, remaining)))
                if timed_out or stopped:
                    subprocess.run(["docker", "kill", container], capture_output=True, check=False, env=host_env, timeout=10)
                    state = _container_state(container, host_env)
                    break
                if self.cancelled is None:
                    time.sleep(min(0.5, remaining))
                state = _container_state(container, host_env)
        finally:
            if container:
                try:
                    logs = subprocess.run(["docker", "logs", container], stdout=subprocess.PIPE,
                                          stderr=subprocess.STDOUT, check=False, env=host_env, timeout=10)
                    log_path.write_bytes(self.redact.bytes(logs.stdout))
                finally:
                    subprocess.run(["docker", "rm", "-f", container], capture_output=True, check=False, env=host_env, timeout=10)

        return AgentResult(
            final_text=_final_text(log_path),
            exit_code=state["ExitCode"],
            secs=time.monotonic() - started,
            log_path=log_path,
            timed_out=timed_out,
        )


def agent_redactor(profile: ModelProfile | None, key: str | None = None) -> SecretRedactor:
    if profile is None:
        return SecretRedactor(key)
    return SecretRedactor(key or profile.read_key(), base_url=profile.base_url, header_values=profile.headers().values())


class LocalPiRunner:
    """Run Pi with a fresh home and the selected filesystem isolation."""

    def __init__(self, pi_bin: str, node_bin: str | None = None, *, runs_dir: Path, port: int,
                 model: str | None = None, api_key: str | None = None, cancelled: Event | None = None,
                 profile: ModelProfile | None = None, redact: SecretRedactor | None = None,
                 isolation: Isolation = Isolation(), shell: Path | None = None) -> None:
        self.pi_bin = pi_bin
        self.node_bin = node_bin
        self.runs_dir = runs_dir
        self.port = port
        self.model = profile.model if profile is not None else (config.MODEL if model is None else model)
        self.cancelled = cancelled
        self.profile = profile
        self.redact = redact or agent_redactor(profile, api_key)
        self.isolation = isolation
        self.shell = shell

    def run(self, workdir: Path, prompt: str, cfg: PiConfig, *, run_id: str) -> AgentResult:
        cfg = _profile_config(cfg, self.profile, run_id)
        base_url = gateway_base_url(run_id, cfg.window, self.port)
        if platform.WINDOWS:
            executable = windows.pi_entry(self.pi_bin)
            if executable is None:
                raise FileNotFoundError("Pi JavaScript entry point was not found")
            node = windows.native_executable(self.node_bin, "node.exe")
            if node is None:
                raise FileNotFoundError("Node executable was not found")
            shell = self.shell or windows.git_bash()
            if shell is None:
                raise FileNotFoundError("Git Bash was not found. Install Git for Windows or set ASES_GIT_BASH.")
            home = _prepare_home(self.runs_dir, cfg, base_url, self.model, self.profile, shell=shell)
            env = {**self.isolation.environment(home, bin_dirs=(node.parent,)), **_pi_env(cfg, home)}
            # Keep the session path short while preserving the archive reader's sessions/*/ layout.
            env["PI_CODING_AGENT_SESSION_DIR"] = str(home / "pi" / "sessions" / "run")
            command = [str(node), str(executable), *_pi_args(cfg, home, self.model)]
            return run_local(command, workdir, home, env, prompt=prompt.encode("utf-8"), timeout_s=cfg.timeout_s,
                             cancelled=self.cancelled, redact=self.redact, isolation=self.isolation,
                             mounts=(), private=(self.runs_dir.parent,), final_text=_final_text)
        pi = shutil.which(self.pi_bin)
        if pi is None:
            raise FileNotFoundError("Pi executable was not found")
        home = _prepare_home(self.runs_dir, cfg, base_url, self.model, self.profile)
        executable = Path(pi).absolute()
        visible_home, bin_dirs, mounts = home, [], []
        if self.isolation.bwrap:
            executable, mount = executable_in_sandbox(executable)
            mounts.append(mount)
            visible_home = HOME
        if self.node_bin is not None or self.isolation.bwrap:
            node = shutil.which(self.node_bin or "node")
            if node is None:
                raise FileNotFoundError("Node executable was not found")
            bin_dir = visible_home / "bin"
            if self.isolation.bwrap:
                bin_dir = Path("/opt/ases-node/bin")
                mounts.append(Mount(Path(node).resolve(), bin_dir / "node"))
            else:
                bin_dir.mkdir()
                (bin_dir / "node").symlink_to(Path(node).absolute())
            bin_dirs.append(bin_dir)
        env = {**self.isolation.environment(home, bin_dirs=bin_dirs), **_pi_env(cfg, visible_home)}
        command = [str(executable), *_pi_args(cfg, visible_home, self.model)]
        return run_local(command, workdir, home, env, prompt=prompt.encode(), timeout_s=cfg.timeout_s,
                         cancelled=self.cancelled, redact=self.redact, isolation=self.isolation,
                         mounts=tuple(mounts), private=(self.runs_dir.parent,), final_text=_final_text)


def cleanup(path: Path) -> None:
    path = path.absolute()
    if path.name in ("", ".."):
        raise ValueError("Cleanup requires a named directory")
    if not platform.WINDOWS:
        try:
            subprocess.run(
                ["docker", "run", "--rm", "-v", f"{path.parent}:/d",
                 "python:3.12-alpine", "rm", "-rf", f"/d/{path.name}"],
                check=True, capture_output=True,
            )
            return
        except (OSError, subprocess.CalledProcessError):
            pass
    try:
        platform.rmtree(path)
    except FileNotFoundError:
        pass
