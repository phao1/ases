"""Global configuration: model, windows, budgets, pricing, paths."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNS_DIR = Path(os.environ.get("ASES_RUNS_DIR", REPO_ROOT / "runs"))

MODEL = os.environ.get("ASES_MODEL", "deepseek-flash")
UPSTREAM_HOST = os.environ.get("ASES_UPSTREAM_HOST", "api.deepseek.com")
PROXY_PORT = int(os.environ.get("ASES_PROXY_PORT", "18080"))

# Scaled experiment: small agents at SMALL_WINDOW, target equivalence at BIG_WINDOW.
SMALL_WINDOW = int(os.environ.get("ASES_SMALL_WINDOW", "100000"))
BIG_WINDOW = int(os.environ.get("ASES_BIG_WINDOW", "200000"))
SWEEP_MIN_REGIONS = 12

PI_IMAGE = os.environ.get("ASES_PI_IMAGE", "sca-sandbox-pi:latest")
# How Pi containers reach the gateway. Linux: host networking + loopback. Docker Desktop (macOS)
# without host networking: ASES_DOCKER_NETWORK=bridge, ASES_CONTAINER_GATEWAY_HOST=host.docker.internal.
DOCKER_NETWORK = os.environ.get("ASES_DOCKER_NETWORK", "host")
CONTAINER_GATEWAY_HOST = os.environ.get("ASES_CONTAINER_GATEWAY_HOST", "127.0.0.1")


@dataclass(frozen=True)
class Price:
    """USD per 1M tokens at off-peak; peak is `peak_multiplier` times these."""
    cache_hit: float
    cache_miss: float
    output: float
    peak_multiplier: float = 2.0


PRICING: dict[str, Price] = {
    "deepseek-flash": Price(cache_hit=0.003, cache_miss=0.15, output=0.6),
    "deepseek-v4-pro": Price(cache_hit=0.022, cache_miss=0.66, output=1.98),
}

# Peak hours (UTC), Monday-Friday: 01:00-04:00 and 06:00-10:00.
PEAK_HOURS_UTC = ((1, 4), (6, 10))


def is_peak(ts: datetime | None = None) -> bool:
    ts = ts or datetime.now(timezone.utc)
    ts = ts.astimezone(timezone.utc)
    if ts.weekday() >= 5:
        return False
    return any(start <= ts.hour < end for start, end in PEAK_HOURS_UTC)


def cost_usd(model: str, cache_hit: int, cache_miss: int, output: int, *, peak: bool) -> float:
    price = PRICING.get(model)
    if price is None:
        return 0.0
    mult = price.peak_multiplier if peak else 1.0
    return mult * (cache_hit * price.cache_hit + cache_miss * price.cache_miss
                   + output * price.output) / 1_000_000


@dataclass
class Budget:
    total_usd: float = float(os.environ.get("ASES_BUDGET_USD", "10"))
    # Per-task fuse for C / C1 / R (all sub-runs included). Larger windows need more headroom.
    per_c_run_usd: float = field(default_factory=lambda: float(os.environ.get("ASES_C_RUN_USD", "0.15")))
    per_c_run_calls: int = field(default_factory=lambda: int(os.environ.get("ASES_C_RUN_CALLS", "60")))

    def c_task_caps(self, regions: int) -> tuple[int, float]:
        if regions > SWEEP_MIN_REGIONS:
            return max(self.per_c_run_calls, 3 * regions + 40), max(self.per_c_run_usd, 0.02 * regions)
        return self.per_c_run_calls, self.per_c_run_usd


@dataclass
class Settings:
    model: str = MODEL
    small_window: int = SMALL_WINDOW
    big_window: int = BIG_WINDOW
    proxy_port: int = PROXY_PORT
    runs_dir: Path = RUNS_DIR
    budget: Budget = field(default_factory=Budget)
