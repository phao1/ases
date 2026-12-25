"""DSH v3. Offline journal and optional read-only snapshots from the local Portal."""

import json
from pathlib import Path
import re
import sys

from ases import platform
from scripts import desktop_loop as v2
from scripts.desktop_loop import _Error, _load
from scripts.desktop_parallel import advance, summary
from scripts.desktop_progress import snapshot

ROOT = Path(__file__).resolve().parents[1] / "runs" / "desktop-loop"


def _apply(state: dict | None, event: dict) -> dict:
    try:
        return advance(state, event)
    except ValueError as exc:
        raise _Error(str(exc) if re.fullmatch("[a-z_]{1,64}", str(exc)) else "invalid_event") from None
    except (LookupError, TypeError, RecursionError):
        raise _Error("invalid_event") from None


def _replay(path: Path) -> tuple[dict, dict | None]:
    try:
        journal = _load(path)
    except FileNotFoundError:
        return {"version": 3, "events": []}, None
    except (ValueError, RecursionError):
        raise _Error("invalid_journal") from None
    if (set(journal) != {"version", "events"} or type(journal["version"]) is not int
            or journal["version"] != 3 or not isinstance(journal["events"], list) or not journal["events"]):
        raise _Error("invalid_journal")
    state = None
    try:
        for event in journal["events"]:
            state = _apply(state, event)
    except _Error:
        raise _Error("invalid_journal") from None
    return journal, state


def _legacy() -> dict | None:
    # Never adopt, rewrite or lock the in-flight EXP-004 journal.
    path = ROOT / "v2" / "quality-v1" / "journal.json"
    if path.resolve() != path.absolute():
        raise _Error("invalid_location")
    return v2._replay(path, "quality-v1")[1]


def _view(state: dict | None, legacy: dict | None, recorded: bool) -> dict:
    info = summary(state)
    if legacy:
        info["v2"] = {k: legacy.get(k) for k in ("phase", "revision", "base", "head", "job", "verdict")}
    return {**info, "recorded": recorded}


def _watch(state: dict | None, legacy: dict | None, requested: list[str]) -> dict:
    expected = {}
    if legacy and legacy["phase"] == "TRACK":
        expected[legacy["job"]] = legacy["plan"]
    if state:
        expected.update({slot["job"]: slot["plan"] for slot in state["slots"]
                         if slot["state"] in ("RESERVED", "TRACK")})
    try:
        views = snapshot(requested or list(expected))
    except ValueError:
        raise _Error("invalid_job") from None
    for job, view in views.items():
        if job in expected and "error" not in view and view.get("plan") != expected[job]:
            views[job] = {"error": "plan_mismatch"}
    return {**_view(state, legacy, False), "snapshots": views}


def _draft(args: list[str], state: dict | None, legacy: dict | None) -> dict:
    """Prepare independent replicas from the closed v2 reference, never grant authority."""
    if state is not None or not legacy or legacy["phase"] != "FINALIZE":
        raise _Error("draft_unavailable")
    rules, size, rounds = args
    if (not re.fullmatch("[a-f0-9]{40}", rules) or any(not re.fullmatch("[1-9]|10", n) for n in (size, rounds))
            or int(size) * int(rounds) > 10):
        raise _Error("invalid_arguments")
    plan = {"plan": legacy["plan"], "reference": legacy["reference"]}
    event = dict(event="start", at=0, head=rules, rules=rules, base=legacy["base"],
                 parallel=int(size), plans=[plan] * int(size), batches=int(size) * int(rounds),
                 commits=int(rounds), idle=False, authorized=False)
    return {"recorded": False, "draft": event}


def _run(args: list[str]) -> dict:
    folder = ROOT / "v3"
    path, lock = folder / "journal.json", folder / "journal.lock"
    if any(p.resolve() != p.absolute() for p in (path, lock)):
        raise _Error("invalid_location")
    if args == ["status"] or args[:1] == ["watch"] or (args[:1] == ["draft"] and len(args) == 4):
        _, state = _replay(path)
        legacy = _legacy()
        if args[0] == "draft":
            return _draft(args[1:], state, legacy)
        if args[0] == "watch":
            return _watch(state, legacy, args[1:])
        return _view(state, legacy, False)
    if len(args) != 2 or args[0] != "record":
        raise _Error("invalid_arguments")
    try:
        event = _load(Path(args[1]))
    except (ValueError, RecursionError, OSError):
        raise _Error("invalid_event") from None
    legacy = _legacy()
    if legacy and legacy["phase"] != "FINALIZE":
        raise _Error("v2_in_progress")
    folder.mkdir(parents=True, exist_ok=True)
    with platform.open_locked(lock, "a+b"):
        journal, state = _replay(path)
        result = _apply(state, event)
        if legacy:
            if state is None:
                if result["base"] != legacy["base"]:
                    raise _Error("base_drift")
                for plan in result["plans"]:
                    if plan["plan"] == legacy["plan"] and plan["reference"] != legacy["reference"]:
                        raise _Error("reference_mismatch")
            if set(result["jobs"] + result["nonces"]).intersection(legacy["jobs"] + legacy["nonces"]):
                raise _Error("legacy_id_reused")
        journal["events"].append(event)
        platform.atomic_write_text(path, json.dumps(journal, allow_nan=False) + "\n", mode=0o600)
    return _view(result, legacy, True)


def main(argv: list[str] | None = None) -> int:
    try:
        result = _run(sys.argv[1:] if argv is None else argv)
    except _Error as exc:
        result = {"error": str(exc), "recorded": False}
    except (OSError, RuntimeError, ValueError):
        result = {"error": "storage_error", "recorded": False}
    print(json.dumps(result, separators=(",", ":")))
    return 2 if "error" in result else 0


if __name__ == "__main__":
    raise SystemExit(main())
