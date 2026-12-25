"""Offline DSH journal. No Git, network, Portal or submission side effects."""

import json
import re
import sys
from pathlib import Path

from ases import platform
from scripts.desktop_policy import advance, summary

ROOT = Path(__file__).resolve().parents[1] / "runs" / "desktop-loop" / "v2"


class _Error(Exception):
    """Only fixed diagnostic codes may reach the console."""


def _object(items: list[tuple[str, object]]) -> dict:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError
    return result


def _load(path: Path) -> dict:
    def reject_constant(value: str) -> None:
        raise ValueError

    data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_object, parse_constant=reject_constant)
    if not isinstance(data, dict):
        raise ValueError
    return data


def _step(cycle: str, state: dict | None, event: dict) -> dict:
    if not isinstance(event, dict) or type(event.get("at")) is not int:
        raise _Error("invalid_event")
    if event["at"] != (state["revision"] if state else 0):
        raise _Error("stale_revision")
    if state is None and event.get("event") != ("adopt" if cycle == "quality-v1" else "start"):
        raise _Error("invalid_cycle_start")
    if state is not None and event.get("event") in ("start", "adopt"):
        raise _Error("invalid_cycle_start")
    try:
        return advance(state, event)
    except ValueError as exc:
        code = str(exc)
        raise _Error(code if re.fullmatch(r"[a-z_]{1,64}", code) else "invalid_event") from None
    except (LookupError, TypeError, RecursionError):
        raise _Error("invalid_event") from None


def _replay(path: Path, cycle: str) -> tuple[dict, dict | None]:
    try:
        journal = _load(path)
    except FileNotFoundError:
        return {"version": 2, "cycle": cycle, "events": []}, None
    except (ValueError, RecursionError):
        raise _Error("invalid_journal") from None
    if (journal.keys() != {"version", "cycle", "events"} or type(journal["version"]) is not int
            or journal["version"] != 2 or journal["cycle"] != cycle
            or not isinstance(journal["events"], list) or not journal["events"]):
        raise _Error("invalid_journal")
    state = None
    try:
        for event in journal["events"]:
            state = _step(cycle, state, event)
    except _Error:
        raise _Error("invalid_journal") from None
    return journal, state


def _run(argv: list[str]) -> dict:
    if (len(argv) not in (3, 4) or argv[0] != "--cycle"
            or argv[2] != ("status" if len(argv) == 3 else "record")):
        raise _Error("invalid_arguments")
    cycle = argv[1]
    if not re.fullmatch(r"quality-v[1-9][0-9]*", cycle):
        raise _Error("invalid_cycle")
    folder = ROOT / cycle
    path = folder / "journal.json"
    lock = folder / "journal.lock"
    if path.resolve() != path.absolute() or lock.resolve() != lock.absolute():
        raise _Error("invalid_location")
    if argv[2] == "status":
        # Atomic replacement guarantees a complete snapshot, even during a write.
        return {**summary(_replay(path, cycle)[1]), "recorded": False}

    try:
        event = _load(Path(argv[3]))
    except (ValueError, RecursionError, OSError):
        raise _Error("invalid_event") from None
    folder.mkdir(parents=True, exist_ok=True)
    # Lock a separate file: journal.json itself gets replaced on each commit.
    with platform.open_locked(lock, "a+b"):
        journal, state = _replay(path, cycle)
        result = summary(_step(cycle, state, event))
        journal["events"].append(event)
        platform.atomic_write_text(path, json.dumps(journal, allow_nan=False) + "\n", mode=0o600)
    return {**result, "recorded": True}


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
