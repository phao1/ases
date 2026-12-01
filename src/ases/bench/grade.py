"""Grade a benchmark response against an integer or the shop's tests."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

from .schema import Task

_ANSWER = re.compile(r"\bANSWER\s*=\s*((?:[+-][ \t]*)?[0-9][0-9,_]*)(?!\w|[.,][0-9])")
_TIMEOUT_S = 180


def _grade_answer(task: Task, answer_text: str) -> tuple[bool, str]:
    candidates = _ANSWER.findall(answer_text)
    if not candidates:
        return False, "Missing ANSWER=<integer>"
    try:
        answer = int(re.sub(r"[\s,_]", "", candidates[-1]))
    except ValueError:
        return False, "Invalid ANSWER integer"
    if answer == task.answer:
        return True, "Matched the expected answer"
    return False, f"Expected {task.answer}, got {answer}"


def _tail(output: str) -> str:
    return "\n".join(output.strip().splitlines()[-12:])[-1500:]


def grade(task: Task, answer_text: str, workdir: Path) -> tuple[bool, str]:
    """Grade a read-only answer or temporarily add and run the hidden tests."""
    if task.type == "T2":
        return _grade_answer(task, answer_text)

    hidden = workdir / "tests" / "_hidden"
    try:
        hidden.mkdir(parents=True)
    except OSError as exc:
        return False, f"Could not create the hidden test directory: {exc}"

    try:
        for relpath, source in task.hidden_tests.items():
            path = Path(relpath)
            if not path.parts or path.is_absolute() or ".." in path.parts:
                return False, f"Invalid hidden test path: {relpath}"
            test = hidden / path
            test.parent.mkdir(parents=True, exist_ok=True)
            test.write_text(source, encoding="utf-8", newline="\n")
        (hidden / "__init__.py").touch()

        # Read freshly edited source even if a previous test run cached bytecode.
        env = {
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPYCACHEPREFIX": str(hidden.resolve() / "bytecode"),
        }
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
            cwd=workdir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace", timeout=_TIMEOUT_S,
        )
        return result.returncode == 0, _tail(result.stdout) or f"pytest exited {result.returncode}"
    except subprocess.TimeoutExpired as exc:
        output = (exc.stdout or b"").decode("utf-8", errors="replace")
        detail = _tail(f"{output}\npytest timed out after {_TIMEOUT_S} seconds")
        return False, detail
    except OSError as exc:
        return False, f"Could not stage or run tests: {exc}"
    finally:
        shutil.rmtree(hidden)
