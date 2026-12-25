"""Bounded recovery for the evaluation edit loop. Never execute a partial completion."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ases import tokens
from ases.core.bash import BashResult
from ases.core.behavior import BehaviorCheck
from ases.core.edit_history import ReadHistory
from ases.core.protocol import Action
from ases.index.partition import Region

OUTPUT_LIMIT = "The model reply was truncated at the output limit"
TOOL_LIMIT = "The model reply was truncated during a tool call. Use smaller tool arguments"
REASONING_LIMIT = "The model reached the output limit with reasoning only and no action"
_REPLIES = {
    "The reply was prose without an action": "prose",
    OUTPUT_LIMIT: "output_limit",
    OUTPUT_LIMIT + ". Use smaller tool arguments": "output_limit",  # Older executables
    TOOL_LIMIT: "tool_limit",
    REASONING_LIMIT: "reasoning_limit",
    "Malformed or truncated JSON in tool arguments": "tool_json",
    "Tool arguments must be a JSON object": "tool_object",
    "Unknown tool name": "unknown_tool",
    "Board review is disabled for this run": "disabled_review",
    "Invalid chat completion message": "message",
    "Expected a JSON object with an action name": "action_format",
    "Expected a list of tool calls": "tool_format",
    "Expected a tool call with a function and ID": "tool_format",
    "Tool call is missing an ID": "tool_format",
    "Tool call is missing a function": "tool_format",
}


HTTP_ERROR = re.compile(r"The upstream model gateway returned HTTP ([45][0-9]{2})\. Retry the previous action")
REPLY_CODES = frozenset(_REPLIES.values()) | {"gateway", "other"}


TURN_KINDS = ("explore", "edit", "test", "no_action", "other")
TEST_RESULTS = {"before_edit", "unknown", "nonzero", "changed", "unsupported", "no_summary", "passed"}
SUITE_COMMANDS = ("go test ./...", "go test -count=1 ./...", "python -m pytest -q", "python3 -m pytest -q",
                  "pytest -q", "cargo test", "cargo test --workspace", "npm test")
_CD = re.compile(r"""cd[ \t]+(?:--[ \t]+)?(?P<path>'[^'\n]+'|"[^"\n]+"|[^'"&;|\s]+)[ \t]*(?P<op>&&|;|\n)\s*""")
_TEST = re.compile(r"(?:go[ \t]+test|(?:python3?[ \t]+-m[ \t]+)?pytest|npm[ \t]+test|cargo[ \t]+test)\b")
SUITE_GUIDANCE = ("After the last edit run the full local suite directly from the checkout root with Bash "
                  "(go test ./..., python -m pytest -q, cargo test or npm test as applicable). "
                  "No pipes, filters or partial targets. Fix failures and retest. "
                  "Only call done after a verified pass on the current patch.")
_CLOSING_STEPS = 40
_RECHECK_INTERVAL = 8
# Extra repair turns must not push the first checks past their original slots.
_VERIFICATION_SPAN = 200


def _test_command(command: str) -> bool:
    """Recognize attempts for feedback, including commands that cannot certify a pass."""
    prefix = _CD.match(command)
    return bool(_TEST.match(command, prefix.end() if prefix else 0))


def _turn_kind(action: Action) -> str:
    if action.action in {"invalid", "prose"}:
        return "no_action"
    if action.action in {"replace", "create_file", "delegate"}:
        return "edit"
    if action.action in {"read", "read_file", "read_symbol", "list_files", "grep", "expand", "callers",
                         "impact", "list_regions", "ask_region", "consult"}:
        return "explore"
    if action.action == "bash" and isinstance(cmd := action.args.get("command"), str) and _test_command(cmd.strip()):
        return "test"
    return "other"


def _passed_suite(command: str, output: str, workdir: Path | None = None) -> bool | None:
    """Accept only direct, unfiltered runs with a positive runner summary."""
    # A literal cd back to the checkout with && preserves the suite's status.
    # Do not normalize paths through '..', follow shell expansions or trust a subdirectory.
    if prefix := _CD.match(command):
        path = prefix["path"]
        if path.startswith(("'", '"')):
            path = path[1:-1]
        at_root = path in (".", "./") or (workdir is not None and workdir.is_absolute()
                                         and path.rstrip("/") == workdir.as_posix())
        if prefix["op"] != "&&" or not at_root or re.search(r"[$\x60\\*?\[]", path):
            return None
        command = command[prefix.end():]
    command = re.sub(r"[ \t]+2>&1$", "", command)
    go_flags = r"(?:[ \t]+(?:-count(?:=|[ \t]+)1|-race|-v))*"
    if re.fullmatch(r"go[ \t]+test" + go_flags + r"[ \t]+\./\.\.\." + go_flags, command):
        return bool(re.search(r"(?m)^ok[ \t]+\S+[ \t]+(?:\d+(?:\.\d+)?s|\(cached\))[ \t]*$", output)
                    and not re.search(r"(?m)^(?:FAIL\b|--- FAIL:|panic:)", output))
    if re.fullmatch(r"(?:python3?[ \t]+-m[ \t]+)?pytest(?:[ \t]+(?:-[qvx]+|--disable-warnings))*", command):
        return bool(re.search(r"(?m)^[= ]*[1-9]\d* passed\b.*\bin [\d.]+s\b", output)
                    and not re.search(r"\b[1-9]\d* (?:failed|errors?|deselected)\b", output))
    if re.fullmatch(r"cargo[ \t]+test(?:[ \t]+--workspace)?", command):
        return bool(re.search(r"(?m)^test result: ok\. [1-9]\d* passed; 0 failed;", output)
                    and not re.search(r"test result: FAILED|\b[1-9]\d* (?:failed|filtered out)", output))
    if re.fullmatch(r"npm[ \t]+test", command):
        return bool(re.search(r"(?m)^Tests:\s+([1-9]\d*) passed, \1 total\s*$", output)
                    and not re.search(r"(?m)^FAIL\b|\b[1-9]\d* failed\b", output))
    return None


def reply_category(reason: object) -> str:
    if not isinstance(reason, str):
        return "other"
    if HTTP_ERROR.fullmatch(reason):
        return "gateway"
    reason = re.sub(r"\n[1-9][0-9]* additional tool call\(s\) were not run\. Call one function per turn\.$", "", reason)
    return _REPLIES.get(reason, "other")


@dataclass
class VerificationAttempt:
    """A request for a test is not evidence that the test ran."""

    step: int
    phase: int
    bash_only: bool = False
    outcome: str = "not_run"

    @property
    def settled(self) -> bool:
        return self.outcome in TEST_RESULTS and self.outcome != "unsupported"


@dataclass(frozen=True)
class SuiteFailure:
    """A completed full-suite invocation on unchanged files. No output or paths."""

    step: int
    runner: str
    returncode: int

    @property
    def kind(self) -> str:
        if self.returncode < 0:
            return "signal"
        if self.runner == "pytest":
            if self.returncode == 3:
                return "pytest_internal"
            if self.returncode == 1:
                return "test_failure"
        return "nonzero"

    def summary(self) -> str:
        return f"Last confirmed full-suite failure at step {self.step} ({self.runner} exit {self.returncode}, {self.kind})."

    def guidance(self) -> str:
        focus = {
            "signal": "Locate where the process stopped and inspect the last diagnostic before the signal.",
            "pytest_internal": "Trace the first internal error through test setup, collection or execution.",
            "test_failure": "Trace the first failing test, setup or teardown error. Compare expected and actual if relevant.",
            "nonzero": "Locate the first error and distinguish a test failure from a runner problem.",
        }[self.kind]
        return (f"{self.summary()} Diagnose now with one focused action. {focus} "
                "Do not weaken tests. Verify the repair with the full suite before done.")


@dataclass
class EditRecovery:
    """One per attempt. Only an actual length stop can trigger a recovery expert."""

    length_stop: str = ""
    reasoning_cutoffs: int = 0
    reasoning_steps: list[int] = field(default_factory=list)
    reasoning_wait_ms: int = 0
    reasoning_output: int = 0
    metered_cutoffs: int = 0
    recent_limit: int = 0
    focus_on_first: bool = False
    reasoning_relapses: int = 0
    focused: bool = False
    focused_turns: int = 0
    history: ReadHistory | None = None
    behavior: BehaviorCheck | None = None
    after_focus_left: int = 0
    after_focus_turns: int = 0
    after_focus_cutoffs: int = 0
    finish_by: float | None = None
    remaining: int | None = None
    edited: bool = False
    closing_turns: int = 0
    step_limit: int = 0
    steps_left: int = 0
    step_closing_turns: int = 0
    last_change_step: int = 0
    turn_counts: Counter[str] = field(default_factory=Counter)
    last_test_step: int = 0
    last_test_result: str = ""
    last_passed_test_step: int = 0
    verified_test_step: int = 0
    _passed_command: str = field(default="", init=False, repr=False)
    checkpoints: list[VerificationAttempt] = field(default_factory=list)
    _failure: SuiteFailure | None = None
    _guided: set[tuple[str, int]] = field(default_factory=set)
    first_suite_receipt: dict[str, int | str] | None = None
    suite_recoveries: list[dict[str, int | str]] = field(default_factory=list)
    rejected_done: int = 0
    early_finish_step: int = 0
    done_step: int = 0
    repeated_read: bool = False
    extended_output: int = 0
    streak: list[str] = field(default_factory=list)
    cutoffs: int = 0
    total_cutoffs: int = 0
    recovered: int = 0
    expert_requested: bool = False
    last_file: str = ""
    multiple_files: bool = False
    recent_reads: list[str] = field(default_factory=list)

    def prepare(self, now: float, edited: bool, *, used: int, limit: int) -> None:
        """The current turn and the final done call both count toward the step cap."""
        self.edited = edited
        self.step_limit = limit
        self.steps_left = limit - used
        self._schedule_verification(used)
        if self.step_closing:
            self.step_closing_turns += 1
            if self.done_only and self.steps_left > 2 and not self.early_finish_step:
                self.early_finish_step = used + 1
        if self.finish_by is not None and self.finish_by - now <= 900:
            self.remaining = max(0, int(self.finish_by - now))
            self.closing_turns += 1
        if self.focused:
            self.focused_turns += 1

    @property
    def step_closing(self) -> bool:
        return self.finish_by is not None and 0 < self.steps_left <= _CLOSING_STEPS

    @property
    def verify_now(self) -> bool:
        return bool(self.checkpoints and self.checkpoints[-1].step == self.step_limit - self.steps_left + 1)

    def recheck(self) -> Action | None:
        """Reuse only a known passing literal, never arbitrary shell arguments."""
        if (self.verify_now and 0 < self.last_passed_test_step < self.last_change_step
                and self._passed_command in SUITE_COMMANDS):
            return Action("bash", {"command": self._passed_command})
        return None

    def _schedule_verification(self, used: int) -> None:
        phase = self._verification_phase(used)
        if not phase or self.verify_now:
            return
        if self.checkpoints:
            last = self.checkpoints[-1]
            # Give repairs a normal turn between offers, unless only test + done remain.
            if last.step == used and self.steps_left > 2:
                return
            # A late partial-check trigger lasts one turn. Keep its pending retry
            # in that phase, never return to an earlier phase.
            phase = max(phase, last.phase)
            if phase == last.phase:
                previous = (self.checkpoints[-2].step if len(self.checkpoints) >= 2
                            and self.checkpoints[-2].phase == phase else 0)
                if last.step > self.last_change_step:
                    # Only attempts on this revision can exhaust its retry.
                    if last.settled or previous > self.last_change_step:
                        return
                elif (self.steps_left > 2 and (last.settled or previous)
                      and used + 1 - last.step < _RECHECK_INTERVAL):
                    # Coalesce adjacent edits. Anchor the delay to the check,
                    # never the latest edit, and preserve the last test slot.
                    return
        self.checkpoints.append(VerificationAttempt(used + 1, phase))

    def _verification_phase(self, used: int) -> int:
        """Use ordinary step slots and always leave room for done."""
        if (self.finish_by is None or self.step_limit <= _CLOSING_STEPS or self.steps_left < 2
                or not self.edited or not self.last_change_step or self.verified):
            return 0
        if self.last_test_step == self.last_change_step:
            # A suite writing to the checkout cannot trigger its own rerun.
            return 0
        span = min(self.step_limit, _VERIFICATION_SPAN)
        if self.last_test_step > self.last_change_step:
            # Leave the model free to fix a known failure. A zero-status partial
            # check is different: it gives us no evidence about the full suite.
            if self.last_test_result not in {"passed", "unsupported"}:
                return 0
            if self.last_test_result == "unsupported" and used >= span - 10 and self.last_test_step == used:
                return 3
        # At 50% and 80% of the verification span, skip missed phases rather than
        # spending several turns in a row when the first edit arrives late.
        if used * 5 >= span * 4:
            return 2
        return 1 if used * 2 >= span else 0

    @property
    def closing(self) -> bool:
        return self.step_closing or self.remaining is not None

    @property
    def verified(self) -> bool:
        return self.verified_test_step > self.last_change_step > 0

    @property
    def done_only(self) -> bool:
        return self.step_closing and self.edited and self.verified and self.steps_left <= 10

    def check_completion(self) -> tuple[bool, str]:
        if not self.edited:
            return False, "No files have changed."
        if self.verified:
            return True, ""
        if self.closing and self._failure:
            return False, self._failure.summary()
        if self.last_test_step > self.last_change_step and self.last_test_result != "passed":
            return False, f"Last local check at step {self.last_test_step}: {self.last_test_result}."
        if self.closing and self.last_passed_test_step:
            return False, f"The suite pass at step {self.last_passed_test_step} is no longer valid for the current patch."
        return False, "No valid passing test record for the current patch."

    def _observe_suite(self, step: int, cmd: str, result: BashResult, workdir: Path | None) -> None:
        # The gate records the latest *attempt*, even for subsets. Keep a separate
        # receipt for diagnosis using exactly the gate's command-scope predicate.
        if (self.finish_by is None or not 0 < self.last_change_step < step
                or result.changed or result.returncode is None
                or _passed_suite(cmd, "", workdir) is None):
            return
        if self.first_suite_receipt is None:
            self.first_suite_receipt = {"step": step, "change_step": self.last_change_step,
                                        "outcome": self.last_test_result, "returncode": result.returncode}
        if self.last_test_result == "passed":
            self._failure = None
        elif result.returncode:
            program = _CD.sub("", cmd, count=1).split()[0]
            runner = "pytest" if program in ("python", "python3") else program
            self._failure = SuiteFailure(step, runner, result.returncode)

    def _pending_diagnosis(self) -> SuiteFailure | None:
        failure = self._failure
        if (failure and self.closing and self.edited and not self.verified and not self.verify_now
                and self.steps_left > 2 and (failure.runner, failure.returncode) not in self._guided):
            return failure
        return None

    def observe_bash(self, step: int, command: object, result: BashResult, *, workdir: Path | None = None) -> None:
        cmd = command.strip() if isinstance(command, str) else ""
        if _test_command(cmd):
            if self.behavior is not None:
                self.behavior.observe(step, cmd, result, self.last_change_step)
            self.last_test_step = step
            if result.returncode is None:
                self.last_test_result = "unknown"
            elif result.returncode:
                self.last_test_result = "nonzero"
            elif result.changed:
                self.last_test_result = "changed"
            elif not self.last_change_step:
                self.last_test_result = "before_edit"
            elif (passed := _passed_suite(cmd, result.text, workdir)) is None:
                self.last_test_result = "unsupported"
            elif not passed:
                self.last_test_result = "no_summary"
            else:
                self.last_test_result = "passed"
            if self.verify_now and self.checkpoints[-1].step == step:
                self.checkpoints[-1].outcome = self.last_test_result
            self._observe_suite(step, cmd, result, workdir)
            if self.last_test_result == "passed":
                self._passed_command = cmd if cmd in SUITE_COMMANDS else ""
                self.last_passed_test_step = self.verified_test_step = step
                return
        elif result.returncode == 0 and not result.changed and re.fullmatch(
                r"git (?:status(?: --short)?|diff(?: --check| --stat)?)", cmd):
            return
        # An unrecognised shell pipeline could mask a later failing test.
        self.verified_test_step = 0

    def changed(self, step: int) -> None:
        self.last_change_step = step
        self._failure = None
        self._guided.clear()
        if self.behavior is not None:
            self.behavior.changed(step)
        self.verified_test_step = 0
        self.recent_reads.clear()
        self.repeated_read = False

    def read(self, path: str, address: str) -> None:
        if self.last_file and self.last_file != path:
            self.multiple_files = True
        self.last_file = path
        self.repeated_read = self.finish_by is not None and len(address) <= 160 and address in self.recent_reads
        self.recent_reads = [*self.recent_reads[-5:], address[:160]]

    def record(self, action: Action) -> None:
        # Only a returned main turn consumes the offer. Prompt fitting can
        # repeat, and automatic suite reruns never call record().
        if failure := self._pending_diagnosis():
            self._guided.add((failure.runner, failure.returncode))
            self.suite_recoveries.append({
                "step": self.step_limit - self.steps_left + 1, "change_step": self.last_change_step,
                "suite_step": failure.step, "runner": failure.runner, "returncode": failure.returncode,
                "kind": failure.kind, "action": "done" if action.action == "done" else _turn_kind(action),
            })
        self.repeated_read = False
        if self.verify_now and action.action == "invalid":
            check = self.checkpoints[-1]
            if check.outcome == "not_run":
                check.outcome = self.length_stop or reply_category(action.args.get("error"))
        if self.finish_by is not None:
            self.turn_counts[_turn_kind(action)] += 1
        if self.after_focus_left:
            self.after_focus_left -= 1
            self.after_focus_turns += 1
            if self.length_stop == "reasoning_limit":
                self.after_focus_cutoffs += 1
                self.after_focus_left = 0
        if self.length_stop:
            self.total_cutoffs += 1
            self.cutoffs += 1
            if self.length_stop == "reasoning_limit":
                self.reasoning_cutoffs += 1
                if self.history is not None and len(self.reasoning_steps) < 16:
                    self.reasoning_steps.append(self.turn_counts.total())
                # One usable action clears the failure streak, but does not
                # necessarily mean it is safe to restore the full history.
                if self.recent_limit and self.cutoffs == 1:
                    self.reasoning_relapses += 1
                self.focused = self.focus_on_first or self.recent_limit > 0
                if self.focused and self.history is not None:
                    self.history.cutoff()
                self.recent_limit = 8
            self.streak.append(self.length_stop)
            self.length_stop = ""
        elif action.action == "invalid":
            code = reply_category(action.args.get("error"))
            self.streak.append("other" if code in ("output_limit", "reasoning_limit", "tool_limit") else code)
        elif action.action == "prose":
            self.streak.append("prose")
        else:
            if self.cutoffs:
                self.recovered += 1
            self.cutoffs = 0
            self.streak.clear()
            if self.recent_limit:
                self.recent_limit -= 1
                if not self.recent_limit:
                    if self.focused:
                        self.after_focus_left = 8
                    self.focused = False

    @property
    def compact(self) -> bool:
        return self.focused or self.cutoffs >= 2 or "reasoning_limit" in self.streak

    def instruction(self) -> str:
        budget = (f"{self.steps_left} of {self.step_limit} steps left including this turn and done. "
                  if self.step_closing else "")
        if self.verify_now:
            partial = (self.last_test_step > self.last_change_step and self.last_test_result == "unsupported")
            reason = ("The last command did not verify the full suite, even with exit code 0. "
                      if partial else "The current patch has no verified test pass. ")
            if (len(self.checkpoints) > 1 and self.checkpoints[-2].phase == self.checkpoints[-1].phase
                    and not self.checkpoints[-2].settled):
                reason = ("Retry: no full-suite command ran at the last checkpoint. "
                          "Return only one Bash tool call with a literal command from the enum. No scratchpad. ")
            return (budget + "Verification checkpoint. " + reason
                    + "Call Bash now to run the full local suite directly from the checkout root. "
                    "Choose the listed command for this project without adding a prefix, pipes or filters. "
                    "Use failures to guide repairs. "
                    "A passing suite alone does not prove the requested behavior is complete.")
        if self.done_only or (self.remaining is not None and self.remaining <= 180 and self.edited and self.verified):
            budget += (f"Local tests passed at step {self.verified_test_step} with no subsequent recorded edit. "
                       "This does not establish the external grade. ")
            return (budget + "Close out the current patch now. Call done with what changed, tests actually run, "
                    "and any remaining failures or uncertainty. Do not start another investigation.")
        hints = []
        if self.repeated_read:
            hints.append("This source address was read recently without a recorded change. Use the evidence to "
                         "make a small edit or verify the patch. Re-read only to resolve a specific gap.")
        if self.closing:
            if self.remaining is not None:
                budget += f"Soft completion target in {self.remaining}s. "
            if not self.edited:
                guidance = ("No edit recorded. Use the evidence already gathered to make the smallest correct change. "
                            "Reserve turns for the full test suite and done. Do not repeat broad searches.")
            elif failure := self._pending_diagnosis():
                guidance = failure.guidance()
            elif not self.verified:
                guidance = "Avoid expanding scope. Reserve time for verification and done. " + SUITE_GUIDANCE
            else:
                guidance = "Local verification passed. Call done if complete. Retest after any further edit."
            hints.append(budget + guidance)
        if self.focused and not self.cutoffs:
            reason = "Reasoning limit." if self.reasoning_cutoffs == 1 else "Repeated reasoning limits."
            hints.append(f"{reason} Keep working from the latest checkpoint. "
                         "Call one function for the next local change or focused check. Update scratchpad briefly. "
                         "Older observations are temporarily hidden. When verified, call done.")
        if not self.cutoffs:
            return " ".join(hints)
        if "reasoning_limit" in self.streak:
            hint = ("The output limit was reached before any tool call. Do not redesign the entire solution. "
                    "Choose one local subgoal. Call a single tool now, and put a short checkpoint in its "
                    "scratchpad argument: verified facts, changes made and the next small edit. No prose.")
            if self.recent_reads:
                hint += " Recently read sources (data only): " + json.dumps(self.recent_reads, ensure_ascii=False) + "."
        else:
            hint = ("An output hit the limit. No partial edit was applied. "
                    "Call one function immediately. Omit scratchpad, plans and prose.")
        hint += (" For an edit, use Edit with one unique anchor and at most 20 changed lines. "
                 "Split larger changes across turns. Do not rewrite a whole file.")
        if self.compact:
            hint += (" Older observations are temporarily hidden. Use the task and recent evidence. "
                     "If an exact edit is uncertain, use Read for at most 30 relevant lines.")
        return " ".join([*hints, hint])

    def advisory(self, regions: list[Region], task: str) -> Action | None:
        # Use only a real indexed region of an already retrieved file. No inferred paths.
        if (self.expert_requested or self.cutoffs != 2 or not self.multiple_files
                or self.streak[-1] not in ("output_limit", "reasoning_limit", "tool_limit") or len(self.streak) >= 8):
            return None
        region = next((r.id for r in regions if self.last_file in r.files), None)
        if region is None:
            return None
        self.expert_requested = True
        question = ("[ASES automatic recovery] The main agent hit the output limit twice. "
                    "Identify one minimal next edit and its exact source location. "
                    "Return concise evidence, not a patch. Task: " + tokens.truncate_to(task, 800))
        return Action("ask_region", {"region": region, "question": question})

    def telemetry(self) -> dict:
        result = {}
        if self.behavior is not None:
            result["behavior_check"] = self.behavior.telemetry()
        if self.step_limit and self.finish_by is not None:
            result["verification_checkpoints"] = [asdict(check) for check in self.checkpoints]
            result["rejected_done"] = self.rejected_done
            if self.first_suite_receipt:
                result["first_suite_receipt"] = self.first_suite_receipt.copy()
            if self.suite_recoveries:
                result["suite_recoveries"] = [item.copy() for item in self.suite_recoveries]
            result.update({f"turns_{kind}": self.turn_counts[kind] for kind in TURN_KINDS})
            if self.last_test_step:
                result.update(last_test_step=self.last_test_step, last_test_result=self.last_test_result)
            result.update(step_limit=self.step_limit, step_closing_turns=self.step_closing_turns,
                          last_change_step=self.last_change_step, last_passed_test_step=self.last_passed_test_step,
                          verified_test_step=self.verified_test_step,
                          early_finish_step=self.early_finish_step, done_step=self.done_step)
        if self.total_cutoffs:
            result.update(output_cutoffs=self.total_cutoffs, resumed_after_cutoff=self.recovered,
                          recovery_expert=int(self.expert_requested))
        if self.reasoning_cutoffs:
            if self.history is not None:
                result.update(self.history.telemetry(), after_focus_turns=self.after_focus_turns,
                              after_focus_cutoffs=self.after_focus_cutoffs)
            result.update(reasoning_cutoffs=self.reasoning_cutoffs, extended_output=self.extended_output,
                          focus_after=1 if self.focus_on_first else 2, reasoning_relapses=self.reasoning_relapses,
                          reasoning_wait_ms=self.reasoning_wait_ms, focused_turns=self.focused_turns)
            if self.metered_cutoffs == self.reasoning_cutoffs:
                result["reasoning_output_tokens"] = self.reasoning_output
        if self.closing_turns:
            result["closing_turns"] = self.closing_turns
        if self.streak:
            result["unusable_tail"] = self.streak[-8:]
        return result
