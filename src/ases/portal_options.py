"""Local portal choices and public projections of machine configuration."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from threading import RLock

from ases import config, platform
from ases.agents.isolation import isolation_choice
from ases.agents.kernels import KERNEL_CHOICES, KernelSelection, KernelUnavailable, kernel_choice, resolve_kernel
from ases.bench.suites import ESTIMATED_CALLS, SuiteRegistry
from ases.cli_models import check_lines, test_profile
from ases.compare import CompareRuntime
from ases.core.techniques import Techniques
from ases.model_options import read_key
from ases.models import ModelProfile, load_profiles
from ases.privacy import SecretRedactor


class PortalOptions:
    def __init__(self, runtime: CompareRuntime, models_file: Path | None = None) -> None:
        self.runtime = runtime
        self._kernels: dict[str, KernelSelection | None] = {}
        self._kernel_lock = RLock()
        self.glossary = json.loads((config.REPO_ROOT / "docs/portal/glossary.json").read_text(encoding="utf-8"))
        self.profiles = load_profiles(models_file)
        self.profiles[runtime.profile.name] = runtime.profile
        self.private_paths = tuple(dict.fromkeys((*runtime.private_paths(), *(
            path for profile in self.profiles.values() for path in profile.private_paths()
        ))))
        self.suites = SuiteRegistry(private_paths=self.private_paths)
        self.redact = SecretRedactor(runtime.api_key, header_values=(
            runtime.endpoint.rstrip("/"), *(secret for profile in self.profiles.values()
                                            for secret in (profile.base_url.rstrip("/"), *profile.headers().values()))
        ), replacement="[redacted]")

    def profile(self, name: str | None) -> ModelProfile:
        if name is None:
            return self.runtime.profile
        if not isinstance(name, str) or name not in self.profiles:
            raise ValueError("找不到所选模型。请从本机已配置的模型中选择。")
        return self.profiles[name]

    def runtime_for(self, name: str | None) -> CompareRuntime:
        profile = self.profile(name)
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

    def test(self, name: str) -> dict:
        runtime = self.runtime_for(name)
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
            memory = (platform.windows_memory()[0] if platform.WINDOWS
                      else os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
        except (AttributeError, OSError, ValueError):
            memory = 0
        suites = self.suites.options()
        switches = self.glossary["switches"]
        return {
            "suites": suites, "kernels": kernels,
            "model_profiles": [{"name": profile.name, "label": profile.label or profile.name,
                                "window": profile.context_window, "free": not profile.has_price}
                               for profile in self.profiles.values()],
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
