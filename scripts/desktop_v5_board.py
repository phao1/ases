"""Persistent, independent local screening and development reservations for Loop v5."""

from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
import json
from pathlib import Path
import re
from typing import Iterator

from ases.platform import atomic_write_text, open_locked
from . import desktop_v5_screen as screen
from .desktop_v5_screen import AUDITOR, require
from .desktop_v5_trees import DIRECTIONS, prepare, prepare_auditor

ROOT = Path(__file__).resolve().parents[1]
STORE = ROOT / "runs/desktop-loop/v5"
BUSY = {"QUEUED", "RUNNING", "UNCERTAIN"}


def encode(value: dict) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False)


@contextmanager
def transaction(*, create: bool = False) -> Iterator[dict]:
    STORE.mkdir(parents=True, exist_ok=True)
    path = STORE / "board.json"
    with open_locked(STORE / "board.lock", "a+b"):
        state = json.loads(path.read_bytes()) if path.is_file() else {}
        require(state.get("version") == 5 or (create and not path.exists()), "board_missing_or_invalid")
        before = encode(state)
        yield state
        after = encode(state)
        if before != after:
            atomic_write_text(path, after + "\n", mode=0o600)


def initialize(root: Path, changes: int) -> dict:
    root = root.resolve()
    require(not root.is_relative_to(ROOT) and not ROOT.is_relative_to(root), "use_separate_directory")
    require(changes >= 0, "bad_change_cap")
    with transaction(create=True) as state:
        if state:
            require(state["root"] == str(root) and state["changes"] == changes, "already_initialized")
        else:
            heads = prepare(ROOT, root)
            auditor = prepare_auditor(ROOT, root, heads[AUDITOR])
            state.update(version=5, root=str(root), heads=heads, auditor=auditor, checked={},
                         changes=changes, tickets=[], cycles={}, auth=None)
        return summary(state)


def authorize(state: dict, profile: str, per_arm: float, usd: float, answers: int, parallel: int) -> None:
    require(re.fullmatch(r"[\w.-]{1,128}", profile) and 1 <= parallel <= 7 and answers > 0 and
            0 < per_arm <= usd < float("inf"), "bad_screen_authorization")
    auth = dict(profile=profile, per_arm=per_arm, usd=usd, answers=answers, parallel=parallel)
    require(state["auth"] in (None, auth), "authorization_frozen")
    state["auth"] = auth


def cost(jobs: list[dict], per_arm: float) -> tuple[int, Decimal]:
    answers = sum(j["answers"] for j in jobs)
    arms = sum(len(j["arms"]) for j in jobs if j["answers"])
    return answers, Decimal(str(per_arm)) * arms


def all_jobs(state: dict) -> list[dict]:
    return [j for c in state["cycles"].values() for j in c["jobs"].values()]


def summary(state: dict) -> dict:
    auth = state["auth"]
    used, usd = cost(all_jobs(state), auth["per_arm"] if auth else 0)
    return dict(heads=state["heads"], checked=state["checked"], auditor=state["auditor"],
                remaining_changes=state["changes"] - len(state["tickets"]),
                pending=[{k: t[k] for k in ("direction", "nonce", "base")} for t in state["tickets"]
                         if "receipt" not in t],
                limits=None if not auth else dict(remaining_answers=auth["answers"] - used,
                    remaining_usd=str(Decimal(str(auth["usd"])) - usd), parallel=auth["parallel"],
                    per_arm=auth["per_arm"]),
                cycles={n: {d: job["state"] for d, job in c["jobs"].items()}
                        for n, c in state["cycles"].items()})


def available(state: dict, direction: str) -> None:
    require(not any(t["direction"] == direction and "receipt" not in t for t in state["tickets"]),
            "development_pending")
    require(not any(j["direction"] == direction and j["state"] in BUSY for j in all_jobs(state)),
            "evaluation_pending")


def develop(state: dict, direction: str) -> dict:
    from .desktop_v5_develop import request
    for t in state["tickets"]:
        if t["direction"] == direction and "receipt" not in t:
            return t
    available(state, direction)
    require(len(state["tickets"]) < state["changes"], "change_cap")
    ticket = request(Path(state["root"]), direction, state["heads"][direction])
    state["tickets"].append(ticket)
    return ticket


def record(state: dict, direction: str, reply: dict) -> dict:
    from .desktop_v5_develop import receive
    for ticket in reversed(state["tickets"]):
        if ticket["direction"] != direction or ticket["nonce"] != reply["nonce"]:
            continue
        if "receipt" in ticket:
            require(reply == ticket["receipt"], "receipt_conflict")
            return reply
        head = receive(Path(state["root"]), ticket, reply)
        if head != state["heads"][direction]:
            state["checked"].pop(direction, None)
        state["heads"][direction] = head
        ticket["receipt"] = reply
        return reply
    raise ValueError("unknown_receipt")


def safe_reason(error: Exception) -> str:
    if type(error) is ValueError and re.fullmatch("[a-z_]{1,50}", str(error)):
        return str(error)
    return "invalid_or_unavailable"


def build(state: dict, name: str, cycle: int, spec: dict, *, preview: bool) -> dict:
    available(state, name)
    auth = state["auth"]
    sha = state["heads"][name]
    if not preview:
        require(state["checked"].get(name) == sha and state["checked"].get("audit") == state["auditor"],
                "check_required")
    plan = screen.registered(Path(state["root"]), name, sha, state["auditor"], auth["profile"] if auth else None)
    prior = None
    if spec["failed_from"] is not None:
        source = str(spec["failed_from"])
        require(source in state["cycles"] and name in state["cycles"][source]["jobs"], "no_prior_lane")
        prior = state["cycles"][source]["jobs"][name]
    ids = screen.select(plan, spec["limit"], spec["ids"], prior, spec["guard"])
    return dict(plan, cycle=cycle, commit=sha, ids=ids, answers=len(ids) * len(plan["arms"]),
                state="QUEUED" if ids else "NO_FAILURES")


def schedule(state: dict, cycle: int, spec: dict, *, preview: bool = False) -> dict:
    """Reserve the whole requested round atomically before any paid subprocess."""
    auth = state["auth"]
    history = state["cycles"]
    if spec["lanes"] is None:
        source = history.get(str(spec["failed_from"]))
        require(source is not None, "no_prior_cycle")
        spec = dict(spec, lanes=sorted(name for name, j in source["jobs"].items() if j["state"] == "AUDITED"))
        require(spec["lanes"], "no_audited_source")
    if not preview:
        require(auth and cycle > 0, "authorize_first")
        if str(cycle) in history:
            old = history[str(cycle)]
            require(old["spec"] == spec, "cycle_conflict")
            return old
        require(cycle > max(map(int, history), default=0), "old_cycle")
    require(spec["lanes"] and set(spec["lanes"]) <= set(DIRECTIONS[:-1]), "screen_lanes_only")
    require(spec["ids"] is None or len(spec["lanes"]) == 1, "ids_require_one_lane")
    jobs = {}
    for name in spec["lanes"]:
        try:
            jobs[name] = build(state, name, cycle, spec, preview=preview)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            jobs[name] = dict(direction=name, state="SKIPPED", reason=safe_reason(exc), answers=0)
    answers, usd = cost(list(jobs.values()), auth["per_arm"] if auth else 0)
    item = dict(cycle=cycle, preview=preview, spec=spec, jobs=jobs, answers=answers,
                reserve_usd=str(usd) if auth else None)
    if not preview and answers:
        used, reserved = cost(all_jobs(state), auth["per_arm"])
        require(used + answers <= auth["answers"] and reserved + usd <= Decimal(str(auth["usd"])),
                "screen_cap")
        history[str(cycle)] = item
    return item
