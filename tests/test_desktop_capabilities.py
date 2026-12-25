"""Synthetic, independent paired5 evidence. No prompts, model calls or live jobs."""

import pytest

from scripts.desktop_capabilities import PROOF_FIELDS, ROUTE, measure


def batch(technique="T3"):
    base = [dict(id=f"T{i}", f2p=[3, 5], p2p=[5, 5], passed=False, verified=True,
                 paired=True, timeout=False) for i in range(1, 6)]
    current = [dict(row, chain=False) for row in base]
    current[0]["f2p"] = [4, 5]
    event = {
        "T3": dict(plan_step=1, first_change_step=1, adopt_step=1, source_verified=True),
        "T7": dict(answer_step=8, adopt_step=9, claim_verified=True),
        "T1": dict(archive_step=2, reuse_step=10, version_verified=True, saved_input_tokens=500),
    }[technique]
    proof = [dict(id=row["id"], eligible=i < 2, last_change_step=10, verified_test_step=11, done_step=12, **event)
             for i, row in enumerate(base)]
    return base, current, proof


@pytest.mark.parametrize("technique", ROUTE)
def test_same_task_gain_joins_by_id_even_if_rows_are_reordered(technique):
    before, after, proof = batch(technique)
    assert set(proof[0]) == set(PROOF_FIELDS[technique])
    result = measure(technique, before[::-1], after[1:] + after[:1], proof[::-1])
    assert result == dict(evidence=True, eligible=2, total=5, unknown=0, chains=2,
                          linked_gains=1, chain_ids=["T1", "T2"], gain_ids=["T1"], reasons=[])


def test_grade_without_execution_can_improve_by_finishing_on_this_revision():
    before, after, proof = batch()
    before[0].update(f2p=[5, 5], passed=True, verified=False, timeout=True, paired=False)
    after[0].update(f2p=[5, 5], passed=True)
    assert measure("T3", before, after, proof)["gain_ids"] == ["T1"]
    after[0].update(verified=False, timeout=True, paired=False)
    result = measure("T3", before, after, proof)
    assert result["chain_ids"] == ["T2"] and not result["evidence"] and not result["linked_gains"]


def test_legacy_t6_flag_and_improvement_on_unrelated_task_cannot_establish_a_gain():
    before, after, proof = batch()
    after[0]["f2p"] = [3, 5]
    after[2].update(f2p=[5, 5], chain=True, passed=True)
    result = measure("T3", before, after, proof)
    assert result["chains"] == 2 and result["reasons"] == ["no_linked_gain"]
    after[0]["f2p"] = [4, 6]
    assert not measure("T3", before, after, proof)["linked_gains"]


@pytest.mark.parametrize("technique, change", [
    ("T3", {"plan_step": 2}), ("T3", {"first_change_step": 2}), ("T3", {"source_verified": False}),
    ("T3", {"last_change_step": 11}), ("T3", {"verified_test_step": 0}),
    ("T3", {"done_step": 11}), ("T1", {"done_step": 0}),
    ("T7", {"answer_step": 0}), ("T7", {"adopt_step": 8}), ("T7", {"claim_verified": False}),
    ("T1", {"archive_step": 10}), ("T1", {"reuse_step": 11}), ("T1", {"version_verified": False}),
    ("T1", {"saved_input_tokens": 0}),
])
def test_missing_adoption_stale_or_unsupported_evidence_cannot_count(technique, change):
    before, after, proof = batch(technique)
    proof[1].update(change)
    result = measure(technique, before, after, proof)
    assert result["unknown"] == 0 and result["chain_ids"] == ["T1"]
    assert result["reasons"] == ["chains_below_two"] and not result["evidence"]


@pytest.mark.parametrize("technique", ROUTE)
def test_explicit_unknown_is_not_zero_or_an_exclusion(technique):
    for key in PROOF_FIELDS[technique]:
        if key == "id":
            continue
        before, after, proof = batch(technique)
        proof[0][key] = None
        result = measure(technique, before, after, proof)
        assert result["total"] == 5 and result["unknown"] == 1
        assert result["eligible"] == (1 if key == "eligible" else 2)
        assert not result["evidence"] and result["chains"] == 1 and not result["linked_gains"]


@pytest.mark.parametrize("change", [
    {"id": "T2"}, {"id": "Q1"}, {"id": []}, {"eligible": 1}, {"raw": "private"},
    {"saved_input_tokens": -1}, {"saved_input_tokens": 200_001}, {"saved_input_tokens": True},
    {"version_verified": "yes"}, {"reuse_step": False}, {"archive_step": 1.0},
    {"last_change_step": 401}, {"verified_test_step": -1}, {"claim_verified": True},
])
def test_invalid_proof_rejected_without_echo(change):
    before, after, proof = batch("T1")
    proof[0].update(change)
    with pytest.raises(ValueError, match="^invalid_proof$"):
        measure("T1", before, after, proof)


def test_five_rows_required_and_no_implicit_unknown():
    before, after, proof = batch()
    for args in [("T8", before, after, proof), ("T3", before[:-1], after, proof),
                 ("T3", before, after[:-1], proof), ("T3", before, after, proof[:-1])]:
        with pytest.raises(ValueError, match="invalid_proof"):
            measure(*args)
    del proof[1]["plan_step"]
    with pytest.raises(ValueError, match="invalid_proof"):
        measure("T3", before, after, proof)
