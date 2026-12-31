"""Standalone checks for grants: parsing, the bridge decision, the policy.

Run with ``uv run python tests/check_grants.py``. Like check_resolution.py,
``grants.py`` has no Home Assistant or relative imports, so it is loaded by path.
"""

from __future__ import annotations

import importlib.util
from ipaddress import ip_network
import pathlib
import sys
from typing import Any

_PATH = pathlib.Path(__file__).resolve().parent.parent / "grants.py"
_spec = importlib.util.spec_from_file_location("welkom_grants", _PATH)
assert _spec and _spec.loader
grants = importlib.util.module_from_spec(_spec)
# dataclasses looks the module up by name while building the classes.
sys.modules["welkom_grants"] = grants
_spec.loader.exec_module(grants)

NOISE = "input_boolean.white_noise"
LIGHT = "light.nursery"
DOOR = "lock.front_door"
GATE = "cover.gate"
NURSERY_CAM = "camera.nursery"
DOOR_CAM = "camera.front_door"

NURSE = [
    {
        "see": [NURSERY_CAM],
        "do": {
            NOISE: ["turn_on", "turn_off", "toggle"],
            LIGHT: ["turn_on", "toggle"],
        },
        "where": "home",
    }
]
DOOR_DO = {DOOR: ["unlock"], GATE: ["toggle"]}
AT_THE_DOOR = {"do": DOOR_DO, "where": "home", "when": "perimeter_disarmed"}
# The role only looks; the door and gates sit on named people.
RESIDENT = [{"see": [DOOR_CAM], "where": "home"}]
STAFF = [{"see": [DOOR_CAM], "where": "home"}]
# Kinds that could open a gate without looking like it, and the alarm.
ODD = {
    "script.open_gate": ["turn_on"],
    "button.gate_relay": ["press"],
    "switch.gate_relay": ["turn_on"],
    "scene.open_up": ["turn_on"],
    "alarm_control_panel.house": ["alarm_disarm"],
}

ORDER = ["anon", "visitor", "nurse", "resident", "staff", "parent", "admin"]


def world(**changes: Any) -> Any:
    base: dict[str, Any] = {
        "role_order": ORDER,
        "owner_role": "parent",
        "role_grants": {
            "nurse": grants.parse(NURSE),
            "resident": grants.parse(RESIDENT),
            "staff": grants.parse(STAFF),
            "loop-a": grants.parse([{"like": "loop-b"}]),
            "loop-b": grants.parse([{"like": "loop-a"}]),
        },
        "person_grants": {
            "handyman": grants.parse([{**AT_THE_DOOR, "sign_in": "password"}]),
            "family": grants.parse([AT_THE_DOOR]),
            "nanny": grants.parse([{"like": "nurse"}]),
            "tinkerer": grants.parse([{"do": ODD}]),
        },
        "person_roles": {
            "nurse-1": "nurse",
            "handyman": "staff",
            "nanny": "staff",
            "family": "resident",
            "friend": "resident",
            "tinkerer": "resident",
            "owner": "admin",
            "no-role": None,
            "odd-role": "made-up",
        },
        "home_networks": frozenset({"house", "guests"}),
        "perimeter": "disarmed",
        "entrances": True,
    }
    base.update(changes)
    return grants.World(**base)


def actor(
    person: str | None,
    role: str | None,
    network: str | None = "house",
    from_account: bool = False,
    signed_in_by: str | None = "welkom",
) -> Any:
    return grants.Actor(
        role=role,
        network=network,
        person=person,
        person_from_account=from_account,
        signed_in_by=signed_in_by,
    )


NURSE_1 = actor("nurse-1", "nurse")
HANDYMAN = actor("handyman", "staff", from_account=True, signed_in_by="password")
FAMILY = actor("family", "resident")
NO = False
YES = True

# name, world, actor, entity, service, allowed
DECISIONS: list[tuple[str, Any, Any, str, str, bool]] = [
    ("nurse, white noise, at home", world(), NURSE_1, NOISE, "toggle", YES),
    ("nurse, light, at home", world(), NURSE_1, LIGHT, "toggle", YES),
    ("nurse, a service not listed", world(), NURSE_1, LIGHT, "turn_off", NO),
    (
        "nurse from outside",
        world(),
        actor("nurse-1", "nurse", "vpn"),
        NOISE,
        "toggle",
        NO,
    ),
    (
        "nurse, no network",
        world(),
        actor("nurse-1", "nurse", None),
        NOISE,
        "toggle",
        NO,
    ),
    ("nurse, the door", world(), NURSE_1, DOOR, "unlock", NO),
    (
        "no person (shared account, no device)",
        world(),
        actor(None, "nurse"),
        NOISE,
        "toggle",
        NO,
    ),
    (
        "unknown person (unknown device)",
        world(),
        actor("10.0.0.7", "nurse"),
        NOISE,
        "toggle",
        NO,
    ),
    (
        "claimed role isn't the person's own",
        world(),
        actor("friend", "nurse"),
        NOISE,
        "toggle",
        NO,
    ),
    ("unknown role", world(), actor("nurse-1", "made-up"), NOISE, "toggle", NO),
    ("no role", world(), actor("nurse-1", None), NOISE, "toggle", NO),
    (
        "person with an unknown role",
        world(),
        actor("odd-role", "made-up"),
        NOISE,
        "toggle",
        NO,
    ),
    ("person without a role", world(), actor("no-role", None), NOISE, "toggle", NO),
    ("owner", world(), actor("owner", "admin"), NOISE, "toggle", NO),
    ("owner capped to nurse", world(), actor("owner", "nurse"), NOISE, "toggle", NO),
    (
        "no credential (long-lived token)",
        world(),
        actor("nurse-1", "nurse", signed_in_by=None),
        NOISE,
        "toggle",
        NO,
    ),
    ("a resident only looks", world(), actor("friend", "resident"), DOOR, "unlock", NO),
    ("a named resident, door, disarmed", world(), FAMILY, DOOR, "unlock", YES),
    ("a named resident, gate, disarmed", world(), FAMILY, GATE, "toggle", YES),
    *(
        (
            f"named resident, door, perimeter {s}",
            world(perimeter=s),
            FAMILY,
            DOOR,
            "unlock",
            NO,
        )
        for s in ("armed_home", "arming", "pending", "triggered", "unavailable", None)
    ),
    (
        "named resident, door from outside",
        world(),
        actor("family", "resident", "vpn"),
        DOOR,
        "unlock",
        NO,
    ),
    (
        "entrances off: even a granted door",
        world(entrances=False),
        FAMILY,
        DOOR,
        "unlock",
        NO,
    ),
    ("handyman, own account, password", world(), HANDYMAN, DOOR, "unlock", YES),
    (
        "handyman, own account, via welkom",
        world(),
        actor("handyman", "staff", from_account=True),
        DOOR,
        "unlock",
        NO,
    ),
    (
        "handyman by device only (copied MAC)",
        world(),
        actor("handyman", "staff", signed_in_by="password"),
        DOOR,
        "unlock",
        NO,
    ),
    (
        "nanny, like nurse, white noise",
        world(),
        actor("nanny", "staff"),
        NOISE,
        "toggle",
        YES,
    ),
    (
        "nanny, like nurse, from outside",
        world(),
        actor("nanny", "staff", "vpn"),
        NOISE,
        "toggle",
        NO,
    ),
    (
        "owner role missing from welkom",
        world(owner_role="made-up"),
        NURSE_1,
        NOISE,
        "toggle",
        NO,
    ),
    ("no owner role set", world(owner_role=""), NURSE_1, NOISE, "toggle", NO),
    (
        "no home networks configured",
        world(home_networks=frozenset()),
        NURSE_1,
        NOISE,
        "toggle",
        NO,
    ),
    ("malformed entity", world(), NURSE_1, "white_noise", "toggle", NO),
    ("empty service", world(), NURSE_1, NOISE, "", NO),
]

# name, raw entry, parses
PARSES: list[tuple[str, Any, bool]] = [
    ("the schema", NURSE[0], True),
    ("an unknown key", {**NURSE[0], "also": True}, False),
    ("an unknown where", {**NURSE[0], "where": "anywhere"}, False),
    ("an unknown when", {**NURSE[0], "when": "always"}, False),
    ("services not a list", {"do": {NOISE: "toggle"}}, False),
    ("a bad entity id", {"do": {"noise": ["toggle"]}}, False),
    ("see not a list", {"see": NURSERY_CAM}, False),
    ("not a mapping", ["see", NURSERY_CAM], False),
    ("empty like", {"like": ""}, False),
    ("just like", {"like": "nurse"}, True),
]

# name, entity, service, extra data, expected service data
DATA: list[tuple[str, str, str, Any, dict[str, Any]]] = [
    ("no extra data", NOISE, "toggle", None, {"entity_id": NOISE}),
    (
        "extra data, no fields listed",
        NOISE,
        "toggle",
        {"entity_id": DOOR, "brightness_pct": 50},
        {"entity_id": NOISE},
    ),
    (
        "a listed field within bounds",
        LIGHT,
        "turn_on",
        {"brightness_pct": 40, "flash": "long"},
        {"entity_id": LIGHT, "brightness_pct": 40},
    ),
    (
        "a listed field out of bounds",
        LIGHT,
        "turn_on",
        {"brightness_pct": 400},
        {"entity_id": LIGHT},
    ),
    (
        "a listed field of the wrong type",
        LIGHT,
        "turn_on",
        {"brightness_pct": True},
        {"entity_id": LIGHT},
    ),
    ("data not a mapping", LIGHT, "turn_on", ["x"], {"entity_id": LIGHT}),
]

PROXIES = [ip_network("10.0.0.2/32")]
FORGED = {
    grants.PERSON_HEADER: "owner",
    grants.ROLE_HEADER: "admin",
    grants.NETWORK_HEADER: "house",
}


def main() -> int:
    failed = 0

    def check(ok: bool, label: str) -> None:
        nonlocal failed
        print(f"{'PASS' if ok else 'FAIL'}: {label}")
        failed += not ok

    for name, w, a, entity_id, service, expected in DECISIONS:
        got = grants.decide(w, a, entity_id, service)
        check(got.allowed is expected, f"decide: {name} -> {got}")

    tinkerer = actor("tinkerer", "resident")
    for entity_id, services in ODD.items():
        got = grants.decide(world(), tinkerer, entity_id, services[0])
        check(
            got.reason == grants.NOT_BRIDGED,
            f"9. never bridged, even granted, entrances on: {entity_id} -> {got}",
        )

    for name, raw, expected in PARSES:
        got = grants.parse_one(raw) is not None
        check(got is expected, f"parse: {name} -> {got}")

    for name, entity_id, service, extra, expected in DATA:
        got = grants.service_data(entity_id, service, extra)
        check(got == expected, f"service data: {name} -> {got}")

    check(
        len(grants.parse([NURSE[0], {"where": "anywhere"}, "junk"])) == 1,
        "parse: a bad entry drops only itself",
    )

    loop = world().role_grants
    expanded = grants.expand(loop["loop-a"], loop)
    check(
        len(expanded) == 3 and not any(grant.do for grant in expanded),
        "expand: a like loop ends and grants nothing",
    )

    taps = grants.TapLedger(keep=60)
    check(taps.accept("tap-0001-aaaa", 0.0), "tap: a new tap is accepted")
    check(not taps.accept("tap-0001-aaaa", 1.0), "tap: the same tap again is refused")
    check(not taps.accept(None, 1.0), "tap: no tap id is refused")
    check(not taps.accept("short", 1.0), "tap: a too-short tap id is refused")

    check(
        grants.actor_from_request(FORGED, False, None, "welkom") is None,
        "headers: forged headers not from the proxy are ignored",
    )
    check(
        not grants.is_trusted_peer("203.0.113.9", PROXIES),
        "headers: an outside peer isn't the proxy",
    )
    check(not grants.is_trusted_peer(None, PROXIES), "headers: no peer isn't the proxy")
    check(grants.is_trusted_peer("10.0.0.2", PROXIES), "headers: the proxy is trusted")
    through = grants.actor_from_request(FORGED, True, "handyman", "password")
    check(
        through is not None
        and through.person == "handyman"
        and through.person_from_account,
        "headers: the account's person beats a person header",
    )
    odd = grants.actor_from_request({}, True, None, "token")
    check(
        odd is not None and odd.signed_in_by is None,
        "headers: an unknown sign-in kind counts as none",
    )

    policy = grants.policy(
        grants.parse(NURSE + RESIDENT), ["light", "camera", "sensor"]
    )
    entities = policy["entities"]
    reads = [*entities["domains"].values(), *entities["entity_ids"].values()]
    check(
        set(entities) == {"domains", "entity_ids"}
        and set(entities["domains"]) == {"light", "sensor"}
        and set(entities["entity_ids"]) == {NURSERY_CAM, DOOR_CAM}
        and all(read == {"read": True} for read in reads),
        "policy: read all but cameras, cameras only as granted, control nothing",
    )

    check(
        grants.password_only([{"see": [DOOR_CAM], "sign_in": "password"}]),
        "password only: an entry asking for it",
    )
    check(
        grants.password_only(
            [{"like": "nurse"}, {**AT_THE_DOOR, "sign_in": "password"}]
        ),
        "password only: any one of the person's entries is enough",
    )
    check(
        not grants.password_only([{"like": "nurse"}])
        and not grants.password_only(None)
        and not grants.password_only([]),
        "password only: no entry asks, or no grants at all",
    )
    check(
        grants.password_only([{**AT_THE_DOOR, "sign_in": "pasword"}])
        and grants.password_only([{**AT_THE_DOOR, "sign_in": None}])
        and grants.password_only([{"sign_in": "password", "wher": "home"}]),
        "password only: a typo, an empty value or a broken entry still asks it",
    )
    check(
        not grants.parse([{**AT_THE_DOOR, "sign_in": "pasword"}]),
        "password only: ... while such an entry still grants nothing",
    )
    check(
        grants.password_only([], "password") and grants.password_only(None, "welkom"),
        "password only: the old person-level sign_in counts too",
    )
    check(
        not grants.password_only([{"like": "nurse"}], None),
        "password only: one reached through like doesn't",
    )

    print(f"\n{failed} failed" if failed else "\nall passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
