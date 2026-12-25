"""Hermetic paired5 guard checks, using synthetic rows and two published regression deltas."""

from copy import deepcopy

import pytest

from scripts.desktop_quality import assess, valid_rows


@pytest.fixture
def pair():
    base = [
        dict(id=f"T{i}", f2p=[hits, total], p2p=[count, count], passed=hits == total,
             verified=i > 3, timeout=i <= 3, paired=i > 3)
        for i, (hits, total, count) in enumerate([
            (3, 3, 4), (26, 26, 1821), (0, 364, 1), (48, 54, 33), (206, 349, 76)
        ], 1)
    ]
    return base, [dict(row, chain=False) for row in deepcopy(base)]


def compare(pair, target="T6", evidence=True, comparable=True):
    return assess(*pair, target=target, evidence=evidence, comparable=comparable)


def test_regression_does_not_require_attribution_or_verified_old_pass(pair):
    _, rows = pair
    rows[1].update(passed=False, p2p=[1819, 1821])
    rows[4]["f2p"][0] = 124
    result = compare(pair, comparable=False, evidence=False)
    assert result["verdict"] == "REGRESSION"
    assert result["reasons"] == ["T2:lost_pass", "T2:p2p_regression"]
    assert result["risks"] == ["T5:f2p_drop"]
    assert result["baseline"] == dict(completed=0, passed=2, timeouts=3, paired=2)
    assert result["current"]["completed"] == result["chains"] == 0


def test_two_chains_need_at_least_one_gain_on_a_linked_task(pair):
    _, rows = pair
    rows[2]["chain"] = rows[3]["chain"] = True
    rows[4]["f2p"][0] += 1
    rows.reverse()
    assert compare(pair)["reasons"] == ["no_linked_gain"]
    rows[1]["f2p"][0] += 1  # T4 after reordering
    result = compare(pair)
    assert result["verdict"] == "IMPROVED"
    assert (result["chains"], result["linked_gains"]) == (2, 1)
    rows[2]["chain"] = False
    assert compare(pair)["reasons"] == ["chains_below_two"]


def test_completion_target_is_distinct_from_mechanism_and_observation(pair):
    _, rows = pair
    rows[0].update(timeout=False, verified=True)
    assert compare(pair, target="completion")["verdict"] == "IMPROVED"
    assert compare(pair)["verdict"] == "INCONCLUSIVE"
    assert compare(pair, target="observation")["verdict"] == "OBSERVABILITY_IMPROVED"
    assert compare(pair, target="completion", comparable=False)["verdict"] == "INCONCLUSIVE"
    assert compare(pair, target="observation", evidence=False)["verdict"] == "INCONCLUSIVE"


@pytest.mark.parametrize("change,reason", [
    (dict(verified=False, paired=False), "completed_down"),
    (dict(verified=False, paired=False, timeout=True), "timeouts_up"),
    (dict(paired=False), "pairs_down"),
])
def test_protections_cannot_be_traded_for_progress(pair, change, reason):
    base, rows = pair
    base[3].update(passed=True, f2p=[54, 54])
    rows[3].update(base[3], **change)
    rows[2]["chain"] = rows[4]["chain"] = True
    rows[4]["f2p"][0] += 1
    result = compare(pair)
    assert result["verdict"] == "REGRESSION" and reason in result["reasons"]


def test_same_failure_count_does_not_prove_same_failed_cases(pair):
    base, rows = pair
    base[3]["p2p"][0] = rows[3]["p2p"][0] = 31
    assert compare(pair)["verdict"] == "BLOCKED"
    rows[3]["p2p_new_failure"] = False
    assert compare(pair)["verdict"] == "INCONCLUSIVE"
    rows[3]["p2p_new_failure"] = True
    assert compare(pair)["verdict"] == "REGRESSION"


@pytest.mark.parametrize("change", [
    {"id": "T4"}, {"id": "private"}, {"chain": 1}, {"passed": None}, {"verified": 1},
    {"p2p_new_failure": "false"}, {"log": "private"}, {"chain": None},
    {"p2p": [True, 1821]}, {"f2p": [27, 26]}, {"f2p": [26, 27]}, {"p2p": [0, 0]},
    {"timeout": True, "verified": True}, {"paired": True, "verified": False},
])
def test_partial_or_inconsistent_evidence_never_promotes(pair, change):
    pair[1][1].update(change)
    result = compare(pair, target="observation")
    assert result["verdict"] == "BLOCKED"
    assert "private" not in str(result)


def test_missing_rows_and_invalid_controls(pair):
    assert valid_rows(pair[0], baseline=True) and not valid_rows(pair[0])
    assert valid_rows(pair[1])
    pair[1].pop()
    assert compare(pair)["verdict"] == "BLOCKED"
    with pytest.raises(ValueError, match="invalid_quality_controls"):
        compare(pair, evidence=1)
    with pytest.raises(ValueError, match="invalid_quality_controls"):
        compare(pair, target="override")
