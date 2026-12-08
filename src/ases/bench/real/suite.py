"""Run and compare real-repository unittest suites."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from ases import platform
from ases.agents.isolation import WORK, Isolation, test_launch
from ases.platform import rmtree, run_process

from ..schema import Task
from . import TEST_DIR, Profile, copy_tree, profile_for, verified_source

TIMEOUT_S = 60
_RESULT = re.compile(r"^-{70}\nRan (\d+) tests? in [^\n]+\n\n(OK|FAILED)(?: \(([^\n]*)\))?$",
                     re.MULTILINE)
_FAILURE = re.compile(r"^={70}\n(?:FAIL|ERROR): ([^\n]+)\n(?:(?!^={70}$)[^\n]*\n)*?^-{70}\n",
                      re.MULTILINE)
_TEST_ID = re.compile(r"^\S+ \(([\w.]+)\)(.*)$")
_FRAME = re.compile(r'^([ \t]*)File "([^"]+)", line \d+')
_ADDRESS = re.compile(r"(?<= at )0x[0-9a-fA-F]+(?=>)")


@dataclass(frozen=True)
class SuiteResult:
    failures: dict[str, list[str]]
    problem: str = ""

    def regressions(self, baseline: Collection[str]) -> dict[str, list[str]]:
        return {test: lines for test, lines in self.failures.items() if test not in baseline}


def _failure_lines(text: str, package_path: re.Pattern[str]) -> list[str]:
    lines = []
    skipped_indent = None
    for line in text.splitlines():
        indent = len(line) - len(line.lstrip(" \t"))
        if skipped_indent is not None and indent > skipped_indent:
            continue
        skipped_indent = None
        frame = _FRAME.match(line)
        if frame:
            path = frame[2].replace("\\", "/") if platform.WINDOWS else frame[2]
            if not path.startswith(f"{TEST_DIR}/"):
                skipped_indent = indent
                continue
            line = line[:frame.start(2)] + path + line[frame.end(2):]
        if line.strip() and not line.startswith("Traceback (most recent call last):"):
            lines.append(package_path.sub("[package path]", line.rstrip()))
    return lines[:6]


def parse_suite(output: str, returncode: int, workdir: Path, package: str) -> SuiteResult:
    """Read test ids (including subtest labels) and keep only diagnostic text safe for prompts."""
    root = workdir.resolve()
    output = output.replace(f"{root}{os.sep}", "")
    if platform.WINDOWS:
        output = output.replace(f"{root.as_posix()}/", "")
    output = _ADDRESS.sub("[address]", output)
    path_chars = r"""[^\s"'<>:,()\[\]]"""
    package_path = re.compile(
        rf"(?:{path_chars}*[/\\])?\b{re.escape(package)}[/\\]{path_chars}*(?::\d+(?::\d+)?)?"
    )
    summaries = list(_RESULT.finditer(output))
    if summaries:
        summary = summaries[-1]
        sections = list(_FAILURE.finditer(output, 0, summary.start()))
        count = sum(map(int, re.findall(r"(?:failures|errors)=(\d+)", summary[3] or "")))
        if int(summary[1]) > 0 and count == len(sections) and (
            (summary[2] == "OK" and returncode == 0 and count == 0)
            or (summary[2] == "FAILED" and returncode == 1 and count > 0)
        ):
            failures = {}
            ends = [section.start() for section in sections[1:]] + [summary.start()]
            for section, end in zip(sections, ends):
                description = section[1]
                match = _TEST_ID.fullmatch(description)
                test_id = match[1] + match[2] if match else description
                failures[package_path.sub("[package path]", test_id)] = _failure_lines(
                    output[section.end():end], package_path)
            return SuiteResult(failures)

    tail = "\n".join(_failure_lines(output[-1200:], package_path))
    return SuiteResult({}, f"Suite did not produce a complete unittest result (exit {returncode}).\n{tail}")


def run_suite(workdir: Path, profile: Profile, *, bytecode_prefix: str | None = None,
              isolation: Isolation | None = None, cancelled: Event | None = None) -> SuiteResult:
    env = {"PATH": os.defpath, "PYTHONPATH": ".", "PYTHONHASHSEED": "0",
           "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
    if bytecode_prefix is not None:
        env["PYTHONPYCACHEPREFIX"] = bytecode_prefix
    try:
        with test_launch([sys.executable, *profile.test_args], workdir, env, isolation) as (argv, child_env):
            proc = run_process(argv, cwd=workdir, env=child_env, timeout=TIMEOUT_S, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", cancelled=cancelled)
    except subprocess.TimeoutExpired:
        return SuiteResult({}, f"Suite timed out after {TIMEOUT_S} seconds.")
    root = WORK if isolation is not None and isolation.bwrap else workdir
    return parse_suite(proc.stdout, proc.returncode, root, profile.name)


def failure_report(failures: dict[str, list[str]]) -> str:
    report = "Failing tests"
    included = []
    remaining = 3000 - len(report)
    for test in sorted(failures)[:20]:
        heading = f"\n- {test}"
        if len(heading) > remaining:
            break
        remaining -= len(heading)
        included.append((heading, failures[test]))
    for index, (heading, lines) in enumerate(included):
        report += heading
        quota = remaining // (len(included) - index)
        details = "".join(f"\n{line}" for line in lines[:6])[:quota].rstrip()
        report += details
        remaining -= len(details)
    return report


def check_repair(task: Task, workdir: Path, *, isolation: Isolation | None = None,
                 cancelled: Event | None = None) -> tuple[bool, str]:
    if not task.repo or task.repo.get("kind") != "real":
        return False, "R4 requires a real repository."
    try:
        pristine = verified_source(task.repo)
        tests = workdir / TEST_DIR
        if tests.is_symlink() or tests.is_file():
            tests.unlink()
        elif tests.exists():
            rmtree(tests)
        copy_tree(pristine / TEST_DIR, tests)
        # The agent may have left bytecode that predates a same-length source edit.
        with TemporaryDirectory(prefix="ases-bytecode-") as cache:
            result = run_suite(workdir, profile_for(task.repo["name"]), bytecode_prefix=cache, isolation=isolation,
                               cancelled=cancelled)
    except (OSError, ValueError) as exc:
        return False, f"Could not restore or run the pristine test suite: {exc}"
    if result.problem:
        return False, result.problem
    regressions = result.regressions(task.meta["baseline_failures"])
    if regressions:
        return False, failure_report(regressions)
    return True, f"No new test failures (baseline failures observed: {len(result.failures)})."
