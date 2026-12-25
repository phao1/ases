"""Local model profiles and their pricing, independent of the gateway transport."""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import NoReturn
from urllib.parse import SplitResult, urlsplit, urlunsplit

from ases import config
from ases.platform import atomic_write_text

_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HEADER = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_PRICES = ("price_cache_hit", "price_input", "price_output")
_BUILTIN_NAME = "deepseek-flash"
LOCAL_MODELS = "models.local.json"
_LOCAL_KEYS = ".env.ases-model-keys"


def parse_base_url(url: str) -> SplitResult:
    try:
        base = urlsplit(url)
        if (base.scheme in {"http", "https"} and base.hostname and base.username is None
                and not (base.query or base.fragment) and (base.port is None or base.port > 0)
                and not any(character.isspace() or ord(character) < 32 for character in url)):
            return base
    except (ValueError, AttributeError, TypeError):
        pass
    raise ValueError("Expected an HTTP or HTTPS upstream base URL with an optional path")


@dataclass(frozen=True)
class ModelProfile:
    name: str
    base_url: str = field(repr=False)
    model: str
    context_window: int
    max_output: int | None = None
    label: str = ""
    free: bool = False
    price_cache_hit: float = 0.0
    price_input: float = 0.0
    price_output: float = 0.0
    api_key_env: str | None = None
    api_key_file: Path | None = field(default=None, repr=False)
    extra_body: Mapping[str, object] = field(default_factory=dict, repr=False)
    drop_params: tuple[str, ...] = ()
    extra_headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    token_param: str = "max_tokens"
    ca_file: Path | None = field(default=None, repr=False)
    verify_tls: bool = True
    timeout_s: float = 600
    max_retries: int = 4
    max_concurrency: int = 0
    min_output: int = 0
    stream_only: bool = False
    modalities: tuple[str, ...] = ()
    _source: Path | None = field(default=None, repr=False, compare=False, kw_only=True)
    _config_sources: tuple[Path, ...] = field(default=(), repr=False, compare=False, kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name):
            raise ValueError("Model profile name must match [A-Za-z0-9._-]{1,64}")
        try:
            parse_base_url(self.base_url)
        except ValueError as exc:
            self._invalid("base_url", str(exc))
        if not isinstance(self.model, str) or not self.model or any(
            ch.isspace() or ord(ch) < 32 for ch in self.model
        ):
            self._invalid("model", "expected a nonempty model ID without whitespace")
        if not isinstance(self.label, str) or any(ord(ch) < 32 for ch in self.label):
            self._invalid("label", "expected display text")
        for key in ("context_window", "max_output", "min_output", "max_retries", "max_concurrency"):
            value = getattr(self, key)
            if key == "max_output" and value is None:
                continue
            minimum = 1 if key in {"context_window", "max_output"} else 0
            if type(value) is not int or value < minimum:
                self._invalid(key, f"expected an integer of at least {minimum}")
        if self.max_output is not None and self.min_output > self.max_output:
            self._invalid("min_output", "must be no greater than max_output")
        for key in (*_PRICES, "timeout_s"):
            value = getattr(self, key)
            if type(value) not in (int, float) or not 0 <= value < math.inf or key == "timeout_s" and not value:
                self._invalid(key, "expected a finite positive number" if key == "timeout_s"
                              else "expected a finite nonnegative number")
        for key in ("verify_tls", "free", "stream_only"):
            if type(getattr(self, key)) is not bool:
                self._invalid(key, "expected a boolean")
        if not isinstance(self.modalities, (tuple, list)) or any(
            not isinstance(value, str) or not _NAME.fullmatch(value) for value in self.modalities
        ):
            self._invalid("modalities", "expected a list of modality names")
        object.__setattr__(self, "modalities", tuple(dict.fromkeys(self.modalities)))
        if self.token_param not in ("max_tokens", "max_completion_tokens"):
            self._invalid("token_param", "expected max_tokens or max_completion_tokens")
        if self.api_key_env is not None and (
            not isinstance(self.api_key_env, str) or not _ENV.fullmatch(self.api_key_env)
        ):
            self._invalid("api_key_env", "expected an environment variable name")
        if self.api_key_env is not None and self.api_key_file is not None:
            self._invalid("api_key_env", "choose api_key_env or api_key_file")
        for key in ("api_key_file", "ca_file"):
            if (value := getattr(self, key)) is not None:
                if not isinstance(value, (str, Path)) or not value or "\0" in str(value):
                    self._invalid(key, "expected a file path")
                try:
                    path = Path(value).expanduser()
                except RuntimeError:
                    self._invalid(key, "unable to expand the file path")
                if self._source is not None:
                    path = self._source.parent / path
                object.__setattr__(self, key, path.absolute())
        if not isinstance(self.drop_params, (list, tuple)) or any(
            not isinstance(key, str) or not key for key in self.drop_params
        ):
            self._invalid("drop_params", "expected a list of request field names")
        if self.stream_only and "stream" in self.drop_params:
            self._invalid("drop_params", "cannot drop stream from a stream-only profile")
        object.__setattr__(self, "drop_params", tuple(self.drop_params))
        try:
            if not isinstance(self.extra_body, Mapping) or any(not isinstance(k, str) for k in self.extra_body):
                raise ValueError
            body = json.loads(json.dumps(dict(self.extra_body), allow_nan=False))
        except (ValueError, TypeError, RecursionError):
            self._invalid("extra_body", "expected a JSON object")
        object.__setattr__(self, "extra_body", body)
        if not isinstance(self.extra_headers, Mapping) or any(
            not isinstance(key, str) or not _HEADER.fullmatch(key) or not isinstance(value, str)
            or "\r" in value or "\n" in value or (value.startswith("env:") and not _ENV.fullmatch(value[4:]))
            for key, value in self.extra_headers.items()
        ):
            self._invalid("extra_headers", "expected HTTP headers or env:NAME values")
        object.__setattr__(self, "extra_headers", dict(self.extra_headers))

    def _invalid(self, key: str, message: str) -> NoReturn:
        raise ValueError(f"Model profile {self.name!r}, field {key!r}: {message}") from None

    @property
    def builtin(self) -> bool:
        return isinstance(self, _BuiltinProfile)

    @property
    def has_price(self) -> bool:
        return not self.free and bool(self.price_cache_hit or self.price_input or self.price_output)

    @property
    def pricing_unknown(self) -> bool:
        return not self.free and not self.has_price

    @property
    def peak_pricing(self) -> bool:
        return self.builtin and self.model in config.PRICING

    def cost_usd(self, cache_hit: int, cache_miss: int, output: int, *, peak: bool = False) -> float:
        if self.free:
            return 0.0
        if self.peak_pricing:
            return config.cost_usd(self.model, cache_hit, cache_miss, output, peak=peak)
        return (cache_hit * self.price_cache_hit + cache_miss * self.price_input
                + output * self.price_output) / 1_000_000

    def check_window(self, group: str, window: int) -> None:
        if not 0 < window <= self.context_window:
            raise ValueError(f"{group} window {window} must be positive and within the model profile "
                             f"{self.name!r} limit of {self.context_window} tokens")

    def output_limit(self, requested: int, available: int) -> int:
        output = max(self.min_output, requested)
        return max(0, min(available, self.max_output or output, output))

    @property
    def client_timeout_s(self) -> float:
        if self.builtin:
            return 300
        # The client must allow for the initial request, retries, and one JSON mode fallback.
        return self.timeout_s * (self.max_retries + 2) + 60 * self.max_retries + 1

    @property
    def needs_key(self) -> bool:
        return self.api_key_env is not None or self.api_key_file is not None

    def read_key(self) -> str | None:
        if self.api_key_env is not None:
            return os.environ.get(self.api_key_env) or None
        if self.api_key_file is not None:
            try:
                return self.api_key_file.read_text(encoding="utf-8-sig").strip() or None
            except FileNotFoundError:
                return None
            except (OSError, UnicodeError):
                self._invalid("api_key_file", "unable to read the key file")
        return None

    def headers(self) -> dict[str, str]:
        return {name: value for name, raw in self.extra_headers.items()
                if (value := os.environ.get(raw[4:]) if raw.startswith("env:") else raw) is not None}

    def private_paths(self) -> tuple[Path, ...]:
        paths = (self._source, *self._config_sources, self.api_key_file, self.ca_file)
        return tuple(dict.fromkeys(path for entry in paths if entry is not None
                                   for path in (entry, entry.resolve())))


class _BuiltinProfile(ModelProfile):
    """The legacy gateway protocol selected by default."""


def builtin_profile(*, model: str | None = None, base_url: str | None = None) -> ModelProfile:
    model = os.environ.get("ASES_MODEL", config.MODEL) if model is None else model
    host = os.environ.get("ASES_UPSTREAM_HOST", config.UPSTREAM_HOST)
    if base_url is None:
        base_url = os.environ.get("ASES_UPSTREAM_BASE_URL") or f"https://{host}/v1"
    price = config.PRICING.get(model)
    return _BuiltinProfile(
        _BUILTIN_NAME, base_url, model, 1_000_000, label="DeepSeek Flash" if model == _BUILTIN_NAME else model,
        price_cache_hit=price.cache_hit if price else 0.0, price_input=price.cache_miss if price else 0.0,
        price_output=price.output if price else 0.0, api_key_env="DEEPSEEK_API_KEY",
        extra_body={"thinking": {"type": "disabled"}}, max_retries=0,
    )


def _models_path(path: Path | None) -> Path | None:
    explicit = path or os.environ.get("ASES_MODELS_FILE")
    if explicit:
        return Path(explicit).expanduser().absolute()
    for candidate in (config.REPO_ROOT / LOCAL_MODELS, Path.home() / ".config/ases/models.json"):
        if candidate.exists():
            return candidate.absolute()
    return None


def _parse_profiles(raw: object, path: Path) -> tuple[dict[str, ModelProfile], str | None]:
    if not isinstance(raw, dict) or set(raw) - {"profiles", "default"}:
        raise ValueError("Expected a model configuration with profiles and an optional default")
    definitions = raw.get("profiles", {})
    if isinstance(definitions, list) and all(isinstance(item, dict) for item in definitions):
        items = [(item.get("name"), item) for item in definitions]
    elif isinstance(definitions, dict):
        items = definitions.items()
    else:
        raise ValueError("Expected profiles to be an object or a list of named profiles")
    allowed = {item.name for item in fields(ModelProfile) if not item.name.startswith("_")}
    profiles = {}
    for name, values in items:
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError("Model profile name must match [A-Za-z0-9._-]{1,64}")
        if name == _BUILTIN_NAME or name in profiles:
            raise ValueError(f"Duplicate or reserved model profile name {name!r}")
        if not isinstance(values, dict):
            raise ValueError(f"Model profile {name!r} must be an object")
        if unknown := sorted(values.keys() - allowed):
            raise ValueError(f"Model profile {name!r} has unknown field {unknown[0]!r}")
        if values.get("name", name) != name:
            raise ValueError(f"Model profile {name!r} has a mismatched name field")
        for key in ("base_url", "model", "context_window"):
            if key not in values:
                raise ValueError(f"Model profile {name!r} is missing field {key!r}")
        profiles[name] = ModelProfile(**{**values, "name": name}, _source=path)
    default = raw.get("default")
    if default is not None and (not isinstance(default, str) or default not in (*profiles, _BUILTIN_NAME)):
        raise ValueError("The default model profile must name a configured or built-in profile")
    return profiles, default


def _local_profiles(path: Path | None) -> tuple[dict[str, ModelProfile], str | None]:
    models_file = _models_path(path)
    if models_file is None:
        return {}, None
    try:
        raw = json.loads(models_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        raise ValueError("Unable to read the model profiles JSON file") from None
    return _parse_profiles(raw, models_file)


def load_profiles(path: Path | None = None) -> dict[str, ModelProfile]:
    profiles, _ = _local_profiles(path)
    return {_BUILTIN_NAME: builtin_profile(), **profiles}


def completion_base_url(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("请输入有效的 HTTP 或 HTTPS 接口地址。")
    try:
        url = parse_base_url(value.strip())
    except ValueError:
        raise ValueError("请输入有效的 HTTP 或 HTTPS 接口地址。") from None
    return urlunsplit((url.scheme, url.netloc, url.path.rstrip("/") or "/v1", "", ""))


def submitted_api_key(data: dict) -> str | None:
    if "api_key" not in data:
        return None
    key = data["api_key"]
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,4096}", key.strip()):
        raise ValueError("请输入有效的 API Key，或选择无需密钥。")
    return key.strip()


def save_local_profiles(path: Path, data: dict) -> tuple[dict[str, ModelProfile], str, list[str]]:
    fields = {"name", "base_url", "model", "context_window", "api_key", "api_key_env", "stream_only", "update_shared",
              "models"}
    if data.keys() - fields:
        raise ValueError("模型配置包含未知字段。")
    address = completion_base_url(data.get("base_url"))
    secret = submitted_api_key(data)
    path = path.absolute()
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raw = {"profiles": {}}
    except (OSError, ValueError, RecursionError):
        raise ValueError("本地模型配置无法读取。请先修正 models.local.json。") from None
    old_profiles, _ = _parse_profiles(raw, path)
    definitions = raw.get("profiles", {})
    if isinstance(definitions, list):
        definitions = {item["name"]: item for item in definitions}
    key_env = data.get("api_key_env", "")
    if not isinstance(key_env, str) or secret and key_env.strip():
        raise ValueError("请选择一种密钥配置方式，并填写正确的值。")
    if "models" in data:
        updates = _imported_profiles(definitions, address, data["models"], data.get("context_window"))
    else:
        if any(not isinstance(data.get(key), str) or not data[key].strip() for key in ("name", "model")):
            raise ValueError("请填写 Profile 名称和模型 ID。")
        name = data["name"].strip()
        updates = {name: {"model": data["model"].strip(), "context_window": data.get("context_window")}}
        if data.get("update_shared") is True and (old := definitions.get(name, {}).get("base_url")):
            definitions = {key: ({**value, "base_url": address} if value.get("base_url") == old else value)
                           for key, value in definitions.items()}
    for name, values in updates.items():
        updated = {**definitions.get(name, {}), **values, "base_url": address,
                   "stream_only": data.get("stream_only", False)}
        if secret or "api_key_env" in data:
            updated.pop("api_key_env", None)
            updated.pop("api_key_file", None)
        if key_env.strip():
            updated["api_key_env"] = key_env.strip()
        definitions[name] = updated
    names = list(updates)
    document = {"profiles": definitions, "default": raw.get("default") or names[0]}
    profiles, default = _parse_profiles(document, path)
    key_directory = path.parent / _LOCAL_KEYS
    key_file = None
    try:
        if secret:
            key_directory.mkdir(mode=0o700, exist_ok=True)
            if key_directory.is_symlink() or not key_directory.is_dir():
                raise ValueError("无法安全保存本机密钥文件。")
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=key_directory, suffix=".key", delete=False) as file:
                key_file = Path(file.name)
                file.write(secret)
            for name in names:
                definitions[name]["api_key_file"] = str(key_file.relative_to(path.parent))
                profiles[name] = replace(profiles[name], api_key_file=key_file)
        atomic_write_text(path, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    except BaseException:
        if key_file is not None:
            key_file.unlink(missing_ok=True)
        raise
    if not key_directory.is_symlink():
        active_keys = {profile.api_key_file for profile in profiles.values()}
        old_keys = {profile.api_key_file for profile in old_profiles.values() if profile.api_key_file is not None}
        for previous_key in old_keys - active_keys:
            if previous_key.parent == key_directory:
                try:
                    previous_key.unlink(missing_ok=True)
                except OSError:
                    pass
    return profiles, default or names[0], names


def _imported_profiles(existing: dict, address: str, rows: object, fallback: object) -> dict:
    if not isinstance(rows, list) or not rows:
        raise ValueError("请先读取代理的模型列表。")
    matching = {row["model"]: name for name, row in existing.items() if row["base_url"] == address}
    updates = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(model := row.get("id"), str) or not model:
            raise ValueError("模型列表包含无效的模型 ID。")
        name = matching.get(model, model)
        if (not _NAME.fullmatch(name) or name == _BUILTIN_NAME
                or name in existing and model not in matching or name in updates and updates[name]["model"] != model):
            prefix = re.sub(r"[^A-Za-z0-9._-]", "-", model)[:51]
            suffix = sha256(f"{address}\n{model}".encode()).hexdigest()[:12]
            name = f"{prefix}-{suffix}"
        window = row.get("context_window") or existing.get(name, {}).get("context_window") or fallback
        if type(window) is not int or window < 1:
            raise ValueError("有模型缺少上下文窗口。请填写缺省窗口后再导入。")
        values = {"model": model, "context_window": window}
        if row.get("modalities"):
            values["modalities"] = row["modalities"]
        updates[name] = values
    return updates


def select_profile(path: Path | None = None, name: str | None = None, *,
                   model: str | None = None, base_url: str | None = None,
                   api_key_env: str | None = None) -> ModelProfile:
    selected = name or os.environ.get("ASES_MODEL_PROFILE")
    profiles, default = _local_profiles(path)
    selected = selected or default or _BUILTIN_NAME
    if selected == _BUILTIN_NAME:
        profile = builtin_profile(model=model, base_url=base_url)
    elif selected in profiles:
        profile = profiles[selected]
        if model is not None or base_url is not None:
            profile = replace(profile, model=profile.model if model is None else model,
                              base_url=profile.base_url if base_url is None else base_url)
    else:
        raise ValueError("Unknown model profile. Run 'ases models list' for available names.")
    if api_key_env is not None:
        profile = replace(profile, api_key_env=api_key_env, api_key_file=None)
    return profile


def model_identity(profile: "ModelProfile | None") -> dict | None:
    """Model metadata to attach to traces (never includes secrets such as API keys)."""
    if profile is None:
        return None
    return {
        "model_id": profile.model,
        "model_name": profile.label or profile.name,
        "model_profile": profile.name,
        "model_api": profile.base_url,
        "context_window": profile.context_window,
    }
