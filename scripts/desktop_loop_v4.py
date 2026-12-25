"""The v4 DSH journal owns a single cycle. Only watch can read the local Portal."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sys

from ases import platform
from scripts import desktop_loop as v2
from scripts import desktop_loop_v3 as v3
from scripts import desktop_route as route
from scripts.desktop_handoff import render
from scripts.desktop_loop import _Error, _load

ROOT = v3.ROOT


def _checked(path: Path) -> Path:
    if path.resolve() != path.absolute():
        raise _Error("invalid_location")
    return path


@dataclass(frozen=True)
class _History:
    old: dict | None
    previous: dict | None
    fingerprint: str

    def require_closed(self) -> None:
        if self.old and self.old["phase"] != "FINALIZE":
            raise _Error("v2_in_progress")
        if not self.previous:
            raise _Error("missing_v3")
        if self.previous["phase"] != "FINALIZE":
            raise _Error("v3_in_progress")


def _history() -> _History:
    # Read the original journals in place. Bind all their events, including
    # reservations, so replacing a historical ID cannot free it for reuse.
    old_log, old = v2._replay(_checked(ROOT / "v2/quality-v1/journal.json"), "quality-v1")
    previous_log, previous = v3._replay(_checked(ROOT / "v3/journal.json"))
    canonical = json.dumps([old_log, previous_log], sort_keys=True, allow_nan=False).encode()
    return _History(old, previous, hashlib.sha256(canonical).hexdigest())


def _apply(state: dict | None, event: dict, history: _History) -> dict:
    if state and isinstance(event, dict) and event.get("event") == "start":
        raise _Error("cycle_exists")
    result = route.advance(state, event, history.previous)
    if history.old and set(result["jobs"] + result["nonces"]).intersection(
            history.old["jobs"] + history.old["nonces"]):
        raise _Error("legacy_id_reused")
    return result


def _replay(path: Path, history: _History) -> tuple[dict, dict | None]:
    try:
        journal = _load(path)
    except FileNotFoundError:
        return {"version": 4, "history": history.fingerprint, "events": []}, None
    except (ValueError, RecursionError):
        raise _Error("invalid_journal") from None
    if (set(journal) != {"version", "history", "events"} or type(journal["version"]) is not int
            or journal["version"] != 4 or not isinstance(journal["events"], list) or not journal["events"]):
        raise _Error("invalid_journal")
    if journal["history"] != history.fingerprint:
        raise _Error("history_changed")
    history.require_closed()
    state = None
    try:
        for event in journal["events"]:
            state = _apply(state, event, history)
    except (_Error, ValueError, LookupError, TypeError, RecursionError):
        raise _Error("invalid_journal") from None
    return journal, state


def _view(state: dict | None, history: _History, recorded: bool) -> dict:
    info = route.summary(state)
    previous = v3.summary(history.previous)
    keys = ("phase", "revision", "head", "base", "verdict", "active")
    info["v3"] = {k: previous[k] for k in keys} if history.previous else None
    if history.old:
        info["v2"] = {k: history.old.get(k) for k in ("phase", "revision", "base", "head")}
    return {**info, "recorded": recorded}


def _dispatch(args: list[str]) -> dict:
    path = _checked(ROOT / "v4/journal.json")
    if args in (["status"], ["prompt"]) or args[:1] == ["watch"] or (args[:1] == ["draft"] and len(args) == 2):
        history = _history()
        _, state = _replay(path, history)
        if args[0] == "prompt":
            return {"recorded": False, "prompt": render(state)}
        if args[0] == "draft":
            history.require_closed()
            if state:
                raise _Error("cycle_exists")
            return {"recorded": False, "draft": route.draft(history.previous, args[1])}
        info = _view(state, history, False)
        if args[0] == "watch":
            # Retain the same read-only snapshot and plan identity checks as v3.
            watched = v3._watch(state or history.previous, history.old, args[1:])
            info["snapshots"] = watched["snapshots"]
        return info

    if len(args) != 2 or args[0] != "record":
        raise _Error("invalid_arguments")
    try:
        event = _load(Path(args[1]))
    except (ValueError, RecursionError, OSError):
        raise _Error("invalid_event") from None
    lock = _checked(path.with_suffix(".lock"))
    path.parent.mkdir(parents=True, exist_ok=True)
    with platform.open_locked(lock, "a+b"):
        history = _history()
        history.require_closed()
        journal, state = _replay(path, history)
        result = _apply(state, event, history)
        journal["events"].append(event)
        platform.atomic_write_text(path, json.dumps(journal, allow_nan=False) + "\n", mode=0o600)
    return _view(result, history, True)


def _run(args: list[str]) -> dict:
    try:
        return _dispatch(args)
    except ValueError as exc:
        code = str(exc)
        raise _Error(code if re.fullmatch("[a-z0-9_]{1,64}", code) else "invalid_event") from None
    except (LookupError, TypeError, RecursionError):
        raise _Error("invalid_event") from None


def main(argv: list[str] | None = None) -> int:
    try:
        result = _run(sys.argv[1:] if argv is None else argv)
    except _Error as exc:
        result = {"error": str(exc), "recorded": False}
    except (OSError, RuntimeError):
        result = {"error": "storage_error", "recorded": False}
    print(json.dumps(result, separators=(",", ":")))
    return 2 if "error" in result else 0


if __name__ == "__main__":
    raise SystemExit(main())
