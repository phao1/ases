"""Hermetic receipts for the public behavior check in the standard edit loop."""

import pytest

from ases.core.bash import BashResult
from ases.core.behavior import BehaviorCheck
from ases.core.edit_recovery import EditRecovery


@pytest.mark.parametrize("command, failed, passed, code", [
    ("go test -v -run '^TestAmount$' .", "--- FAIL: TestAmount (0.01s)", "--- PASS: TestAmount (0.01s)", 1),
    ("pytest -v test_api.py::test_amount", "test_api.py::test_amount FAILED", "test_api.py::test_amount PASSED", 1),
    ("cargo test api::amount", "test api::amount ... FAILED", "test api::amount ... ok", 101),
    ("npm test -- -t amount --verbose", "  ✕ amount (1 ms)", "  ✓ amount (1 ms)", 1),
])
def test_same_case_must_fail_then_pass_after_an_edit(command, failed, passed, code):
    check = BehaviorCheck()
    state = EditRecovery(behavior=check)
    red = BashResult(failed, returncode=code)
    green = BashResult(passed, returncode=0)
    state.observe_bash(1, command, green)
    assert check.first_run_step == 1 and not check.current_pass_step
    state.observe_bash(2, command, red)
    state.observe_bash(3, command, green)
    assert check.first_failed_step == 2 and check.current_pass_step == 0
    state.changed(4)
    state.observe_bash(5, command + " -v", green)
    assert not check.current_pass_step
    state.observe_bash(6, command, green)
    assert check.current_pass_step == check.first_pass_after_failure_step == 6
    assert not state.verified
    state.changed(7)
    assert check.current_pass_step == 0 and "Rerun" in check.guidance(7, 7)
    state.observe_bash(8, command, red)
    state.changed(9)
    state.observe_bash(10, command, green)
    assert check.current_pass_step == 10 and check.first_pass_after_failure_step == 6
    assert all(type(value) is int for value in check.telemetry().values())


@pytest.mark.parametrize("command, result", [
    ("go test -v ./...", BashResult("--- FAIL: TestAmount (0s)", returncode=1)),
    ("go test -v -run TestAmount | tail", BashResult("--- FAIL: TestAmount (0s)", returncode=1)),
    ("go test -v -run TestAmount", BashResult("--- FAIL: TestAmount (0s)")),
    ("go test -v -run TestAmount", BashResult("--- FAIL: TestAmount (0s)", returncode=124)),
    ("go test -v -run TestAmount", BashResult("--- FAIL: TestAmount (0s)", returncode=0)),
    ("go test -v -run TestAmount", BashResult("--- FAIL: TestAmount (0s)", frozenset({"generated"}), 1)),
    ("go test -v -run TestAmount", BashResult("--- FAIL: TestAmount (0s)\n--- PASS: TestOther (0s)", returncode=1)),
    ("go test -v -run TestAmount", BashResult("build failed", returncode=1)),
    ("go test -v -run TestAmount", BashResult("--- FAIL: TestAmount (0s)\n[...command output truncated...]", returncode=1)),
    ("go test -v -run TestAmount2", BashResult("--- FAIL: TestAmount (0s)", returncode=1)),
])
@pytest.mark.parametrize("edited", [False, True])
def test_ambiguous_results_do_not_anchor_behavior(command, result, edited):
    state = EditRecovery(behavior=BehaviorCheck())
    if edited:
        state.changed(1)
    state.observe_bash(2 if edited else 1, command, result)
    assert not state.verified
    assert not any(state.telemetry()["behavior_check"].values())


def test_another_case_or_full_suite_cannot_supply_missing_focused_receipt():
    check = BehaviorCheck()
    state = EditRecovery(behavior=check)
    command = "pytest -v -k test_amount"
    state.observe_bash(1, command, BashResult("a.py::test_amount FAILED", returncode=1))
    state.changed(2)
    state.observe_bash(3, command, BashResult("b.py::test_amount PASSED", returncode=0))
    state.observe_bash(4, "pytest -q", BashResult("5 passed in 0.01s", returncode=0))
    assert check.first_failed_step == 1 and check.current_pass_step == 0
    assert state.verified and state.verified_test_step == 4
    assert "behavior_check" not in EditRecovery().telemetry()
