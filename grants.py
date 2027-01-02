"""Grants: what a person or role may see and do through a shared instance.

A household can run a second, shared Home Assistant (a guest dashboard) next
to its own. Grants say what each welkom role and person may see there and which
actions it may send over to the main instance. They live in welkom.yml under
``attrs.homeassistant.grants`` on a role or a person::

    grants:
    - see: [camera.nursery]
      do:
        input_boolean.white_noise: [turn_on, turn_off, toggle]
      where: home                 # only from one of the home's own networks
      when: perimeter_disarmed    # only while the perimeter alarm is disarmed
    - like: nurse                 # also every grant of the role `nurse`

This module reads them and decides. It is kept free of Home Assistant imports,
like ``const.py``, so ``tests/check_grants.py`` can load it by path.

Everything fails closed: an entry that isn't exactly the schema grants nothing,
a condition that can't be checked is not met, and anything not granted is
refused.

What this does not protect against: the main instance believes what the shared
instance tells it about who asked, so whoever controls the shared instance can
claim any person. And while the shared instance also holds a main-instance
account that may act on its own (a mirror of entities, say), that account is
the real boundary, not this.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from ipaddress import IPv4Network, IPv6Network, ip_address
import time
from typing import Any

KEYS = frozenset({"see", "do", "where", "when", "like", "sign_in"})
WHERE = frozenset({"home"})
WHEN = frozenset({"perimeter_disarmed"})
SIGN_INS = frozenset({"password", "welkom"})
GRANT_SIGN_INS = frozenset({"password"})
"""What a grant's `sign_in` may ask for. Anything else, an empty value too,
makes the entry grant nothing."""

READ_ONLY_GROUP = "system-read-only"
"""The bridge user on the main instance must be in Home Assistant's read-only
group and nothing else: its token sits on the shared instance and must not be
able to act on the main one by itself."""

DIRECTORY_MAX_AGE = 300.0
"""Seconds welkom's people and roles may be old before the bridge refuses: a
withdrawn grant stops within this, and an outage doesn't keep an old list."""

CALL_TIMEOUT = 8.0
"""Seconds the main instance waits for an allowed action before it answers
"not sure"; less than the shared instance waits for that answer."""

UNSURE = "not sure it happened: look before tapping again"

ACTION_DOMAINS = frozenset({"input_boolean", "light"})
"""Kinds of entity the bridge acts on at all, besides ENTRANCE_DOMAINS. A list
of what's allowed, not of what's refused: a script, a button, a switch or a
scene could open a gate without looking like it, and an alarm panel is never
bridged."""

ENTRANCE_DOMAINS = frozenset({"lock", "cover"})
"""Kinds whose actions open and close the house. The bridge refuses them
unless its entrances option is on, whatever a grant says."""

NOT_BRIDGED = "the bridge doesn't act on this kind of entity"

UNAVAILABLE = "that device is unavailable on the main instance, so nothing was done"

PAUSE = 5.0
"""Seconds an entity rests after an allowed action ends before the bridge takes
another on it; while one runs it takes none at all. Two taps on a gate that
toggles must not close what the first one opened, however slow the first is."""

FINISH_TIMEOUT = 120.0
"""Seconds an allowed action may run in all. The answer goes back after
CALL_TIMEOUT either way; the action itself keeps going until this, and only
then is it given up and recorded as "not sure"."""

LIKE_DEPTH = 3
"""How many `like` hops are followed; deeper chains (and cycles) grant nothing
more."""

SERVICE_FIELDS: Mapping[tuple[str, str], Mapping[str, tuple[int, int]]] = {
    ("light", "turn_on"): {"brightness_pct": (0, 100)},
}
"""Service data passed on besides `entity_id`, per (domain, service), as
whole numbers within bounds. Everything else in a request is dropped."""

# The forward-auth headers welkom stamps on every request it judged; the reverse
# proxy replaces any a client sent. Spelled as in const.WELKOM_FIELD_HEADERS.
PERSON_HEADER = "X-Welcome-Person-Id"
ROLE_HEADER = "X-Welcome-Role-Id"
NETWORK_HEADER = "X-Welcome-Network-Id"


@dataclass(frozen=True)
class Grant:
    """One grants entry."""

    see: frozenset[str] = frozenset()
    do: Mapping[str, frozenset[str]] = field(default_factory=dict)
    where: str | None = None
    when: str | None = None
    like: str | None = None
    sign_in: str | None = None


def _strings(value: Any) -> frozenset[str] | None:
    if not isinstance(value, list):
        return None
    items: list[Any] = list(value)
    if not all(isinstance(item, str) and item for item in items):
        return None
    return frozenset(items)


def is_entity_id(value: Any) -> bool:
    """Whether `value` looks like `domain.object_id`."""
    return isinstance(value, str) and value.count(".") == 1 and all(value.split("."))


def parse_one(raw: Any) -> Grant | None:
    """A grant from one entry, or None if it isn't exactly the schema."""
    if not isinstance(raw, dict):
        return None
    item: dict[str, Any] = dict(raw)
    if not set(item) <= KEYS:
        return None
    where, when, like = item.get("where"), item.get("when"), item.get("like")
    # A key that is there must hold a valid value: YAML turns an empty
    # `sign_in:` into null, which must not drop what it asks for.
    if "where" in item and not (isinstance(where, str) and where in WHERE):
        return None
    if "when" in item and not (isinstance(when, str) and when in WHEN):
        return None
    # `like` stands alone: a condition next to it would be silently dropped.
    if "like" in item and not (
        isinstance(like, str) and like and set(item) == {"like"}
    ):
        return None
    sign_in = item.get("sign_in")
    if "sign_in" in item and not (
        isinstance(sign_in, str) and sign_in in GRANT_SIGN_INS
    ):
        return None
    see = _strings(item.get("see", []))
    if see is None or not all(is_entity_id(entity_id) for entity_id in see):
        return None
    raw_do = item.get("do", {})
    if not isinstance(raw_do, dict):
        return None
    do: dict[str, frozenset[str]] = {}
    for entity_id, raw_services in dict(raw_do).items():
        services = _strings(raw_services)
        if not is_entity_id(entity_id) or services is None:
            return None
        do[entity_id] = services
    return Grant(see=see, do=do, where=where, when=when, like=like, sign_in=sign_in)


def parse(raw: Any) -> list[Grant]:
    """The grants in a welkom attr. Bad entries are dropped: they grant nothing,
    and never something else."""
    if not isinstance(raw, list):
        return []
    entries: list[Any] = list(raw)
    return [grant for grant in map(parse_one, entries) if grant is not None]


def password_only(raw: Any, person_sign_in: Any = None) -> bool:
    """Whether welkom must sign this person in nowhere by itself: not into their
    own account, which the bridge still knows them by, and not into their
    role's. True when any of the person's own grant entries has a `sign_in`
    key, whatever its value and whether or not the entry parses: a typo must
    not bring the automatic sign-in back. The old person-level `sign_in`
    (`person_sign_in`) counts too. A role's entries reached through `like`
    never do."""
    if person_sign_in is not None:
        return True
    if not isinstance(raw, list):
        return False
    entries: list[Any] = list(raw)
    return any(isinstance(entry, dict) and "sign_in" in entry for entry in entries)


def expand(
    grants: Iterable[Grant], role_grants: Mapping[str, Sequence[Grant]]
) -> list[Grant]:
    """The grants plus those their `like` entries point at, to LIKE_DEPTH."""
    out: list[Grant] = []
    seen: set[str] = set()
    frontier = list(grants)
    for _ in range(LIKE_DEPTH + 1):
        following: list[Grant] = []
        for grant in frontier:
            out.append(grant)
            if grant.like and grant.like not in seen:
                seen.add(grant.like)
                following.extend(role_grants.get(grant.like, ()))
        frontier = following
        if not frontier:
            break
    return out


@dataclass(frozen=True)
class Actor:
    """Who asks for an action, as the shared instance tells it."""

    role: str | None
    """welkom's role for this very request, capped by the network it came from."""
    network: str | None
    """welkom's network id for this very request."""
    person: str | None
    """The welkom person: the signed-in account's own, or else the one welkom
    named for this request (a shared role account has no person)."""
    person_from_account: bool
    """Whether `person` comes from the account rather than from a device."""
    signed_in_by: str | None
    """How that session signed in: "password", "welkom", or None (no
    credential, e.g. a long-lived token)."""


def is_trusted_peer(
    peer: str | None, proxies: Iterable[IPv4Network | IPv6Network]
) -> bool:
    """Whether the direct peer is one of the trusted proxies."""
    if not peer:
        return False
    try:
        address = ip_address(peer)
    except ValueError:
        return False
    return any(address in network for network in proxies)


def actor_from_request(
    headers: Mapping[str, str],
    trusted_peer: bool,
    account_person: str | None,
    signed_in_by: str | None,
) -> Actor | None:
    """The actor behind a request to the shared instance, or None when its
    welkom headers can't be believed (it didn't come through the proxy)."""
    if not trusted_peer:
        return None

    def header(name: str) -> str | None:
        return (headers.get(name) or "").strip() or None

    return Actor(
        role=header(ROLE_HEADER),
        network=header(NETWORK_HEADER),
        person=account_person or header(PERSON_HEADER),
        person_from_account=account_person is not None,
        signed_in_by=signed_in_by if signed_in_by in SIGN_INS else None,
    )


@dataclass(frozen=True)
class World:
    """What the main instance knows when it decides."""

    role_order: Sequence[str]
    """welkom's roles, least to most privileged."""
    owner_role: str
    """The first role that never acts through the bridge: it and every role
    after it use the main instance directly."""
    role_grants: Mapping[str, Sequence[Grant]]
    person_grants: Mapping[str, Sequence[Grant]]
    person_roles: Mapping[str, str | None]
    """Every person welkom knows, with their assigned role."""
    legacy_sign_in: frozenset[str] = frozenset()
    """People whose welkom entry still has `sign_in` on the person rather than
    on each grant: their own grants are refused until it is moved."""
    home_networks: frozenset[str] = frozenset()
    """welkom network ids that are the house itself (never a travel router)."""
    perimeter: str | None = None
    """The perimeter alarm's state, or None when unknown or not configured."""
    entrances: bool = False


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    unsure: bool = False
    """The action started but whether it happened isn't known."""


def _refuse(reason: str) -> Decision:
    return Decision(False, reason)


def _rank(world: World, role: str | None) -> int | None:
    if role is None:
        return None
    try:
        return list(world.role_order).index(role)
    except ValueError:
        return None


def decide(world: World, actor: Actor, entity_id: str, service: str) -> Decision:
    """Whether the actor may call `service` on `entity_id`."""
    if not is_entity_id(entity_id) or not service:
        return _refuse("malformed request")
    domain = entity_id.split(".")[0]
    if domain in ENTRANCE_DOMAINS:
        if not world.entrances:
            return _refuse("entrances are not enabled on the bridge")
    elif domain not in ACTION_DOMAINS:
        return _refuse(NOT_BRIDGED)
    if actor.signed_in_by not in SIGN_INS:
        return _refuse("no signed-in session")

    owner = _rank(world, world.owner_role)
    if owner is None:
        return _refuse("the owner role is not one of welkom's roles")
    if not actor.person:
        return _refuse("welkom names no person")
    if actor.person not in world.person_roles:
        return _refuse("unknown person")
    assigned = world.person_roles[actor.person]
    assigned_rank = _rank(world, assigned)
    if assigned_rank is None:
        return _refuse("the person has no known role")
    if assigned_rank >= owner:
        return _refuse("this person acts on the main instance directly")
    if actor.role != assigned:
        return _refuse("the request's role isn't the person's own")

    grants = expand(world.role_grants.get(assigned or "", ()), world.role_grants)
    if actor.person not in world.legacy_sign_in:
        grants += expand(world.person_grants.get(actor.person, ()), world.role_grants)

    reason = "not granted"
    for grant in grants:
        if service not in grant.do.get(entity_id, ()):
            continue
        if grant.where == "home" and (
            actor.network is None or actor.network not in world.home_networks
        ):
            reason = "only from home"
            continue
        if grant.when == "perimeter_disarmed" and world.perimeter != "disarmed":
            reason = "only while the perimeter is disarmed"
            continue
        if grant.sign_in is not None and not (
            actor.person_from_account and actor.signed_in_by == grant.sign_in
        ):
            reason = "only from the person's own account, signed in with a password"
            continue
        return Decision(True, "granted")
    return _refuse(reason)


def service_data(entity_id: str, service: str, extra: Any) -> dict[str, Any]:
    """The service data to call with: the entity, plus only the fields
    SERVICE_FIELDS lists for this service, and only within their bounds."""
    data: dict[str, Any] = {"entity_id": entity_id}
    if not isinstance(extra, dict):
        return data
    given: dict[str, Any] = dict(extra)
    allowed = SERVICE_FIELDS.get((entity_id.split(".")[0], service), {})
    for key, (low, high) in allowed.items():
        value = given.get(key)
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and low <= value <= high
        ):
            data[key] = value
    return data


class TapLedger:
    """Each tap's id, accepted once: a button press is never done twice, so a
    gate that toggles can't be toggled back by a repeated request."""

    def __init__(self, keep: float = 3600.0, limit: int = 10_000) -> None:
        self._keep = keep
        self._limit = limit
        self._seen: dict[str, float] = {}

    def accept(self, tap: Any, now: float) -> bool:
        """Whether this tap id is new (and now taken)."""
        if not isinstance(tap, str) or not 8 <= len(tap) <= 64:
            return False
        cutoff = now - self._keep
        for old in [key for key, at in self._seen.items() if at < cutoff]:
            del self._seen[old]
        if tap in self._seen:
            return False
        if len(self._seen) >= self._limit:
            del self._seen[min(self._seen, key=self._seen.__getitem__)]
        self._seen[tap] = now
        return True


class Pauses:
    """Which entities are busy or resting: no action is stacked on one that is
    still running, and each rests PAUSE seconds after its action ends."""

    def __init__(
        self, seconds: float = PAUSE, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._seconds = seconds
        self._clock = clock
        self._running: set[str] = set()
        self._last: dict[str, float] = {}

    def take(self, entity_id: str, now: float) -> bool:
        """Whether the entity may be acted on now: nothing running on it and its
        rest over. If so, it counts as running until `finish`."""
        if entity_id in self._running:
            return False
        last = self._last.get(entity_id)
        if last is not None and now - last < self._seconds:
            return False
        self._running.add(entity_id)
        return True

    def finish(self, entity_id: str) -> None:
        """The action on the entity ended, however it went: its rest starts."""
        self._running.discard(entity_id)
        self._last[entity_id] = self._clock()


def policy(grants: Iterable[Grant], domains: Iterable[str]) -> dict[str, Any]:
    """A Home Assistant permission policy for an account on the shared instance.

    Reads the entities of `domains` except cameras, cameras only where a grant
    names them, and controls nothing: actions go through the bridge, where the
    main instance checks them. Only grants, never a denial, so a domain that
    appears later stays unreadable until the policy is rebuilt.
    """
    cameras = sorted(
        entity_id
        for grant in grants
        for entity_id in grant.see
        if entity_id.startswith("camera.")
    )
    return {
        "entities": {
            "domains": {
                domain: {"read": True}
                for domain in sorted(set(domains))
                if domain != "camera"
            },
            "entity_ids": {entity_id: {"read": True} for entity_id in cameras},
        }
    }


def account_person(
    user_id: str | None,
    person_users: Mapping[str, str],
    role_users: Mapping[str, str],
    default_user: str | None,
) -> str | None:
    """The welkom person whose own account `user_id` is: only when exactly one
    person maps to it, and it is no role's account and not the default one."""
    if not user_id or user_id == default_user or user_id in role_users.values():
        return None
    people = [person for person, user in person_users.items() if user == user_id]
    return people[0] if len(people) == 1 else None


def bridge_user_refusal(
    user_id: str | None,
    bridge_users: Iterable[str],
    group_ids: Iterable[str],
    *,
    is_owner: bool,
    is_admin: bool,
    is_active: bool,
) -> str | None:
    """Why this user may not call the bridge, or None if it may: one of the
    bridge users, active, and read-only (see READ_ONLY_GROUP)."""
    if not user_id or user_id not in set(bridge_users):
        return "not the bridge"
    if not is_active or is_owner or is_admin or set(group_ids) != {READ_ONLY_GROUP}:
        return "the bridge user must be read-only"
    return None


def directory_fresh(
    fetched_at: float | None, now: float, max_age: float = DIRECTORY_MAX_AGE
) -> bool:
    """Whether welkom's people and roles came back recently enough."""
    return fetched_at is not None and 0 <= now - fetched_at <= max_age


_RUNNING: set[asyncio.Task[Decision]] = set()


async def perform(
    call: Callable[[], Awaitable[object]],
    record: Callable[[Decision], None],
    seconds: float = CALL_TIMEOUT,
    finish: float = FINISH_TIMEOUT,
) -> Decision:
    """Do an allowed action and record how it went, exactly once.

    In a task of its own, shielded: if whoever asked hangs up, or the answer
    is due after `seconds`, the action still finishes and is recorded with its
    real result. Only past `finish` is it given up. Any failure, that one too,
    is "not sure": a gate that toggles may have moved.
    """

    async def run() -> Decision:
        decision = Decision(False, UNSURE, unsure=True)
        try:
            async with asyncio.timeout(finish):
                await call()
            decision = Decision(True, "done")
        except Exception as err:
            decision = Decision(False, f"{UNSURE} ({type(err).__name__})", unsure=True)
        finally:
            record(decision)
        return decision

    task = asyncio.ensure_future(run())
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    try:
        async with asyncio.timeout(seconds):
            return await asyncio.shield(task)
    except TimeoutError:
        return Decision(False, f"{UNSURE} (still running)", unsure=True)


async def handle(
    body: Mapping[str, Any],
    world: World | None,
    taps: TapLedger,
    now: float,
    call: Callable[[str, str, dict[str, Any]], Awaitable[object]],
    record: Callable[[Mapping[str, Any], Decision], None],
    seconds: float = CALL_TIMEOUT,
    pauses: Pauses | None = None,
    available: Callable[[str], bool] | None = None,
) -> Decision:
    """The main instance's side of the bridge: decide on a body from the shared
    instance, do it if allowed, and record it either way. With `pauses`, an
    entity takes no action while one runs, nor for PAUSE seconds after."""

    def text(key: str) -> str | None:
        value = body.get(key)
        return value if isinstance(value, str) and value else None

    entity_id, service = text("entity_id") or "", text("service") or ""
    actor = Actor(
        role=text("role"),
        network=text("network"),
        person=text("person"),
        person_from_account=body.get("person_from_account") is True,
        signed_in_by=text("signed_in_by"),
    )
    what = {
        "entity_id": entity_id,
        "service": service,
        "role": actor.role,
        "network": actor.network,
        "person": actor.person,
    }
    if not taps.accept(body.get("tap"), now):
        decision = _refuse("this tap was already handled")
    elif world is None:
        decision = _refuse("welkom's people and roles aren't loaded or are out of date")
    else:
        decision = decide(world, actor, entity_id, service)
    # Before the pause is taken: a refused tap must not hold the entity up.
    if decision.allowed and available is not None and not available(entity_id):
        decision = _refuse(UNAVAILABLE)
    if decision.allowed and pauses is not None and not pauses.take(entity_id, now):
        decision = _refuse(
            "still running or just done: wait a few seconds before tapping again"
        )
    if not decision.allowed:
        record(what, decision)
        return decision
    data = service_data(entity_id, service, body.get("data"))

    def done(decision: Decision) -> None:
        try:
            record(what, decision)
        finally:
            if pauses is not None:
                pauses.finish(entity_id)

    return await perform(
        lambda: call(entity_id.split(".")[0], service, data), done, seconds
    )


ROLES_TIMEOUT = 10.0
"""Seconds welkom's roles may take on each poll. Past it the poll goes on
with the last roles, so a hang never holds up who's home; the bridge refuses
once they are older than DIRECTORY_MAX_AGE."""


async def within[T](awaitable: Awaitable[T], seconds: float) -> T:
    """The awaitable's result, or TimeoutError after `seconds`."""
    async with asyncio.timeout(seconds):
        return await awaitable
