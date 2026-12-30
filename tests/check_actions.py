"""Standalone checks for actions.py: which entries an action may use.

Run with ``uv run python tests/check_actions.py``; actions.py is loaded by path.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys
from typing import Any

_PATH = pathlib.Path(__file__).resolve().parent.parent / "actions.py"
_spec = importlib.util.spec_from_file_location("welkom_actions", _PATH)
assert _spec and _spec.loader
actions = importlib.util.module_from_spec(_spec)
sys.modules["welkom_actions"] = actions
_spec.loader.exec_module(actions)

C = actions.Candidate


def refused(candidates: list[Any], reason: str) -> bool:
    try:
        actions.usable(candidates, writes=True)
    except LookupError as err:
        return str(err) == reason
    return False


def main() -> int:
    failed = 0

    def check(ok: bool, label: str) -> None:
        nonlocal failed
        print(f"{'PASS' if ok else 'FAIL'}: {label}")
        failed += not ok

    sign_in_only = C(loaded=True, entities=False, coordinator="residents")
    full = C(loaded=True, entities=True, coordinator="main")
    retrying = C(loaded=False, entities=True, coordinator="main")
    no_coordinator = C(loaded=True, entities=True, coordinator=None)

    # Review of #7, point 1: a sign-in-only instance doesn't take writing actions.
    check(
        refused([sign_in_only], actions.NO_ENTITIES),
        "1. writing action on a sign-in-only instance: refused",
    )
    check(
        actions.usable([sign_in_only, full], writes=True) == ["main"],
        "1. two entries: only the one with entities writes",
    )
    check(refused([], actions.NO_ENTITIES), "1. no entry at all: refused")

    # Point 2: an entry still retrying its first fetch doesn't count as loaded.
    check(
        refused([retrying], actions.NOT_LOADED),
        "2. writing action while welkom's first fetch is retrying: refused",
    )
    check(
        refused([no_coordinator], actions.NOT_LOADED),
        "2. loaded but no coordinator: refused",
    )
    check(
        actions.usable([retrying, sign_in_only], writes=False) == ["residents"],
        "2. refresh: only loaded entries, entities or not",
    )
    check(
        actions.usable([retrying], writes=False) == [],
        "2. refresh with nothing loaded: does nothing, no error",
    )
    check(
        actions.usable([full], writes=True) == ["main"],
        "a loaded entry with entities writes",
    )

    print(f"\n{failed} failed" if failed else "\nall passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
