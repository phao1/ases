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
@pytest.mark.parametrize("offered", [False, True])
def test_ambiguous_results_do_not_anchor_behavior(command, result, offered):
    state = EditRecovery(behavior=BehaviorCheck())
    if offered:
        state.changed(1)
        state.prepare(0, True, used=1, limit=400)
        assert state.behavior_now
    state.observe_bash(2 if offered else 1, command, result)
    state.prepare(0, offered, used=2 if offered else 1, limit=400)
    # A test attempt can earn the adjacent prompt, never a pass or a case.
    assert state.behavior_now is offered
    assert state.behavior_followup_step == (3 if offered else 0)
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


@pytest.mark.parametrize("used,now", [(360, 0), (399, 0), (20, 3600)])
def test_first_edit_during_step_or_time_closing_never_competes_with_finish(used, now):
    state = EditRecovery(behavior=BehaviorCheck(), finish_by=4500)
    state.changed(used)
    state.prepare(now, True, used=used, limit=400)
    assert state.closing and not state.behavior_now
    assert state.telemetry()["behavior_offer_step"] == 0


def test_behavior_offer_requires_a_real_change_and_a_free_turn():
    state = EditRecovery(behavior=BehaviorCheck(), finish_by=4500)
    state.prepare(0, True, used=1, limit=400)  # A no-op edit has no change receipt.
    assert not state.behavior_now
    state.changed(2)
    state.cutoffs = 1
    state.prepare(0, True, used=2, limit=400)
    assert not state.behavior_now
    state.cutoffs = 0
    state.prepare(0, True, used=3, limit=400)
    assert state.behavior_now
    state.prepare(0, True, used=4, limit=400)
    assert not state.behavior_now and state.behavior_offer_step == 4

    other = EditRecovery()
    other.changed(1)
    other.prepare(0, True, used=1, limit=400)
    assert not other.behavior_now and "behavior_offer_step" not in other.telemetry()


def test_first_single_case_pass_or_existing_failure_needs_no_offer():
    for status, code in (("PASSED", 0), ("FAILED", 1)):
        state = EditRecovery(behavior=BehaviorCheck(), finish_by=4500)
        result = BashResult(f"test_api.py::test_amount {status}", returncode=code)
        state.observe_bash(1, "pytest -v test_api.py::test_amount", result)
        state.changed(2)
        state.prepare(0, True, used=2, limit=400)
        assert not state.behavior_now and not state.verified


@pytest.mark.parametrize("status,code", [("PASSED", 0), ("FAILED", 1)])
def test_single_case_on_offer_ends_scheduling_for_either_outcome(status, code):
    state = EditRecovery(behavior=BehaviorCheck())
    state.changed(1)
    state.prepare(0, True, used=1, limit=400)
    result = BashResult(f"test_api.py::test_amount {status}", returncode=code)
    state.observe_bash(2, "pytest -v test_api.py::test_amount", result)
    state.prepare(0, True, used=2, limit=400)
    assert state.behavior.first_run_step == state.behavior_offer_step == 2
    assert not state.behavior_now and not state.behavior_followup_step
    assert not state.verified and not state.behavior.current_pass_step


def test_behavior_followup_is_adjacent_and_cannot_renew_on_more_changes():
    state = EditRecovery(behavior=BehaviorCheck())
    for used in range(1, 6):
        state.changed(used)
        for _ in range(2):  # Rebuilding the same request cannot advance the schedule.
            state.prepare(0, True, used=used, limit=400)
            assert state.behavior_now == (used <= 2)
    assert (state.behavior_offer_step, state.behavior_followup_step) == (2, 3)
    assert not any(state.behavior.telemetry().values())


@pytest.mark.parametrize("offer,now", [(100, 0), (2, 3600)], ids=["suite", "closing"])
def test_higher_priority_turn_expires_behavior_followup(offer, now):
    state = EditRecovery(behavior=BehaviorCheck(), finish_by=4500)
    state.changed(offer - 1)
    state.prepare(0, True, used=offer - 1, limit=400)
    assert state.behavior_offer_step == offer
    state.changed(offer)
    state.prepare(now, True, used=offer, limit=400)
    assert state.verify_now or state.closing
    assert not state.behavior_now
    state.prepare(now, True, used=offer + 1, limit=400)
    assert not state.behavior_now and not state.behavior_followup_step
