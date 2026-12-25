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


@pytest.mark.parametrize("cmd, result", [
    ("pytest tests/unit", FAIL), ("pytest -q | tail", FAIL), ("cd sub && pytest -q", FAIL),
    ("python helper.py", FAIL), (SUITE, BashResult("exit code 3")), (SUITE, PASS),
    (SUITE, BashResult("no summary", returncode=0)),
    (SUITE, BashResult("failed", frozenset({"generated"}), -6)),
])
def test_only_a_completed_unchanged_full_failure_can_schedule_diagnosis(cmd, result):
    state = EditRecovery(finish_by=4500)
    state.changed(1)
    state.observe_bash(2, cmd, result)
    state.prepare(3600, True, used=2, limit=400)
    assert "Diagnose now" not in state.instruction()
    assert state.check_completion()[0] == (result is PASS)
    assert "suite_recoveries" not in state.telemetry()


def test_suite_failure_survives_auxiliary_steps_but_not_a_pass_or_change():
    state = EditRecovery(finish_by=4500)
    state.changed(1)
    state.observe_bash(2, "cd . && pytest -q 2>&1", BashResult("private output", returncode=3))
    state.observe_bash(3, "pytest tests/unit", PASS)
    state.observe_bash(4, "python helper.py", BashResult("ok", returncode=0))
    state.prepare(3500, True, used=4, limit=400)
    assert not state.closing and "Diagnose now" not in state.instruction()
    state.prepare(3600, True, used=5, limit=400)
    for _ in range(2):  # Prompt refitting must not spend the only recovery turn.
        assert "Diagnose now" in state.instruction()
        assert "pytest exit 3" in state.instruction()
    assert state.last_test_result == "unsupported" and "pytest exit 3" in state.check_completion()[1]
    state.record(Action("read", {}))
    assert "private output" not in str(state.telemetry())
    state.observe_bash(7, SUITE, PASS)
    assert state.check_completion()[0]
    state.observe_bash(8, "python helper.py", PASS)
    assert not state.check_completion()[0] and "pytest exit 3" not in state.check_completion()[1]
    state.changed(9)
    assert "Diagnose now" not in state.instruction()
    state.observe_bash(10, SUITE, FAIL)
    state.changed(11)
    state.prepare(3620, True, used=11, limit=400)
    assert "Diagnose now" not in state.instruction()
    assert not state.check_completion()[0] and "pytest exit 1" not in state.check_completion()[1]


def test_diagnosis_key_uses_runner_and_exit_per_revision_not_just_last_step():
    state = EditRecovery(finish_by=4500)
    state.changed(1)
    for step, cmd, code, expected in [(2, SUITE, 3, True), (4, SUITE, 1, True),
                                      (6, "pytest -q", 3, False), (8, "npm test", 3, True)]:
        state.observe_bash(step, cmd, BashResult("untrusted", returncode=code))
        state.prepare(3600, True, used=step, limit=400)
        assert ("Diagnose now" in state.instruction()) == expected
        assert "untrusted" not in state.instruction()
        if cmd == "npm test":
            assert "internal" not in state.instruction()
        state.record(Action("read", {}))
    assert not state.check_completion()[0]
    assert [e["step"] for e in state.telemetry()["suite_recoveries"]] == [3, 5, 9]


def test_rejected_command_is_not_a_failure_and_cannot_consume_recovery():
    state = EditRecovery(finish_by=4500)
    state.changed(90)
    state.prepare(3600, True, used=100, limit=400)
    assert state.verify_now
    state.checkpoints[-1].outcome = "command_rejected"
    state.record(Action("invalid", {}))
    state.prepare(3610, True, used=101, limit=400)
    assert "Diagnose now" not in state.instruction()
    assert "first_suite_receipt" not in state.telemetry()
    state.prepare(3620, True, used=102, limit=400)
    assert state.verify_now and "Retry:" in state.instruction()
    state.observe_bash(103, SUITE, FAIL)
    state.prepare(3630, True, used=103, limit=400)
    assert "Diagnose now" in state.instruction() and not state.verify_now
    assert not state.check_completion()[0]


def test_pending_signal_waits_for_ordinary_turn_and_preserves_last_two_steps():
    state = EditRecovery(finish_by=4500)
    state.changed(88)
    state.observe_bash(99, SUITE, BashResult("aborted", returncode=-6))
    state.observe_bash(100, "pytest tests/unit", PASS)
    state.prepare(3600, True, used=100, limit=400)
    assert state.verify_now and "Diagnose now" not in state.instruction()
    state.checkpoints[-1].outcome = "command_rejected"
    state.record(Action("invalid", {}))
    state.prepare(3610, True, used=101, limit=400)
    assert "Diagnose now" in state.instruction() and "pytest exit -6" in state.instruction()
    state.record(Action("read", {}))
    assert state.telemetry()["suite_recoveries"][0]["suite_step"] == 99
    state.changed(397)
    state.observe_bash(398, SUITE, FAIL)
    state.prepare(4490, True, used=398, limit=400)
    assert "Diagnose now" not in state.instruction() and not state.check_completion()[0]
