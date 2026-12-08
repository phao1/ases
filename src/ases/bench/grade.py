"""Grade benchmark answers or run the shop's tests."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from threading import Event

from ases.agents.isolation import Isolation, test_launch
from ases.knowledge.address import Address
from ases.paths import repo_relative
from ases.platform import rmtree, run_process
from ases.repository import excluded

from .real.suite import check_repair
from .schema import Task

_ANSWER = re.compile(r"\bANSWER\s*=\s*((?:[+-][ \t]*)?[0-9][0-9,_]*)(?!\w|[.,][0-9])")
# Markdown emphasis around the answer line (`**ANSWER=...**`) is common in agent output.
_AUDIT_MARKER = re.compile(r"^[ \t]*[`*_]*ANSWER[ \t]*=[ \t]*", re.MULTILINE)
_AUDIT_DELIMITERS = re.compile(r"""[\s,\[\](){}'"`*]+""")
_AUDIT_NAME = re.compile(r"(?:shop\.)?[A-Za-z_]\w*\.[A-Za-z_]\w*")
_DOTTED_NAME = re.compile(r"[^\W\d]\w*(?:\.[^\W\d]\w*)+")
_BRACKETS = {"[": "]", "(": ")", "{": "}"}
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


def _audit_entries(answer_text: str, name_pattern: re.Pattern[str]) -> list[str]:
    markers = list(_AUDIT_MARKER.finditer(answer_text))
    if not markers:
        return []
    lines = answer_text[markers[-1].end():].lstrip().splitlines()
    if not lines:
        return []

    names: list[str] = []
    closing = _BRACKETS.get(lines[0][:1])
    for index, line in enumerate(lines):
        entries = [entry for entry in _AUDIT_DELIMITERS.split(line) if entry]
        if index and closing is None and not lines[index - 1].rstrip().endswith(","):
            # A bare list can wrap onto lines containing only qualified names.
            if not entries or not all(name_pattern.fullmatch(entry) for entry in entries):
                break
        names.extend(entries)
        if closing and closing in line:
            break
    return names


def _grade_audit(task: Task, answer_text: str) -> tuple[bool, str]:
    # SynthShop helper and class names embed their module's subject, so the final component is
    # unique across the repository; compare on it so `shop.x`, `module.x` and `x` all count.
    expected = {name.rsplit(".", 1)[-1] for name in task.meta["violations"]}
    actual = {name.removeprefix("shop.").rsplit(".", 1)[-1]
              for name in _audit_entries(answer_text, _AUDIT_NAME)}
    matched = len(actual & expected)
    precision = matched / len(actual) if actual else 0.0
    recall = matched / len(expected) if expected else 0.0
    total = len(actual) + len(expected)
    f1 = 2 * matched / total if total else 0.0
    detail = (f"precision={precision:.3f}, recall={recall:.3f}, F1={f1:.3f}, "
              f"missed={sorted(expected - actual)}, extra={sorted(actual - expected)}")
    return actual == expected, detail


def _grade_localisation(task: Task, answer_text: str) -> tuple[bool, str]:
    missing = sorted(set(task.meta["violations"]))
    names = _audit_entries(answer_text, _DOTTED_NAME)
    extra = []
    seen: set[str] = set()
    # Longer suffixes have fewer possible matches. Match those first when names overlap.
    for name in sorted(names, key=lambda name: (-name.count("."), name)):
        if name in seen or not _DOTTED_NAME.fullmatch(name):
            extra.append(name)
            continue
        seen.add(name)
        match = next((symbol for symbol in missing if symbol == name or symbol.endswith("." + name)), None)
        if match is None:
            extra.append(name)
        else:
            missing.remove(match)
    return not (missing or extra), f"missed={missing}, extra={sorted(extra)}"


def synthdocs_item(name: str) -> bool:
    if name.startswith("key:"):
        try:
            return Address.parse(name).kind == "key"
        except ValueError:
            return False
    return _DOTTED_NAME.fullmatch(name) is not None


def synthdocs_audit_entries(answer_text: str) -> list[str] | None:
    """Read the final T7 list. JSON preserves punctuation in canonical key addresses."""
    markers = list(_AUDIT_MARKER.finditer(answer_text))
    if not markers:
        return None
    marker = markers[-1]
    wrapper = marker[0].lstrip().partition("ANSWER")[0][::-1]
    body = answer_text[marker.end():].lstrip(" \t")
    if body.startswith("["):
        try:
            names, end = json.JSONDecoder().raw_decode(body)
        except (ValueError, RecursionError):
            return None
        trailer = body[end:].partition("\n")[0].strip()
        if trailer not in {"", wrapper} or not all(isinstance(name, str) for name in names):
            return None
        return names
    line = body.partition("\n")[0].strip().removesuffix(wrapper)
    names = [name.strip().strip("`") for name in line.split(",")]
    return names if all(names) else None


def _grade_synthdocs_audit(task: Task, answer_text: str) -> tuple[bool, str]:
    names = synthdocs_audit_entries(answer_text)
    if names is None:
        return False, "Missing or invalid ANSWER list"
    expected = set(task.meta["violations"])
    actual = set(names)
    return (actual == expected and all(map(synthdocs_item, names)),
            f"missed={sorted(expected - actual)}, extra={sorted(actual - expected)}")


def _tail(output: str) -> str:
    return "\n".join(output.strip().splitlines()[-12:])[-1500:]


def grade(task: Task, answer_text: str, workdir: Path, *, isolation: Isolation | None = None,
          cancelled: Event | None = None) -> tuple[bool, str]:
    """Grade a read-only answer or run the appropriate test suite."""
    if task.type in {"T2", "T8"}:
        return _grade_answer(task, answer_text)
    if task.type == "T6":
        return _grade_audit(task, answer_text)
    if task.type == "T7":
        return _grade_synthdocs_audit(task, answer_text)
    if task.type == "R6":
        return _grade_localisation(task, answer_text)
    if task.type == "R4":
        return check_repair(task, workdir, isolation=isolation, cancelled=cancelled)

    hidden = workdir / "tests" / "_hidden"
    if not hidden.resolve().is_relative_to(workdir.resolve()):
        return False, "Hidden test directory must be inside the worktree"
    try:
        hidden.mkdir(parents=True)
    except OSError as exc:
        return False, f"Could not create the hidden test directory: {exc}"

    try:
        for relpath, source in task.hidden_tests.items():
            path = repo_relative(relpath)
            if path is None or any(excluded(part) for part in path.parts):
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
        command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"]
        with test_launch(command, workdir, env, isolation) as (argv, child_env):
            result = run_process(argv, cwd=workdir, env=child_env, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=_TIMEOUT_S,
                                 cancelled=cancelled)
        return result.returncode == 0, _tail(result.stdout) or f"pytest exited {result.returncode}"
    except subprocess.TimeoutExpired as exc:
        output = (exc.stdout or b"").decode("utf-8", errors="replace")
        detail = _tail(f"{output}\npytest timed out after {_TIMEOUT_S} seconds")
        return False, detail
    except OSError as exc:
        return False, f"Could not stage or run tests: {exc}"
    finally:
        rmtree(hidden)
