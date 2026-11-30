"""Merge welkom's network placement with a phone's GPS fix.

Welkom sees *devices* on the network. That is authoritative for "which room"
while the person is home, but it overshoots at the edges: a phone still
associated to the garden access point from the street, or a client the
controller hasn't aged out yet after the person drove off, both still read as
"home" for a few minutes. The phone's own GPS fix is the better evidence
there. This module holds that decision as pure functions, free of Home
Assistant imports, so ``tests/check_location.py`` can exercise it without
booting HA.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import math

_EARTH_RADIUS_M = 6_371_008.8


@dataclass(frozen=True, kw_only=True)
class Fix:
    """A GPS fix: where a phone says it is, how sure it is, and how old that is."""

    latitude: float
    longitude: float
    accuracy: float = 0.0
    """Radius in meters the true position is within."""
    age: timedelta = timedelta(0)
    """How long ago the phone reported this fix."""
    at: datetime | None = None
    """When the phone reported it: `age` is relative to whenever it was read,
    and two readings of one fix must compare equal."""


@dataclass(frozen=True, kw_only=True)
class Circle:
    """A zone's footprint: its center and radius in meters."""

    latitude: float
    longitude: float
    radius: float


def distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two points, in meters."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    return 2 * _EARTH_RADIUS_M * math.asin(math.sqrt(a))


def fix_in_circle(fix: Fix, circle: Circle) -> bool:
    """Whether the fix may lie inside the circle.

    The same rule Home Assistant uses for zone membership: the fix's accuracy
    disc overlapping the zone counts as being in it, so an imprecise fix near
    the edge doesn't read as "outside".
    """
    center_distance = distance(
        fix.latitude, fix.longitude, circle.latitude, circle.longitude
    )
    return center_distance - circle.radius < fix.accuracy


def fix_clearly_in_circle(fix: Fix, circle: Circle) -> bool:
    """Whether the fix lies inside the circle even at its blurriest.

    The whole accuracy disc has to fit, so a fix that merely *could* be in the
    zone doesn't count. This is the stricter half of the hysteresis: an
    imprecise fix from down the street overlaps a house-sized zone easily, and
    that is not enough to declare someone back home.
    """
    center_distance = distance(
        fix.latitude, fix.longitude, circle.latitude, circle.longitude
    )
    return center_distance + fix.accuracy <= circle.radius


def placement_holds(
    home: Circle | None,
    fix: Fix | None,
    max_age: timedelta,
    *,
    gps_in_charge: bool = False,
) -> bool:
    """Whether welkom's placement of a person at ``home`` survives their phone's fix.

    Asymmetric on purpose, because the question changes once someone has left.

    While welkom is speaking, its placement holds unless a *fresh* fix puts the
    phone clearly outside the home's zone: a room reading is worth keeping
    until the phone contradicts it beyond doubt.

    Once the phone has taken over (``gps_in_charge``), the reverse applies —
    welkom only gets the person back when a fresh fix is *clearly* inside the
    home. Without that, one imprecise fix from down the street, whose accuracy
    disc happens to graze the home zone, hands the person back to a network
    placement that says they are standing in the hall.

    Without a zone to check against, or without a fix, welkom is the only
    evidence there is. A stale fix isn't evidence either way: a phone that
    hasn't reported in a while may be dead or left on a desk somewhere while
    its owner is home with their laptop, and welkom seeing that laptop is the
    more current fact.
    """
    if home is None or fix is None:
        return True
    if fix.age > max_age:
        return True
    if gps_in_charge:
        return fix_clearly_in_circle(fix, home)
    return fix_in_circle(fix, home)


def fix_at_home(home: Circle | None, fix: Fix, *, was_home: bool) -> bool:
    """Whether the phone, speaking for itself, has the person at home.

    For when welkom has nobody to place: the phone has walked in the door
    before it has rejoined the WiFi, or it dozed off the WiFi long enough for
    the room to be let go. The person is home, just not in any room yet, and
    no neighbourhood the geocoder puts the house in is a better name for it.

    Hysteretic, the way ``placement_holds`` is, but keyed on what the tracker
    last *said* rather than on who said it, because the phone keeps speaking
    after it has them home. Coming in (``was_home`` False) takes a fix that
    lies *entirely* inside the zone, so a blurry fix from the street outside
    doesn't put them on the sofa. Once home, they stay home while a fix may
    still be inside: a phone indoors often reports accuracies wider than the
    zone itself, which could never be "entirely inside" and would otherwise
    throw them back out on the next fix from the same spot.
    """
    if home is None:
        return False
    if was_home:
        return fix_in_circle(fix, home)
    return fix_clearly_in_circle(fix, home)


@dataclass(frozen=True, kw_only=True)
class KeptFix:
    """A phone's fix as it was before a restart, and when it was really made."""

    latitude: float
    longitude: float
    at: datetime
    updated: datetime | None = None
    """The phone state's `last_updated` once it has been matched against."""


def fix_time(
    kept: KeptFix | None, latitude: float, longitude: float, updated: datetime
) -> tuple[datetime, KeptFix | None]:
    """When a phone's fix was made, and what is still kept for next time.

    `last_updated` is all a state says, and a restart resets it, so a fix made
    twelve hours ago looks a second old. On 2026-11-05 that put Gaby home, from
    wherever she was, for 15 minutes. So the fix from before a restart keeps its
    time, for as long as the phone state is the one restored: the same position,
    and `last_updated` as it first read after the restart. Any newer write is the
    phone speaking, even from the same spot, and nothing is kept after that.
    """
    if kept is None:
        return updated, None
    if kept.updated is None and (kept.latitude, kept.longitude) == (
        latitude,
        longitude,
    ):
        kept = replace(kept, updated=updated)
    if kept.updated == updated:
        return kept.at, kept
    return updated, None


def fix_too_old_for_home(fix: Fix, lost_for: timedelta, max_age: timedelta) -> bool:
    """Whether a fix from inside the home is too old to keep somebody there.

    An old fix can't say they left, but it can't say they stayed either: a phone
    without background location reports nothing as it leaves, so its last word
    is the house. On 2026-11-04 Gaby read `home` for hours from a fix made in the
    house, while welkom had lost her and she was in Cuajimalpa. So once welkom has
    not seen them for ``max_age`` (``lost_for``) and the phone has not spoken for
    as long either, they are out, somewhere nobody knows.

    Both clocks, because each alone is an ordinary day at home. A phone is often
    silent for hours while on the WiFi, and off the WiFi it keeps fixing from the
    house (2026-11-01: half an hour off it, fixes all the way). An unreachable
    welkom isn't `lost_for` for anybody it had placed: it answers 503 and its last
    placement is kept.

    Still a guess, since a phone can sit silent off the WiFi in the house too. It
    says how to show them, not that they left.
    """
    return fix.age > max_age and lost_for > max_age


def fix_places_within_home(
    home: Circle | None, fix: Fix | None, max_age: timedelta
) -> bool:
    """Whether the phone's fix says better than welkom *where* in the home they are.

    Welkom with a room puts the person at that room's zone. Without one (seen
    only by DNS, or on a device whose AP has no room), all it has is the home
    zone's center, somewhere in the middle of the house. A fresh fix from
    inside the zone is closer to the truth than that, so the map should show
    it. The fix's own center has to be inside: a blurry fix that merely
    overlaps the zone would put someone who is home out in the street.
    """
    if home is None or fix is None or fix.age > max_age:
        return False
    return (
        distance(fix.latitude, fix.longitude, home.latitude, home.longitude)
        <= home.radius
    )


def placement_lingers(
    home: Circle | None, fix: Fix | None, since: timedelta, max_hold: timedelta
) -> bool:
    """Whether a placement welkom has *stopped* reporting is still worth keeping.

    An idle phone on WiFi goes quiet for minutes at a time, and the network
    controller ages it out before it speaks again, so welkom loses a person who
    hasn't moved. Dropping to a bare "home" (from the phone's GPS) for those
    minutes reads as a room change that never happened. Keep the last room
    while the phone's fix still sits within the home and the placement is
    recent enough (``since`` is how long ago welkom last confirmed it). Without
    a fix, or with one outside the home, there is nothing backing the room up.

    This only answers "has the phone moved since"; the caller must also know
    that the person never *left* in between. A room resurrected after a walk
    around the block would be a placement nobody ever observed — see
    ``device_tracker.WelkomTracker._async_update_attrs``.
    """
    if home is None or fix is None:
        return False
    if since > max_hold:
        return False
    return fix_in_circle(fix, home)


def whereabouts(
    *,
    source: str | None,
    state: str | None,
    quiet_home: bool,
    roaming: bool,
    follows_phone: bool,
) -> str:
    """The one-word answer to "where is this person", from what the tracker decided.

    Published as the tracker's `whereabouts` attribute so that Home Assistant
    asks one question instead of re-deriving it from `source`, the state and
    `quiet_home` in every template (the same test was pasted into some seventy
    places, with drift). Computed in the same update as the state, so nothing
    reads a derived sensor one update behind.

    - ``home``     welkom has them at a home that stays put (today only the
      main one), a held room included.
    - ``roaming``  welkom has them on a travel router.
    - ``home_by_phone`` the phone puts them inside the home zone and welkom
      doesn't see them: home, without a room. Usually the minute or two
      walking in, but also a phone in the house off the WiFi (half an hour on
      2026-11-01) or a silent one just after a restart, before `quiet_home`
      can say so. Not an arrival: never trigger on it as one.
    - ``out``      the phone puts them anywhere else.
    - ``quiet``    `quiet_home`: last word was the house, silent since. Shown as
      away, but it also describes a phone silent in the house.
    - ``away``     somebody with no phone followed, whom welkom doesn't see.
    - ``unknown``  a phone is followed but neither it nor welkom says anything:
      at startup, or the phone entity unavailable. Never a departure.

    Flying is not decided here: Home Assistant knows the flights and overlays
    it.
    """
    if source == "welkom":
        return "roaming" if roaming else "home"
    if source == "gps":
        return "home_by_phone" if state == "home" else "out"
    if quiet_home:
        return "quiet"
    return "unknown" if follows_phone else "away"
