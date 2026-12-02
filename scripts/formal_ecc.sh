#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")/.."

python=${ASES_PYTHON:-.venv/bin/python}
if [[ -z ${ASES_PYTHON:-} && ! -x $python ]]; then
  git_common_dir=$(git rev-parse --git-common-dir)
  python="$(dirname -- "$git_common_dir")/.venv/bin/python"
fi
if [[ ! -x $python ]]; then
  echo "formal_ecc: venv Python not found at $python. Set ASES_PYTHON to its path." >&2
  exit 2
fi

export PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"
exec "$python" - "$@" <<'PY'
import argparse
import hashlib
import os
import subprocess
import sys
from pathlib import Path

from ases.bench.protocol import Protocol, exp_dir, load_protocol


def verify_source(commit: str) -> None:
    if not commit:
        raise ValueError("Protocol code_commit is empty. Freeze the code commit before running formal ECC.")
    resolved = subprocess.run(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}"],
        capture_output=True, text=True,
    )
    if resolved.returncode:
        raise ValueError(f"Protocol code_commit {commit!r} is not a Git commit")
    compared = subprocess.run(["git", "diff", "--quiet", resolved.stdout.strip(), "HEAD", "--", "src"])
    if compared.returncode:
        raise ValueError("src/ at HEAD differs from the frozen code_commit or could not be compared")
    changes = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all", "--", "src/"],
        check=True, capture_output=True, text=True,
    )
    if changes.stdout:
        raise ValueError("src/ has uncommitted changes")


def ases(*args: str | Path, env: dict[str, str] | None = None) -> None:
    subprocess.run([sys.executable, "-m", "ases", *args], check=True, env=env)


def verify_tasks(protocol: Protocol, root: Path) -> None:
    errors = []
    for seed in protocol.seeds:
        directory = exp_dir(root, seed)
        tasks = directory / "tasks.jsonl"
        if not tasks.is_file():
            ases("gen-tasks", "--seed", str(seed), "--tokens", str(protocol.repo_tokens),
                 "--out", tasks, "--work", directory / "gen")
        digest = hashlib.sha256(tasks.read_bytes()).hexdigest()
        pinned = protocol.task_sha256.get(str(seed))
        if pinned is None:
            errors.append(f"Seed {seed} has no task_sha256 entry. Freeze SHA-256 {digest}.")
        elif digest != pinned:
            errors.append(f"Seed {seed} SHA-256 mismatch. Expected {pinned}, found {digest}.")
    if errors:
        raise ValueError("\n".join(errors))


def main() -> None:
    parser = argparse.ArgumentParser(prog="formal_ecc.sh", description="Run a frozen ECC protocol.")
    parser.add_argument("--protocol", type=Path, default=Path("bench/protocols/ecc-v1.json"))
    parser.add_argument("--root", type=Path, default=Path("runs/formal"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    protocol = load_protocol(args.protocol)
    verify_source(protocol.code_commit)
    verify_tasks(protocol, args.root)
    if args.dry_run:
        print(f"Dry run passed for {len(protocol.seeds)} seeds.")
        return

    env = os.environ | {
        "ASES_SMALL_WINDOW": str(protocol.small_window), "ASES_BIG_WINDOW": str(protocol.big_window),
        "ASES_C_RUN_USD": "0.6", "ASES_C_RUN_CALLS": "100",
    }
    per_seed_budget = str(protocol.budget_usd / len(protocol.seeds))
    for seed in protocol.seeds:
        directory = exp_dir(args.root, seed)
        ases("run", "--tasks", directory / "tasks.jsonl", "--groups", ",".join(protocol.groups),
             "--only-types", ",".join(protocol.task_types), "--reps", str(protocol.reps),
             "--exp", directory, "--budget", per_seed_budget, "--concurrency", "2",
             # src/ is verified frozen above, so commits that only touch docs/protocol may resume.
             "--allow-code-change", env=env)
    ases("formal-report", "--protocol", protocol.path, "--root", args.root)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"formal_ecc: {exc}")
PY
