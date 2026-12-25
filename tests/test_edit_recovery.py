"""Time and step boundaries for the standard edit loop's suite checkpoints."""

import pytest

from ases.core.bash import BashResult
from ases.core.edit_recovery import EditRecovery
from ases.core.protocol import Action

SUITE = "python -m pytest -q"
PASS = BashResult("1 passed in 0.01s", returncode=0)
FAIL = BashResult("1 failed in 0.01s", returncode=1)


def test_clock_cannot_advance_phase_or_skip_recheck_interval():
    state = EditRecovery(finish_by=4500)
    state.changed(89)
    state.prepare(3500, True, used=100, limit=400)
    state.observe_bash(101, SUITE, BashResult("missing exit status"))
    assert state.checkpoints[-1].outcome == "unknown"
    state.changed(105)
    for step in (107, 108):
        state.prepare(3600, True, used=step - 1, limit=400)
        assert state.closing and not state.verify_now
        assert "early_verification" not in state.telemetry()
    state.prepare(3610, True, used=108, limit=400)
    assert [(c.step, c.phase) for c in state.checkpoints] == [(101, 1), (109, 1)]
    assert "early_verification" not in state.telemetry()
    assert not state.check_completion()[0]


def test_early_pass_expires_after_edit_and_only_the_new_suite_can_certify_done():
    state = EditRecovery(finish_by=4500)
    state.changed(89)
    state.prepare(3599.99, True, used=97, limit=400)
    assert not state.closing and not state.verify_now
    state.prepare(3600, True, used=98, limit=400)
    assert state.closing and not state.verify_now
    state.prepare(3610, True, used=100, limit=400)
    assert state.verify_now
    state.observe_bash(101, SUITE, PASS)
    assert state.verified
    state.changed(103)
    assert not state.check_completion()[0]
    state.prepare(3650, True, used=107, limit=400)
    assert not state.verify_now
    state.prepare(3660, True, used=108, limit=400)
    assert state.recheck() == Action("bash", {"command": SUITE})
    state.observe_bash(109, SUITE, PASS)
    assert state.verified_test_step == 109 and state.check_completion()[0]
    assert state.telemetry()["first_suite_receipt"]["step"] == 101


def test_clock_preserves_both_step_phases_and_retry_limits():
    state = EditRecovery(finish_by=4500)
    state.changed(89)
    for used in range(98, 168):
        state.prepare(3600, True, used=used, limit=400)
        if state.verify_now:
            state.prepare(3600, True, used=used, limit=400)
            state.record(Action("invalid", {"error": "Unknown tool name"}))
    assert [(c.step, c.phase) for c in state.checkpoints] == [(101, 1), (103, 1), (161, 2), (163, 2)]
    assert not state.check_completion()[0]


def test_pending_phase_one_retry_does_not_get_a_fresh_retry_on_clock_transition():
    state = EditRecovery(finish_by=4500)
    state.changed(89)
    for used in range(100, 112):
        state.prepare(3500 if used == 100 else 3600, True, used=used, limit=400)
        if state.verify_now:
            state.record(Action("invalid", {"error": "Unknown tool name"}))
    assert [c.step for c in state.checkpoints] == [101, 103]
    assert not state.check_completion()[0]


@pytest.mark.parametrize("result", [PASS, FAIL])
@pytest.mark.parametrize("step", [101, 161])
def test_clock_does_not_repeat_a_settled_suite_on_unchanged_files(step, result):
    state = EditRecovery(finish_by=4500)
    state.changed(step - 1)
    state.prepare(3500, True, used=step - 1, limit=400)
    state.observe_bash(step, SUITE, result)
    for used in range(step + 6, step + 20):
        state.prepare(3600, True, used=used, limit=400)
        assert not state.verify_now
    assert "early_verification" not in state.telemetry()
    assert state.verified == (result.returncode == 0)


def test_wall_clock_keeps_suite_eligibility_and_the_final_done_slot():
    state = EditRecovery(finish_by=4500)
    state.prepare(3600, False, used=90, limit=400)
    assert not state.verify_now
    state.changed(91)
    state.prepare(3610, True, used=91, limit=400)
    assert not state.verify_now
    state.observe_bash(92, SUITE, FAIL)
    state.prepare(3700, True, used=110, limit=400)
    assert not state.verify_now and not state.check_completion()[0]
    state.changed(399)
    state.prepare(4501, True, used=399, limit=400)
    assert not state.verify_now and not state.done_only and not state.check_completion()[0]


TIMEOUT = BashResult("untrusted output", timed_out=True)


@pytest.mark.parametrize("cmd, result", [
    ("pytest tests/unit", TIMEOUT), ("pytest -q | tail", TIMEOUT), ("cd sub && pytest -q", TIMEOUT),
    ("python helper.py", TIMEOUT), ("X=1 pytest -q", TIMEOUT), ("pytest -q -k one", TIMEOUT),
    (SUITE, BashResult("Bash timed out after 600 seconds (exit code -9). 超时")),
    (SUITE, BashResult("Bash timed out after 600 seconds", returncode=124)),
    (SUITE, BashResult("SIGTERM", returncode=-15)), (SUITE, BashResult("aborted", returncode=-6)),
    (SUITE, BashResult("internal error", returncode=3)), (SUITE, FAIL), (SUITE, PASS),
    (SUITE, BashResult("no summary", returncode=0)),
    (SUITE, BashResult("changed", frozenset({"generated"}), timed_out=True)),
])
def test_only_executor_timeout_of_an_unchanged_full_suite_can_trigger(cmd, result):
    state = EditRecovery(finish_by=4500)
    state.changed(1)
    state.observe_bash(2, cmd, result)
    state.prepare(3600, True, used=2, limit=400)
    assert not state.timeout_guidance() and "Diagnose" not in state.instruction()
    assert state.check_completion()[0] == (result is PASS)
    state.record(Action("read", {}))
    assert "suite_timeout_steps" not in state.telemetry()
    assert "suite_recoveries" not in state.telemetry()


def test_timeout_survives_subset_and_refitting_and_is_consumed_once_per_runner_on_this_patch():
    state = EditRecovery(finish_by=4500)
    state.changed(1)
    state.observe_bash(2, "cd . && pytest -q 2>&1", TIMEOUT)
    state.observe_bash(3, "pytest tests/unit", PASS)
    state.observe_bash(4, "python helper.py", PASS)
    state.prepare(3500, True, used=4, limit=400)
    assert not state.closing and not state.verify_now
    assert state.last_test_result == "unsupported" and not state.check_completion()[0]
    for _ in range(2):
        assert "full pytest suite at step 2" in state.timeout_guidance()
        assert "untrusted" not in state.timeout_guidance()
    state.record(Action("read", {}))
    state.observe_bash(6, SUITE, TIMEOUT)
    state.prepare(3600, True, used=6, limit=400)
    assert not state.timeout_guidance() and not state.check_completion()[0]
    state.record(Action("read", {}))
    state.changed(8)
    state.observe_bash(9, SUITE, TIMEOUT)
    state.prepare(3610, True, used=9, limit=400)
    assert "step 9" in state.timeout_guidance()
    state.record(Action("read", {}))
    assert "untrusted" not in str(state.telemetry())
    assert [e["step"] for e in state.telemetry()["suite_recoveries"]] == [5, 10]
    assert state.telemetry()["suite_timeout_steps"] == [2, 6, 9]


@pytest.mark.parametrize("settled", [PASS, FAIL, None])
def test_new_full_result_or_edit_clears_pending_timeout(settled):
    state = EditRecovery(finish_by=4500)
    state.changed(1)
    state.observe_bash(2, SUITE, TIMEOUT)
    if settled is None:
        state.changed(3)
    else:
        state.observe_bash(3, SUITE, settled)
    state.prepare(3600, True, used=3, limit=400)
    assert not state.timeout_guidance()
    assert state.check_completion()[0] == (settled is PASS)
    state.observe_bash(4, "pytest tests/unit", PASS)
    assert not state.timeout_guidance() and not state.check_completion()[0]


def test_rejected_command_does_not_trigger_and_real_timeout_preserves_checkpoint_semantics():
    state = EditRecovery(finish_by=4500)
    state.changed(90)
    state.prepare(3600, True, used=100, limit=400)
    assert state.verify_now
    state.checkpoints[-1].outcome = "command_rejected"
    state.record(Action("invalid", {}))
    state.prepare(3610, True, used=101, limit=400)
    assert not state.timeout_guidance() and not state.suite_timeout_steps
    state.prepare(3620, True, used=102, limit=400)
    assert state.verify_now and "Retry:" in state.instruction()
    state.observe_bash(103, SUITE, TIMEOUT)
    assert state.checkpoints[-1].outcome == "unknown" and not state.timeout_guidance()
    state.prepare(3630, True, used=103, limit=400)
    assert "step 103" in state.timeout_guidance() and not state.verify_now
    assert "first_suite_receipt" not in state.telemetry()
    assert not state.check_completion()[0]


def test_timeout_waits_for_ordinary_turn_and_preserves_final_test_and_done_slots():
    state = EditRecovery(finish_by=4500)
    state.changed(88)
    state.observe_bash(99, SUITE, TIMEOUT)
    state.observe_bash(100, "pytest tests/unit", PASS)
    state.prepare(3600, True, used=100, limit=400)
    assert state.verify_now and not state.timeout_guidance()
    state.checkpoints[-1].outcome = "command_rejected"
    state.record(Action("invalid", {}))
    state.prepare(3610, True, used=101, limit=400)
    assert "step 99" in state.timeout_guidance()
    state.record(Action("read", {}))
    assert state.telemetry()["suite_recoveries"][0]["suite_step"] == 99
    state.changed(397)
    state.observe_bash(398, SUITE, TIMEOUT)
    state.prepare(4490, True, used=398, limit=400)
    assert not state.timeout_guidance() and not state.check_completion()[0]


def test_timeout_before_edit_or_outside_standard_path_does_not_arm_recovery():
    for state in (EditRecovery(), EditRecovery(finish_by=4500)):
        if state.finish_by is None:
            state.changed(1)
        state.observe_bash(2, SUITE, TIMEOUT)
        state.prepare(3600, True, used=2, limit=400)
        assert not state.timeout_guidance() and not state.suite_timeout_steps
