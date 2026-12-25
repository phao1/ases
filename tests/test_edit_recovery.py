"""Time and step boundaries for the standard edit loop's suite checkpoints."""

import pytest

from ases.core.bash import BashResult
from ases.core.edit_recovery import EditRecovery
from ases.core.protocol import Action

SUITE = "python -m pytest -q"
PASS = BashResult("1 passed in 0.01s", returncode=0)
FAIL = BashResult("1 failed in 0.01s", returncode=1)


def test_clock_cannot_skip_recheck_interval_when_switching_phases():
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
    assert [(c.step, c.phase) for c in state.checkpoints] == [(101, 1), (109, 2)]
    assert state.telemetry()["early_verification"] == {
        "trigger": "soft_finish_with_phase1", "step": 109, "remaining_s": 890}
    assert not state.check_completion()[0]


def test_early_pass_expires_after_edit_and_only_the_new_suite_can_certify_done():
    state = EditRecovery(finish_by=4500)
    state.changed(89)
    state.prepare(3599.99, True, used=97, limit=400)
    assert not state.closing and not state.verify_now
    state.prepare(3600, True, used=98, limit=400)
    assert state.verify_now and not state.done_only
    state.observe_bash(99, SUITE, PASS)
    state.prepare(3610, True, used=100, limit=400)
    assert state.verified and not state.verify_now
    state.changed(101)
    assert not state.check_completion()[0]
    state.prepare(3650, True, used=105, limit=400)
    assert not state.verify_now
    state.prepare(3660, True, used=106, limit=400)
    assert state.recheck() == Action("bash", {"command": SUITE})
    state.observe_bash(107, SUITE, PASS)
    assert state.verified_test_step == 107 and state.check_completion()[0]
    assert state.telemetry()["early_verification"]["step"] == 99


def test_early_phase_two_does_not_renew_retries_at_step_thresholds():
    state = EditRecovery(finish_by=4500)
    state.changed(89)
    for used in range(98, 168):
        state.prepare(3600, True, used=used, limit=400)
        if state.verify_now:
            state.prepare(3600, True, used=used, limit=400)
            state.record(Action("invalid", {"error": "Unknown tool name"}))
    assert [(c.step, c.phase) for c in state.checkpoints] == [(99, 2), (101, 2)]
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
    assert state.verify_now
    state.observe_bash(92, SUITE, FAIL)
    state.prepare(3700, True, used=110, limit=400)
    assert not state.verify_now and not state.check_completion()[0]
    state.changed(399)
    state.prepare(4501, True, used=399, limit=400)
    assert not state.verify_now and not state.done_only and not state.check_completion()[0]
