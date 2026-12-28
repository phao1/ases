"""Evaluate one audited paired5 replica's capability evidence, separately from Eval grades."""

from scripts.desktop_quality import valid_rows

ROUTE = ("T3", "T7", "T1")
_COMMON = ("id", "eligible", "last_change_step", "verified_test_step", "done_step")
PROOF_FIELDS = {
    "T3": _COMMON + ("plan_step", "first_change_step", "adopt_step", "source_verified"),
    "T7": _COMMON + ("answer_step", "adopt_step", "claim_verified"),
    "T1": _COMMON + ("archive_step", "reuse_step", "version_verified", "saved_input_tokens"),
}


def _valid_item(item: dict, fields: tuple[str, ...]) -> bool:
    if not isinstance(item, dict) or set(item) != set(fields) or not isinstance(item["id"], str):
        return False
    for key, value in item.items():
        if key == "id" or value is None:
            continue
        if key.endswith("_step") or key == "saved_input_tokens":
            bound = 200_000 if key == "saved_input_tokens" else 400
            if type(value) is not int or not 0 <= value <= bound:
                return False
        elif type(value) is not bool:
            return False
    return True


def _chain(technique: str, item: dict) -> bool:
    """DSH audits source identity locally. Here a verified suite must follow the final edit."""
    last = item["last_change_step"]
    if not item["eligible"] or not 0 < last < item["verified_test_step"] < item["done_step"]:
        return False
    if technique == "T3":
        # A plan can be in the very request that leads to the first successful edit.
        return (item["source_verified"]
                and 0 < item["plan_step"] <= item["first_change_step"] <= item["adopt_step"] <= last)
    if technique == "T7":
        return item["claim_verified"] and 0 < item["answer_step"] < item["adopt_step"] <= last
    # A same-request counterfactual, never a billing or whole-attempt saving.
    return (item["version_verified"] and item["saved_input_tokens"] > 0
            and 0 < item["archive_step"] < item["reuse_step"] <= last)


def measure(technique: str, reference: list, rows: list, proof: list) -> dict:
    """Match by anonymous task ID. Missing evidence stays in the five-task denominator.

    The legacy rows.chain flag describes a T6 event and cannot establish v4 adoption.
    The caller applies the normal quality, comparability and metering checks separately.
    """
    if (technique not in ROUTE or not valid_rows(reference, baseline=True) or not valid_rows(rows)
            or not isinstance(proof, list) or len(proof) != len(rows)
            or not all(_valid_item(p, PROOF_FIELDS[technique]) for p in proof)):
        raise ValueError("invalid_proof")
    old = {r["id"]: r for r in reference}
    current = {r["id"]: r for r in rows}
    items = {p["id"]: p for p in proof}
    if items.keys() != current.keys():
        raise ValueError("invalid_proof")

    eligible = unknown = 0
    chains, gains = [], []
    for key in sorted(items):
        item, before, after = items[key], old[key], current[key]
        eligible += item["eligible"] is True
        if None in item.values():
            unknown += 1
            continue
        if not after["paired"] or not _chain(technique, item):
            continue
        chains.append(key)
        f2p_gain = before["f2p"][1] == after["f2p"][1] and after["f2p"][0] > before["f2p"][0]
        new_completion = after["passed"] and after["verified"] and not (before["passed"] and before["verified"])
        if f2p_gain or new_completion:
            gains.append(key)

    reasons = []
    if len(chains) < 2:
        reasons.append("chains_below_two")
    if not gains:
        reasons.append("no_linked_gain")
    return dict(evidence=not reasons, total=len(rows), eligible=eligible, unknown=unknown,
                chains=len(chains), linked_gains=len(gains), chain_ids=chains, gain_ids=gains, reasons=reasons)
