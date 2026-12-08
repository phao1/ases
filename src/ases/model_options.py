"""Shared command-line selection, including the legacy DeepSeek env-file option."""

import argparse
from pathlib import Path

from ases.models import ModelProfile, select_profile


def add_model_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--models-file", type=Path)
    parser.add_argument("--model-profile", metavar="NAME")
    parser.add_argument("--upstream-base-url")
    parser.add_argument("--api-key-env", metavar="VAR")


def profile_from_args(args: argparse.Namespace) -> ModelProfile:
    return select_profile(args.models_file, args.model_profile, model=getattr(args, "model", None),
                          base_url=args.upstream_base_url, api_key_env=args.api_key_env)


def read_key(profile: ModelProfile, env_file: Path | None = None) -> str | None:
    if env_file is not None and profile.builtin and profile.api_key_env == "DEEPSEEK_API_KEY":
        try:
            key = None
            with env_file.open(encoding="utf-8") as file:
                for line in file:
                    name, sep, value = line.partition("=")
                    if sep and name.strip() == profile.api_key_env:
                        key = value.strip()
                        if len(key) >= 2 and key[0] in ('"', "'") and key[0] == key[-1]:
                            key = key[1:-1]
            if key:
                return key
        except FileNotFoundError:
            pass
        except (OSError, UnicodeError):
            raise ValueError("Unable to read the proxy environment file") from None
    return profile.read_key()
