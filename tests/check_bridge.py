"""Standalone checks for the bridge's own logic in grants.py: who may call it,
whose account a request is, how fresh welkom's lists must be, and how an
allowed action is done and recorded. Run with
``uv run python tests/check_bridge.py``; grants.py is loaded by path.
"""

from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys
from typing import Any

_PATH = pathlib.Path(__file__).resolve().parent.parent / "grants.py"
_spec = importlib.util.spec_from_file_location("welkom_grants", _PATH)
assert _spec and _spec.loader
grants = importlib.util.module_from_spec(_spec)
sys.modules["welkom_grants"] = grants
_spec.loader.exec_module(grants)

RO = grants.READ_ONLY_GROUP
NOISE = "input_boolean.white_noise"
DOOR = "lock.front_door"
NURSE = [{"do": {NOISE: ["toggle"]}, "where": "home"}]
HANDYMAN = [{"do": {DOOR: ["unlock"]}, "where": "home", "sign_in": "password"}]


def world(**changes: Any) -> Any:
    base: dict[str, Any] = {
        "role_order": ["visitor", "nurse", "staff", "parent"],
        "owner_role": "parent",
        "role_grants": {"nurse": grants.parse(NURSE)},
        "person_grants": {"handyman": grants.parse(HANDYMAN)},
        "person_roles": {"nurse-1": "nurse", "handyman": "staff"},
        "home_networks": frozenset({"house"}),
        "perimeter": "disarmed",
        "entrances": True,
    }
    base.update(changes)
    return grants.World(**base)


def actor(person: str, from_account: bool, signed_in_by: str) -> Any:
    return grants.Actor(
        role="staff",
        network="house",
        person=person,
        person_from_account=from_account,
        signed_in_by=signed_in_by,
    )


def body(**rest: Any) -> dict[str, Any]:
    base = {
        "tap": "tap-0001-aaaa",
        "entity_id": NOISE,
        "service": "toggle",
        "role": "nurse",
        "network": "house",
        "person": "nurse-1",
        "signed_in_by": "welkom",
    }
    base.update(rest)
    return base


class Recorder:
    def __init__(self, delay: float = 0.0, error: Exception | None = None) -> None:
        self.delay, self.error = delay, error
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.done: list[str] = []
        self.records: list[Any] = []

    async def call(self, domain: str, service: str, data: dict[str, Any]) -> None:
        self.calls.append((domain, service, data))
        await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        self.done.append(service)

    def record(self, what: Any, decision: Any) -> None:
        self.records.append(decision)


def refusal(
    user: Any = "b",
    groups: Any = (RO,),
    owner: bool = False,
    admin: bool = False,
    active: bool = True,
) -> Any:
    return grants.bridge_user_refusal(
        user, ["b"], groups, is_owner=owner, is_admin=admin, is_active=active
    )


async def checks(check: Any) -> None:
    def go(
        rec: Recorder,
        w: Any = ...,
        b: Any = None,
        taps: Any = None,
        seconds: float = 1.0,
        pauses: Any = None,
    ) -> Any:
        return grants.handle(
            b or body(),
            world() if w is ... else w,
            taps or grants.TapLedger(),
            0.0,
            rec.call,
            rec.record,
            seconds,
            pauses=pauses,
        )

    # 1. Only a read-only bridge user may call the bridge.
    check(refusal() is None, "bridge user: read-only is accepted")
    check(refusal(groups=("system-users",)), "bridge user: a normal user is refused")
    check(
        refusal(groups=(RO, "system-admin")),
        "bridge user: read-only plus more is refused",
    )
    check(refusal(admin=True), "bridge user: an admin is refused")
    check(refusal(owner=True), "bridge user: the owner is refused")
    check(refusal(active=False), "bridge user: an inactive user is refused")
    check(refusal(user="x"), "bridge user: a user not listed is refused")
    check(refusal(user=None), "bridge user: no user is refused")

    # 2. The action finishes and is recorded when the caller hangs up.
    rec = Recorder(delay=0.05)
    task = asyncio.ensure_future(go(rec))
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.sleep(0.1)
    check(
        task.cancelled()
        and rec.done == ["toggle"]
        and len(rec.records) == 1
        and rec.records[0].allowed,
        "hang-up: the action finishes and is recorded once",
    )

    # 3. Once the call started, a failure or a timeout is "not sure", recorded.
    rec = Recorder(error=RuntimeError("boom"))
    got = await go(rec)
    check(
        got.unsure and got.reason.startswith(grants.UNSURE) and len(rec.records) == 1,
        "failure: 'not sure', recorded",
    )
    rec = Recorder(delay=0.2)
    got = await go(rec, seconds=0.05)
    early = len(rec.records)
    await asyncio.sleep(0.3)
    check(
        got.unsure
        and not got.allowed
        and early == 0
        and rec.done == ["toggle"]
        and len(rec.records) == 1
        and rec.records[0].allowed,
        "B. slow: 'not sure' at once; the action finishes, its real result recorded",
    )
    rec = Recorder(delay=1.0)
    got = await grants.perform(
        lambda: rec.call("input_boolean", "toggle", {}),
        lambda done: rec.record(None, done),
        0.02,
        0.05,
    )
    await asyncio.sleep(0.1)
    check(
        got.unsure and not rec.done and len(rec.records) == 1 and rec.records[0].unsure,
        "B. hung: given up at the finish limit, recorded 'not sure' once",
    )
    rec = Recorder()
    got = await go(rec)
    check(
        got.allowed and not got.unsure and len(rec.records) == 1,
        "success: done, recorded once",
    )

    # 4. Old or missing lists, and a withdrawn grant, are refused.
    max_age = grants.DIRECTORY_MAX_AGE
    check(not grants.directory_fresh(None, 100.0), "lists: never fetched is not fresh")
    check(grants.directory_fresh(90.0, 100.0), "lists: ten seconds old is fresh")
    check(
        not grants.directory_fresh(99.0 - max_age, 100.0), "lists: too old is not fresh"
    )
    check(
        not grants.directory_fresh(200.0, 100.0), "lists: from the future is not fresh"
    )
    rec = Recorder()
    got = await go(rec, w=None)
    check(
        not got.allowed and not rec.calls and len(rec.records) == 1,
        "welkom down or lists old: refused, recorded",
    )
    rec = Recorder()
    got = await go(rec, w=world(role_grants={}))
    check(not got.allowed and not rec.calls, "a withdrawn grant: refused")

    # 5. `like` stands alone; 6. `sign_in` sits on the entry and must be exact.
    unlock = {DOOR: ["unlock"]}
    for name, raw, ok in [
        ("like alone", {"like": "nurse"}, True),
        (
            "like with a condition",
            {"like": "nurse", "when": "perimeter_disarmed"},
            False,
        ),
        ("like with where", {"like": "nurse", "where": "home"}, False),
        ("sign_in password", {"do": unlock, "sign_in": "password"}, True),
        ("sign_in empty", {"do": unlock, "sign_in": ""}, False),
        ("sign_in misspelled", {"do": unlock, "sign_in": "passwrod"}, False),
        ("sign_in a list", {"do": unlock, "sign_in": ["password"]}, False),
        ("where a list", {"where": ["home"]}, False),
        ("when a list", {"when": ["perimeter_disarmed"]}, False),
        ("sign_in empty in YAML (null)", {"do": unlock, "sign_in": None}, False),
        ("where empty in YAML (null)", {"do": unlock, "where": None}, False),
        ("when empty in YAML (null)", {"do": unlock, "when": None}, False),
        ("like empty in YAML (null)", {"like": None}, False),
    ]:
        check((grants.parse_one(raw) is not None) is ok, f"parse: {name}")

    def door(w: Any, a: Any) -> bool:
        return grants.decide(w, a, DOOR, "unlock").allowed

    check(
        door(world(), actor("handyman", True, "password")),
        "sign_in: own account by password",
    )
    check(
        not door(world(), actor("handyman", False, "password")),
        "sign_in: a device only is refused",
    )
    check(
        not door(world(), actor("handyman", True, "welkom")),
        "sign_in: own account via welkom is refused",
    )
    legacy = world(legacy_sign_in=frozenset({"handyman"}))
    check(
        not door(legacy, actor("handyman", True, "password")),
        "sign_in left on the person: refused",
    )

    # 7. One account, one person; never a role's or the default account.
    people = {"one": "u1", "two-a": "u2", "two-b": "u2", "shared": "r1", "dflt": "d1"}

    def owner_of(user: Any) -> Any:
        return grants.account_person(user, people, {"resident": "r1"}, "d1")

    check(owner_of("u1") == "one", "account: one person's own account")
    check(owner_of("u2") is None, "account: two people on one account, neither")
    check(owner_of("r1") is None, "account: a role's account is nobody's own")
    check(owner_of("d1") is None, "account: the default account is nobody's own")
    check(owner_of(None) is None, "account: no user, nobody")

    # D. A welkom that hangs on roles is cut off at the limit.
    async def hang() -> None:
        await asyncio.sleep(10)

    try:
        await grants.within(hang(), 0.05)
        cut = False
    except TimeoutError:
        cut = True
    check(cut, "roles: a hanging fetch is cut off")
    check(grants.ROLES_TIMEOUT == 10.0, "roles: the limit is 10 seconds")

    async def quick() -> str:
        return "roles"

    check(await grants.within(quick(), 1.0) == "roles", "roles: a quick fetch passes")

    # Extra data is dropped; the same tap twice is done once.
    rec = Recorder()
    await go(rec, b=body(data={"entity_id": DOOR, "code": "1234"}))
    check(
        rec.calls == [("input_boolean", "toggle", {"entity_id": NOISE})],
        "extra service data is dropped",
    )
    rec, taps = Recorder(), grants.TapLedger()
    await go(rec, taps=taps)
    again = await go(rec, taps=taps)
    check(
        not again.allowed and len(rec.calls) == 1 and len(rec.records) == 2,
        "the same tap twice: done once, both recorded",
    )

    # 8. No action stacked on a running one; each entity rests after it ends.
    clock = [0.0]
    pauses = grants.Pauses(5.0, clock=lambda: clock[0])
    check(pauses.take(NOISE, 0.0), "8. pause: the first tap goes")
    check(not pauses.take(NOISE, 2.0), "8. pause: a tap while it runs is refused")
    check(not pauses.take(NOISE, 60.0), "8. pause: still running, long after")
    check(pauses.take(DOOR, 2.0), "8. pause: another entity isn't held up")
    clock[0] = 70.0
    pauses.finish(NOISE)
    check(not pauses.take(NOISE, 73.0), "8. pause: within 5 s of the end, refused")
    check(pauses.take(NOISE, 75.5), "8. pause: after it, the entity goes again")
    check(grants.PAUSE == 5.0, "8. pause: 5 seconds")
    rec, pauses = Recorder(), grants.Pauses(clock=lambda: 0.0)
    first = await go(rec, pauses=pauses)
    second = await go(rec, b=body(tap="tap-0002-bbbb"), pauses=pauses)
    check(
        first.allowed
        and not second.allowed
        and len(rec.calls) == 1
        and len(rec.records) == 2,
        "8. two quick taps, two ids: done once, both recorded",
    )
    rec, pauses = Recorder(), grants.Pauses(clock=lambda: 0.0)
    await go(rec, w=world(role_grants={}), pauses=pauses)
    after = await go(rec, b=body(tap="tap-0003-cccc"), pauses=pauses)
    check(after.allowed, "8. a refused tap doesn't start the pause")

    # Review of #6: a slow action is answered "not sure" at the answer limit
    # and keeps running; a second tap with a new id, well past PAUSE, must not
    # start it again.
    rec, pauses = Recorder(delay=0.2), grants.Pauses(clock=lambda: 0.0)
    first = await go(rec, seconds=0.02, pauses=pauses)
    second = await grants.handle(
        body(tap="tap-0004-dddd"),
        world(),
        grants.TapLedger(),
        60.0,
        rec.call,
        rec.record,
        1.0,
        pauses=pauses,
    )
    await asyncio.sleep(0.3)
    check(
        first.unsure
        and not second.allowed
        and len(rec.calls) == 1
        and rec.done == ["toggle"]
        and len(rec.records) == 2,
        "8. slow action still running: a later tap is refused, done once",
    )
    third = await grants.handle(
        body(tap="tap-0005-eeee"),
        world(),
        grants.TapLedger(),
        6.0,
        rec.call,
        rec.record,
        1.0,
        pauses=pauses,
    )
    check(
        third.allowed and len(rec.calls) == 2,
        "8. once it ended and rested, the entity goes again",
    )

    # An unavailable target: refused with the reason, nothing called, still
    # recorded, and no pause taken.
    rec, pauses = Recorder(), grants.Pauses(clock=lambda: 0.0)
    gone = await grants.handle(
        body(tap="tap-0006-ffff"),
        world(),
        grants.TapLedger(),
        0.0,
        rec.call,
        rec.record,
        1.0,
        pauses=pauses,
        available=lambda entity_id: False,
    )
    check(
        not gone.allowed
        and gone.reason == grants.UNAVAILABLE
        and not rec.calls
        and len(rec.records) == 1,
        "unavailable: refused with the reason, nothing done, recorded",
    )
    back = await grants.handle(
        body(tap="tap-0007-aaaa"),
        world(),
        grants.TapLedger(),
        0.0,
        rec.call,
        rec.record,
        1.0,
        pauses=pauses,
        available=lambda entity_id: True,
    )
    check(
        back.allowed and len(rec.calls) == 1,
        "unavailable: the refusal took no pause; once back, it acts",
    )


def main() -> int:
    failed = 0

    def check(ok: Any, label: str) -> None:
        nonlocal failed
        print(f"{'PASS' if ok else 'FAIL'}: {label}")
        failed += not ok

    asyncio.run(checks(check))
    print(f"\n{failed} failed" if failed else "\nall passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
