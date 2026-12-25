"""Track one observable regression in the ordinary edit loop, independently of suite verification."""

import re
from dataclasses import dataclass, field

from ases.core.bash import BashResult


_START = (
    "Pick the smallest input and required output at the real public entry point. Before implementing, "
    "run one named regression test through that path with Bash. Use an existing test or add one if allowed. "
    "Use the same direct, verbose, single-test command from the root each time. Select the test by name. "
    "Keep the input, expectation and command in your scratchpad. "
    "Fix the entire path until this same test passes before expanding scope. Never weaken tests."
)
_MISSING = (
    "No failing behavior example recorded. Exercise the public entry point now with one named test "
    "and verbose output if feasible. If blocked, note why and implement the smallest complete path."
)
BEHAVIOR_OFFER = (
    "Behavior checkpoint. Exercise ONE required input through the real public entry point. "
    "For diagnosis, call Bash now from the root with a direct verbose command selecting one test by name "
    "(e.g. pytest -v path/test_file.py::test_name or go test -v -run '^TestName$' ./pkg). "
    "Use the project's runner and actual names. No pipes. If missing, add one focused regression test "
    "if allowed. Never manufacture a failure. After a failure, fix the path and rerun the identical command. "
    "If infeasible, continue the task. A separate unfiltered full suite pass is still required for done."
)
BEHAVIOR_FOLLOWUP = (
    "Behavior follow-up. No single named result was recorded. If ready to finish with a verified suite, "
    "prioritize done. Otherwise, if feasible, use Bash now from the root to run one public behavior test "
    "by its exact name. Use direct verbose output showing the case name and status, without pipes or quiet "
    "flags. Never manufacture a failure. If it fails, fix the path and rerun the identical command. "
    "A focused pass alone cannot certify done."
)

# Recognize individual runner events, not suite totals or a model's assertion.
# Only an explicitly selected case can become the anchor for subsequent turns.
_RUNNERS = (
    (r"(?:python3? -m )?pytest ", r"^(?P<case>[\w./-]+(?:::\w+)+) (?P<status>PASSED|FAILED)\b", 1),
    (r"go test ", r"^--- (?P<status>PASS|FAIL): (?P<case>\w+) \(", 1),
    (r"cargo test ", r"^test (?P<case>\w+(?:::\w+)*) \.\.\. (?P<status>ok|FAILED)$", 101),
    (r"npm test ", r"^[ \t]*(?P<status>[✓✔✕✗]) (?P<case>\w+)(?: \(\d+ ms\))?$", 1),
)


def _case(command: str, result: BashResult) -> tuple[str, bool] | None:
    """Conservative evidence for guidance only. Never replay a command from this parser."""
    if (result.returncode is None or result.changed or "[...command output truncated...]" in result.text
            or not re.fullmatch(r"""[\w .:/='"\-^$]+""", command)):
        return None
    for runner, pattern, failure_code in _RUNNERS:
        prefix = re.match(runner, command)
        if not prefix:
            continue
        matches = list(re.finditer(pattern, result.text, re.MULTILINE))
        if len(matches) != 1:
            return None
        name, status = matches[0].group("case", "status")
        leaf = name.split("::")[-1]
        if len(name) > 200 or not re.search(rf"(?<!\w){re.escape(leaf)}(?!\w)", command[prefix.end():]):
            return None
        passed = status in {"PASSED", "PASS", "ok", "✓", "✔"}
        if result.returncode == (0 if passed else failure_code):
            return name, passed
    return None


@dataclass
class BehaviorCheck:
    first_run_step: int = 0
    first_failed_step: int = 0
    first_pass_after_failure_step: int = 0
    current_pass_step: int = 0
    _command: str = field(default="", repr=False)
    _case_id: str = field(default="", repr=False)
    _failed: int = 0
    _first_change: int = 0

    def changed(self, step: int) -> None:
        self._first_change = self._first_change or step
        self.current_pass_step = 0

    def observe(self, step: int, command: str, result: BashResult, last_change: int) -> None:
        if self._command and command != self._command:
            return
        event = _case(command, result)
        if event is None:
            if self._command:
                self.current_pass_step = 0
            return
        name, passed = event
        self.first_run_step = self.first_run_step or step
        if not passed and not self._command:
            self._command, self._case_id = command, name
            self.first_failed_step = step
        if name != self._case_id:
            self.current_pass_step = 0
            return
        if not passed:
            self._failed = step
            self.current_pass_step = 0
        elif self._failed < last_change < step:
            self.current_pass_step = step
            self.first_pass_after_failure_step = self.first_pass_after_failure_step or step

    def guidance(self, used: int, last_change: int, *, suite_passed: bool = False) -> str:
        if not self._failed:
            if used == 0:
                return _START
            if suite_passed:
                return ("The full suite passed, but no focused failure was recorded. Check whether it exercised "
                        "the requested input through the public entry point. Add missing coverage if permitted, "
                        "or report the evidence gap. Do not manufacture a failure.")
            # Remind on exploration and first mutation without consuming a
            # dedicated turn or tying the behavior loop to the step limit.
            if used == self._first_change or (used == 8 and not self._first_change):
                return _MISSING
            return ""
        label = f"Focused test {self._case_id.split('::')[-1]}"
        if self.current_pass_step:
            if used == self.current_pass_step:
                return (f"{label} passed at step {used}. Check remaining requirements, then verify "
                        "the full local suite before done.")
            return ""
        if last_change > self._failed:
            if self.first_pass_after_failure_step:
                return f"{label} has no current pass. Rerun the same focused command before the full suite."
            return (f"{label} last failed at step {self._failed}. Rerun the same focused command "
                    "once the path is connected. A suite summary alone does not show this case.")
        return (f"{label} failed at step {self._failed}. Trace the actual result from the public entry "
                "point to the first missing connection. Fix that path before adding other cases.")

    def telemetry(self) -> dict[str, int]:
        return {"first_run_step": self.first_run_step, "first_failed_step": self.first_failed_step,
                "first_pass_after_failure_step": self.first_pass_after_failure_step,
                "current_pass_step": self.current_pass_step}
