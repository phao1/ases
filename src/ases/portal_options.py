"""Local portal choices and public projections of machine configuration."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from pathlib import Path
from threading import RLock

from ases import config
from ases.agents.isolation import isolation_choice
from ases.agents.kernels import KERNEL_CHOICES, KernelSelection, KernelUnavailable, kernel_choice, resolve_kernel
from ases.bench.suites import ESTIMATED_CALLS, SuiteRegistry
from ases.cli_models import check_lines, test_profile
from ases.compare import CompareRuntime
from ases.core.techniques import Techniques
from ases.model_options import read_key
from ases.models import LOCAL_MODELS, ModelProfile, _local_profiles, _models_path, load_profiles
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
                                    **({"modalities": profile.modalities} if profile.modalities else {}),
                                    **({"stream_only": True} if profile.stream_only else {}),
                                    **({"pricing_unknown": True} if profile.pricing_unknown else {})}
                                   for profile in self.profiles.values()]}


class PortalOptions:
    def __init__(self, runtime: CompareRuntime, models_file: Path | None = None) -> None:
        self.runtime = runtime
        self._kernels: dict[str, KernelSelection | None] = {}
        self._kernel_lock = RLock()
        self.glossary = json.loads((config.REPO_ROOT / "docs/portal/glossary.json").read_text(encoding="utf-8"))
        default_path = _models_path(models_file)
        defaults = load_profiles(default_path)
        defaults[runtime.profile.name] = runtime.profile
        self.model_configs = {
            "default": ModelConfig(default_path.name if default_path else "内置模型配置", defaults, runtime.profile.name)
        }
        paths = {default_path.resolve()} if default_path else set()
        private_paths = [*runtime.private_paths()]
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
        all_profiles = [profile for source in self.model_configs.values() for profile in source.profiles.values()]
        self.private_paths = tuple(dict.fromkeys((*private_paths, *(
            path for profile in all_profiles for path in profile.private_paths()
        ))))
        self.suites = SuiteRegistry(private_paths=self.private_paths)
        self.redact = SecretRedactor(runtime.api_key, header_values=(
            runtime.endpoint.rstrip("/"), *(secret for profile in all_profiles
                                            for secret in (profile.base_url.rstrip("/"), *profile.headers().values()))
        ), replacement="[redacted]")

    def profile(self, name: str | None, model_config: str | None = None) -> ModelProfile:
        key = "default" if model_config is None else model_config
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
        profile = self.profile(name, model_config)
        if profile is self.runtime.profile:
            return replace(self.runtime, extra_private_paths=self.private_paths)
        return replace(self.runtime, profile=profile, api_key=read_key(profile, self.runtime.env_file),
                       upstream_base_url=None, extra_private_paths=self.private_paths)

    def _kernel(self, name: str) -> KernelSelection | None:
        with self._kernel_lock:
            if name == "auto":
                return self._kernel("pi") or self._kernel("pi-docker")
            if name not in self._kernels:
                try:
                    found = KernelSelection(name, "") if self.runtime.pi_factory is not None else resolve_kernel(name)
                except KernelUnavailable:
                    found = None
                self._kernels[name] = found
            return self._kernels[name]

    def kernel(self, name: str) -> KernelSelection:
        if name not in KERNEL_CHOICES:
            raise ValueError("请选择清单中的内核。")
        found = self._kernel(name)
        if found is None:
            raise ValueError(self.glossary["kernels"][name]["hint"])
        return found

    def default_kernel(self) -> str:
        return kernel_choice(self.runtime.kernel) or "auto"

    def test(self, name: str, model_config: str | None = None) -> dict:
        runtime = self.runtime_for(name, model_config)
        checks = test_profile(runtime.profile, runtime.api_key, upstream_base_url=runtime.upstream_base_url)
        return {"ok": all(check.status == "pass" for check in checks if check.required), "lines": check_lines(checks)}

    def public(self, max_usd: float) -> dict:
        kernels = []
        for name in KERNEL_CHOICES:
            found = self._kernel(name)
            item = self.glossary["kernels"][name]
            kernels.append({"name": name, "label": item["name"], "available": found is not None,
                            "resolved": found.name if found is not None else None,
                            "version": (found.version or None) if found is not None else None,
                            "reason": "" if found is not None else item["hint"]})
        default_kernel = self.default_kernel()
        if self._kernel(default_kernel) is None:
            default_kernel = next((entry["name"] for entry in kernels if entry["available"]), default_kernel)
        cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
        try:
            memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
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
