"""Which welkom entries an action may act on.

Kept free of Home Assistant imports, like grants.py, so tests/check_actions.py
can load it by path.

An action that writes to welkom (suspending a device, reporting a sighting)
only goes through entries that run welkom's entities: an instance that uses
welkom only for sign-in doesn't take them. And only through entries that have
finished loading: one still retrying its first fetch has no answer to give.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

NOT_LOADED = "welkom isn't loaded yet; try again once it is"
NO_ENTITIES = (
    "welkom's entities are off on this instance, so it doesn't take this action"
)


@dataclass(frozen=True)
class Candidate[T]:
    """One welkom entry, as far as an action cares."""

    loaded: bool
    """The entry finished setting up (not retrying, not failed)."""
    entities: bool
    """The entry runs welkom's entities (not sign-in only)."""
    coordinator: T | None


def usable[T](candidates: Iterable[Candidate[T]], *, writes: bool) -> list[T]:
    """The coordinators an action may use.

    Reading actions get every loaded entry, possibly none. Writing actions get
    only loaded entries with entities on, and raise LookupError with the
    reason when there is none.
    """
    eligible = [c for c in candidates if c.entities] if writes else list(candidates)
    if writes and not eligible:
        raise LookupError(NO_ENTITIES)
    ready = [c.coordinator for c in eligible if c.loaded and c.coordinator is not None]
    if writes and not ready:
        raise LookupError(NOT_LOADED)
    return ready
