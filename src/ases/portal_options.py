"""Local portal choices and public projections of machine configuration."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from http.client import HTTPException
from pathlib import Path
from threading import RLock

from ases import config, platform
from ases.agents.isolation import isolation_choice
from ases.agents.kernels import AUTO_KERNELS, KERNEL_CHOICES, KernelSelection, KernelUnavailable, kernel_choice, resolve_kernel
from ases.bench.suites import ESTIMATED_CALLS, SuiteRegistry
from ases.cli_models import check_lines, test_profile
from ases.compare import CompareRuntime
from ases.core.techniques import Techniques
from ases.gateway.proxy import _url_upstream
from ases.model_options import read_key
from ases.models import (
    LOCAL_MODELS, ModelProfile, _local_profiles, _models_path, completion_base_url, load_profiles, save_local_profiles,
    submitted_api_key,
)
from ases.privacy import SecretRedactor


@dataclass(frozen=True)
class ModelConfig:
    label: str
    profiles: dict[str, ModelProfile]
    default_profile: str | None
    issue: str = ""

    def public(self) -> dict:
        return {"label": self.label, "default_profile": self.default_profile, "issue": self.issue,
                "model_profiles": [{"name": profile.name, "label": profile.label or profile.name,
                                    "window": profile.context_window, "free": not profile.has_price,
                                    **({"builtin": True} if profile.builtin else {}),
                                    **({"modalities": profile.modalities} if profile.modalities else {}),
                                    **({"stream_only": True} if profile.stream_only else {}),
                                    **({"pricing_unknown": True} if profile.pricing_unknown else {})}
                                   for profile in self.profiles.values()]}


def discover_models(data: dict) -> list[dict]:
    key_env = data.get("api_key_env", "")
    if data.keys() - {"base_url", "api_key", "api_key_env"} or not isinstance(key_env, str):
        raise ValueError("请填写接口地址和鉴权方式。")
    key = submitted_api_key(data)
    if key and key_env.strip():
        raise ValueError("请选择一种密钥配置方式。")
    url = completion_base_url(data.get("base_url", ""))
    profile = ModelProfile("portal-discovery", url, "discovery", 1, api_key_env=key_env.strip() or None, timeout_s=8)
    key = key or profile.read_key()
    if profile.needs_key and not key:
        raise ValueError("门户进程中未找到该密钥环境变量。")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        status, _, body = _url_upstream(url, profile)("GET", "/v1/models", None, headers)
    except (OSError, HTTPException, ValueError):
        raise ValueError("无法连接模型接口。请检查地址和端口，确认本机代理已启动。") from None
    if not 200 <= status < 300:
        raise ValueError(f"模型列表接口返回 HTTP {status}。也可以手动填写模型 ID。")
    try:
        rows = json.loads(body)["data"]
        if not isinstance(rows, list):
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise ValueError("模型列表格式不兼容。请手动填写模型 ID。") from None
    models = {}
    redact = SecretRedactor(key)
    for item in rows:
        if not isinstance(item, dict) or not isinstance(name := item.get("id"), str) or not name.strip():
            continue
        if redact.text(name) != name:
            continue
        limit = item.get("context_window", item.get("context_length", item.get("max_input_tokens")))
        models[name] = {"id": name, "context_window": limit if type(limit) is int and limit > 0 else None}
        if isinstance(modalities := item.get("modalities"), list) and all(
            isinstance(value, str) and redact.text(value) == value for value in modalities
        ):
            models[name]["modalities"] = modalities
    return list(models.values())


class PortalOptions:
    def __init__(self, runtime: CompareRuntime, models_file: Path | None = None) -> None:
        self.runtime = runtime
        self._kernels: dict[str, KernelSelection | None] = {}
        self._kernel_lock = RLock()
        self._profile_lock = RLock()
        self.glossary = json.loads((config.REPO_ROOT / "docs/portal/glossary.json").read_text(encoding="utf-8"))
        default_path = _models_path(models_file)
        self._default_path = default_path
        self._local_path = config.REPO_ROOT / LOCAL_MODELS
        defaults = load_profiles(default_path)
        defaults[runtime.profile.name] = runtime.profile
        self.model_configs = {
            "default": ModelConfig(default_path.name if default_path else "内置模型配置", defaults, runtime.profile.name)
        }
        paths = {default_path.resolve()} if default_path else set()
        private_paths = [*runtime.private_paths(), self._local_path, self._local_path.resolve()]
        if default_path:
            private_paths.extend((default_path, default_path.resolve()))
        for key, filename in (("local", LOCAL_MODELS), ("example", "models.example.json")):
            path = config.REPO_ROOT / filename
            if not path.is_file() or path.resolve() in paths:
                continue
            paths.add(path.resolve())
            private_paths.extend((path.absolute(), path.resolve()))
            try:
                profiles, default = _local_profiles(path)
            except ValueError:
                self.model_configs[key] = ModelConfig(filename, {}, None, "配置文件无法读取或格式无效")
                continue
            self.model_configs[key] = ModelConfig(filename, profiles,
                                                  default if default in profiles else next(iter(profiles), None),
                                                  "" if profiles else "配置文件中没有模型 Profile")
        self._config_paths = tuple(private_paths)
        self._refresh_profile_metadata()

    def _refresh_profile_metadata(self) -> None:
        all_profiles = [profile for source in self.model_configs.values() for profile in source.profiles.values()]
        self.private_paths = tuple(dict.fromkeys((*self._config_paths, *(
            path for profile in all_profiles for path in profile.private_paths()
        ))))
        self.suites = SuiteRegistry(private_paths=self.private_paths)
        self.redact = SecretRedactor(self.runtime.api_key, header_values=(
            self.runtime.endpoint.rstrip("/"), *(secret for profile in all_profiles
                                            for secret in (profile.base_url.rstrip("/"), *profile.headers().values()))
        ), replacement="[redacted]")

    def editable_profile(self, name: str | None, model_config: str | None) -> dict:
        profile = self.profile(name, model_config)
        is_local = profile._source is not None and profile._source.resolve() == self._local_path.resolve()
        return {"name": "" if profile.builtin else profile.name, "base_url": profile.base_url,
                "model": profile.model, "context_window": profile.context_window, "stream_only": profile.stream_only,
                "builtin": profile.builtin, "has_key_file": is_local and profile.api_key_file is not None,
                "api_key_env": "" if profile.builtin else profile.api_key_env or ""}

    def configure_local(self, data: dict) -> dict:
        with self._profile_lock:
            path = self._local_path.resolve()
            profiles, default, names = save_local_profiles(path, data)
            key = "local"
            if self._default_path is not None and self._default_path.resolve() == path:
                key = "default"
                previous = self.model_configs[key]
                profiles = {**previous.profiles, **profiles}
                default = previous.default_profile
            self.model_configs = {**self.model_configs, key: ModelConfig(LOCAL_MODELS, profiles, default)}
            self._refresh_profile_metadata()
            return {"model_config": key, "model_profile": names[0], **({"imported": len(names)} if "models" in data else {})}

    def profile(self, name: str | None, model_config: str | None = None) -> ModelProfile:
        key = "default" if model_config is None else model_config
        if key == "local" and key not in self.model_configs and self._default_path == self._local_path:
            key = "default"
        if not isinstance(key, str) or key not in self.model_configs:
            raise ValueError("请选择门户列出的模型配置文件。")
        source = self.model_configs[key]
        if source.issue:
            raise ValueError(source.issue)
        if name is None:
            name = source.default_profile
        if not isinstance(name, str) or name not in source.profiles:
            raise ValueError("找不到所选模型。请从当前配置文件中选择 Profile。")
        return source.profiles[name]

    def runtime_for(self, name: str | None, model_config: str | None = None) -> CompareRuntime:
        with self._profile_lock:
            profile = self.profile(name, model_config)
            if profile is self.runtime.profile:
                return replace(self.runtime, extra_private_paths=self.private_paths)
            return replace(self.runtime, profile=profile, api_key=read_key(profile, self.runtime.env_file),
                           upstream_base_url=None, extra_private_paths=self.private_paths)

    def _kernel(self, name: str) -> KernelSelection | None:
        with self._kernel_lock:
            if name == "auto":
                return next((found for candidate in AUTO_KERNELS if (found := self._kernel(candidate)) is not None),
                            None)
            if name not in self._kernels:
                try:
                    found = KernelSelection(name, "") if self.runtime.pi_factory is not None else resolve_kernel(name)
                except (KernelUnavailable, OSError):
                    found = None
                self._kernels[name] = found
            return self._kernels[name]

    def kernel(self, name: str) -> KernelSelection:
        if name not in KERNEL_CHOICES:
            raise ValueError("请选择清单中的内核。")
        found = self._kernel(name)
        if found is None:
            raise ValueError(self.kernel_description(name)[1])
        return found

    def kernel_description(self, name: str) -> tuple[str, str]:
        item = self.glossary.get("kernels", {}).get(name, {})
        return item.get("name", name), item.get("hint", f"请安装 {name} 并确认命令可运行。")

    def default_kernel(self) -> str:
        return kernel_choice(self.runtime.kernel) or "auto"

    @staticmethod
    def missing_key_hint(runtime: CompareRuntime) -> str:
        profile = runtime.profile
        if not profile.needs_key or runtime.api_key:
            return ""
        if profile.builtin:
            return "内置 DeepSeek Profile 需要 DEEPSEEK_API_KEY。使用本地代理时，请选择或配置本地 Profile。"
        if profile.api_key_env:
            return f"门户进程未设置 {profile.api_key_env}。免密代理可在「配置连接」中选择无需密钥。"
        return "未读到已配置的密钥文件。请在「配置连接」中重新设置鉴权。"

    def test(self, name: str, model_config: str | None = None) -> dict:
        runtime = self.runtime_for(name, model_config)
        if hint := self.missing_key_hint(runtime):
            return {"ok": False, "lines": [f"✗ 未发送模型请求。{hint}"]}
        checks = test_profile(runtime.profile, runtime.api_key, upstream_base_url=runtime.upstream_base_url)
        return {"ok": all(check.status == "pass" for check in checks if check.required), "lines": check_lines(checks)}

    def public(self, max_usd: float) -> dict:
        kernels = []
        for name in KERNEL_CHOICES:
            found = self._kernel(name)
            label, hint = self.kernel_description(name)
            kernels.append({"name": name, "label": label, "available": found is not None,
                            "resolved": found.name if found is not None else None,
                            "version": (found.version or None) if found is not None else None,
                            "reason": "" if found is not None else hint})
        default_kernel = self.default_kernel()
        if self._kernel(default_kernel) is None:
            default_kernel = next((entry["name"] for entry in kernels if entry["available"]), default_kernel)
        cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
        try:
            memory = (platform.windows_memory()[0] if platform.WINDOWS
                      else os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
        except (AttributeError, OSError, ValueError):
            memory = 0
        suites = self.suites.options()
        switches = self.glossary["switches"]
        model_configs = [{"id": key, **source.public()} for key, source in self.model_configs.items()]
        return {
            "suites": suites, "kernels": kernels,
            "model_profiles": model_configs[0]["model_profiles"], "model_configs": model_configs,
            "techniques": [
                {"id": name, "name": switches[name]["name"], "explain": switches[name]["explain"],
                 "options": {value: switches[name]["options"][value] for value in values}}
                for name, values in Techniques.options().items()
            ],
            "compare_calls": ESTIMATED_CALLS,
            "defaults": {"suite": next((item["id"] for item in suites if item["available"]), None),
                         "model_profile": self.runtime.profile.name, "kernel": default_kernel,
                         "concurrency": min(2, cpus), "reps": 1, "selection": 3,
                         "isolation": isolation_choice(self.runtime.isolation), "budget_usd": min(1, max_usd)},
            "hints": {"cpus": cpus, "memory_bytes": memory or None}, "max_usd": max_usd,
        }
