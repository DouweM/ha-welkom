"""Standalone checks for welkom auth field-chain resolution.

Run with ``uv run python tests/check_resolution.py``. Not a pytest module: the
integration is content-in-root (an ``__init__.py`` at the repo root), which makes
pytest try to import the whole package — and Home Assistant — just to collect a
test here. ``const.py`` has no Home Assistant or relative imports, so it is
loaded directly by path and its pure resolver exercised in isolation.
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys

_CONST_PATH = pathlib.Path(__file__).resolve().parent.parent / "const.py"
_spec = importlib.util.spec_from_file_location("welkom_const", _CONST_PATH)
assert _spec and _spec.loader
const = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(const)

resolve = const.resolve_mapped_user_id
trust = const.person_trust
PERSON = const.WELKOM_FIELD_HEADERS["person"]
ROLE = const.WELKOM_FIELD_HEADERS["role"]

CONFIG = {
    const.CONF_PERSON_USERS: {"douwe": "user-douwe-owner", "belem": "user-belem"},
    const.CONF_ROLE_USERS: {
        "parent": "user-parent-shared",
        "staff": "user-staff",
        "resident": "user-resident",
    },
    const.CONF_DEFAULT_USER: "user-default",
}

# name, config, headers, person_trusted, expected
CASES: list[tuple[str, dict, dict, bool, str | None]] = [
    (
        "trusted person wins over role",
        CONFIG,
        {PERSON: "douwe", ROLE: "admin"},
        True,
        "user-douwe-owner",
    ),
    (
        "unmapped person -> role",
        CONFIG,
        {PERSON: "araceli", ROLE: "staff"},
        True,
        "user-staff",
    ),
    ("no person header -> role", CONFIG, {ROLE: "resident"}, True, "user-resident"),
    (
        "nothing mapped -> default",
        CONFIG,
        {PERSON: "ghost", ROLE: "x"},
        True,
        "user-default",
    ),
    ("no headers -> default", CONFIG, {}, True, "user-default"),
    (
        "blank person value ignored",
        CONFIG,
        {PERSON: "  ", ROLE: "staff"},
        True,
        "user-staff",
    ),
    (
        "no match, no default -> None",
        {
            const.CONF_PERSON_USERS: {},
            const.CONF_ROLE_USERS: {},
            const.CONF_DEFAULT_USER: "",
        },
        {PERSON: "ghost", ROLE: "x"},
        True,
        None,
    ),
    # Security gate: a downgraded person (capped below their assigned role) is
    # NOT trusted, so person map is skipped and resolution falls to the role.
    # Douwe (admin) spoofed onto residents (capped parent) -> shared Parent
    # account, never his owner account.
    (
        "downgraded person -> role account, not owner",
        CONFIG,
        {PERSON: "douwe", ROLE: "parent"},
        False,
        "user-parent-shared",
    ),
    (
        "downgraded person, no role map -> default",
        CONFIG,
        {PERSON: "douwe", ROLE: "visitor"},
        False,
        "user-default",
    ),
    # Why "fall back to the role" is not inherently the safe direction: here the
    # person's own account is the *less* privileged one, so an untrusted person
    # is handed an account with more access than their own, not less. Nothing
    # should reach this state by accident — see the trust cases below.
    (
        "untrusted person can land on a MORE privileged role account",
        {
            const.CONF_PERSON_USERS: {"intern": "user-intern-limited"},
            const.CONF_ROLE_USERS: {"resident": "user-resident-admin"},
            const.CONF_DEFAULT_USER: "",
        },
        {PERSON: "intern", ROLE: "resident"},
        False,
        "user-resident-admin",
    ),
]

# The role map only serves people welkom knows. An unknown device on the
# residents WiFi arrives as role "resident" with its IP as the person id; a
# registered guest without an account of their own arrives as the same role.
# name, config, headers, person_known, expected
KNOWN_CASES: list[tuple[str, dict, dict, bool, str | None]] = [
    (
        "known person without an account -> role",
        CONFIG,
        {PERSON: "mom", ROLE: "resident"},
        True,
        "user-resident",
    ),
    (
        "unknown device -> skips role, default",
        CONFIG,
        {PERSON: "10.3.30.131", ROLE: "resident"},
        False,
        "user-default",
    ),
    (
        "unknown device, no default -> None",
        {**CONFIG, const.CONF_DEFAULT_USER: ""},
        {PERSON: "10.3.30.131", ROLE: "resident"},
        False,
        None,
    ),
    (
        "no person header -> skips role",
        {**CONFIG, const.CONF_DEFAULT_USER: ""},
        {ROLE: "resident"},
        False,
        None,
    ),
    (
        "unknown device, option off -> role",
        {**CONFIG, const.CONF_ROLE_REQUIRES_PERSON: False},
        {PERSON: "10.3.30.131", ROLE: "resident"},
        False,
        "user-resident",
    ),
]

KNOWN = const.WELKOM_FIELD_HEADERS["known"]

# name, headers, person_in_people, expected
IDENTITY_CASES: list[tuple[str, dict, bool, bool]] = [
    ("person welkom has", {PERSON: "belem", KNOWN: "true"}, True, True),
    (
        "unknown device's IP as person",
        {PERSON: "10.3.30.131", KNOWN: "false"},
        False,
        False,
    ),
    # The person id decides when there is one: a known header can't vouch for
    # a person welkom doesn't have.
    (
        "person welkom lacks, known header",
        {PERSON: "ghost", KNOWN: "true"},
        False,
        False,
    ),
    ("known device with no person", {ROLE: "staff", KNOWN: "true"}, False, True),
    ("known header in another case", {ROLE: "staff", KNOWN: "True"}, False, True),
    ("unknown device with no person", {ROLE: "resident", KNOWN: "false"}, False, False),
    ("no headers at all", {}, False, False),
]

# A person whose own grants ask for a password sign-in: never signed in by
# welkom, not into their own account and not into the role's.
# name, config, headers, person_trusted, password_only, expected
PASSWORD_CASES: list[tuple[str, dict, dict, bool, bool, str | None]] = [
    (
        "password-only person, mapped -> no account",
        {**CONFIG, const.CONF_PERSON_USERS: {"handyman": "user-handyman"}},
        {PERSON: "handyman", ROLE: "staff"},
        True,
        True,
        None,
    ),
    (
        "password-only person, network downgraded -> not the role's either",
        {**CONFIG, const.CONF_PERSON_USERS: {"handyman": "user-handyman"}},
        {PERSON: "handyman", ROLE: "visitor"},
        False,
        True,
        None,
    ),
    (
        "password-only person, unmapped -> no account, not the default",
        CONFIG,
        {PERSON: "handyman", ROLE: "staff"},
        True,
        True,
        None,
    ),
    (
        "everyone else unchanged",
        {**CONFIG, const.CONF_PERSON_USERS: {"sam": "user-sam"}},
        {PERSON: "sam", ROLE: "staff"},
        True,
        False,
        "user-sam",
    ),
    (
        "no person header: the flag can't apply",
        CONFIG,
        {ROLE: "staff"},
        True,
        True,
        "user-staff",
    ),
]

# A password-only person's account, shared with a role or another person:
# welkom must sign nobody into it, or Home Assistant refuses the session it
# makes on every refresh and the browser goes round in a loop.
SHARED = {
    const.CONF_PERSON_USERS: {"sam": "user-shared", "kim": "user-kim"},
    const.CONF_ROLE_USERS: {"staff": "user-shared"},
}
PASSWORD_ONLY = {"sam"}
# name, user_id, expected
SHARED_CASES: list[tuple[str, str | None, bool]] = [
    ("role account that is also a password-only person's", "user-shared", True),
    ("another person's own account", "user-kim", False),
    ("no account resolved", None, False),
    ("an account nobody is mapped to", "user-other", False),
]

# Fails closed with require_full_role off too (person_trusted True), with
# role_requires_person off and a default user set: a person id with welkom's
# people not loaded, or a mapped person welkom doesn't have, gets no account.
LOOSE = {
    const.CONF_PERSON_USERS: {"sam": "user-sam"},
    const.CONF_ROLE_USERS: {"staff": "user-staff"},
    const.CONF_DEFAULT_USER: "user-default",
    const.CONF_REQUIRE_FULL_ROLE: False,
    const.CONF_ROLE_REQUIRES_PERSON: False,
}
# name, headers, people_loaded, person_in_people, expected
PEOPLE_CASES: list[tuple[str, dict, bool, bool, str | None]] = [
    (
        "people not loaded, mapped person -> no account",
        {PERSON: "sam", ROLE: "staff"},
        False,
        False,
        None,
    ),
    (
        "people not loaded, unmapped person -> not role, not default",
        {PERSON: "kim", ROLE: "staff"},
        False,
        False,
        None,
    ),
    (
        "mapped person missing from welkom -> no account",
        {PERSON: "sam", ROLE: "staff"},
        True,
        False,
        None,
    ),
    (
        "mapped person welkom has -> their account",
        {PERSON: "sam", ROLE: "staff"},
        True,
        True,
        "user-sam",
    ),
    (
        "unknown device, people loaded -> unchanged (role)",
        {PERSON: "192.0.2.7", ROLE: "staff"},
        True,
        False,
        "user-staff",
    ),
    (
        "no person header, people not loaded -> role as before",
        {ROLE: "staff"},
        False,
        False,
        "user-staff",
    ),
    (
        "no headers, people not loaded -> default as before",
        {},
        False,
        False,
        "user-default",
    ),
]

FULL_ROLE = {const.CONF_REQUIRE_FULL_ROLE: True}

# name, config, headers, assigned_role, people_known, expected
TRUST_CASES: list[tuple[str, dict, dict, str | None, bool, bool | None]] = [
    (
        "capped role matches assigned -> trusted",
        FULL_ROLE,
        {PERSON: "douwe", ROLE: "admin"},
        "admin",
        True,
        True,
    ),
    (
        "network downgraded the person -> not trusted",
        FULL_ROLE,
        {PERSON: "douwe", ROLE: "parent"},
        "admin",
        True,
        False,
    ),
    (
        "person welkom has never heard of -> not trusted",
        FULL_ROLE,
        {PERSON: "ghost", ROLE: "parent"},
        None,
        True,
        False,
    ),
    # The fix: an outage is not a downgrade. Returning False here would send the
    # request to the role map, which the case above shows can be an escalation.
    (
        "welkom people unavailable -> undecidable, not 'downgraded'",
        FULL_ROLE,
        {PERSON: "douwe", ROLE: "parent"},
        None,
        False,
        None,
    ),
    (
        "no person header -> nothing to gate, even with people unavailable",
        FULL_ROLE,
        {ROLE: "resident"},
        None,
        False,
        True,
    ),
    (
        "gate disabled -> always trusted",
        {const.CONF_REQUIRE_FULL_ROLE: False},
        {PERSON: "douwe", ROLE: "visitor"},
        None,
        False,
        True,
    ),
]


def main() -> int:
    """Run every case; return 0 on success, 1 otherwise."""
    failed = 0
    for name, config, headers, person_trusted, expected in CASES:
        got = resolve(config, headers, person_trusted)
        ok = got == expected
        print(f"{'PASS' if ok else 'FAIL'}: {name} -> {got!r}")
        if not ok:
            print(f"      expected {expected!r}")
            failed += 1

    for name, config, headers, known, expected in KNOWN_CASES:
        got = resolve(config, headers, True, known)
        ok = got == expected
        print(f"{'PASS' if ok else 'FAIL'}: known: {name} -> {got!r}")
        if not ok:
            print(f"      expected {expected!r}")
            failed += 1

    for name, headers, in_people, expected in IDENTITY_CASES:
        got = const.identity_known(headers, in_people)
        ok = got is expected
        print(f"{'PASS' if ok else 'FAIL'}: identity: {name} -> {got!r}")
        if not ok:
            print(f"      expected {expected!r}")
            failed += 1

    for name, config, headers, assigned, known, expected in TRUST_CASES:
        got = trust(config, headers, assigned, known)
        ok = got is expected
        print(f"{'PASS' if ok else 'FAIL'}: trust: {name} -> {got!r}")
        if not ok:
            print(f"      expected {expected!r}")
            failed += 1

    for name, config, headers, trusted, password_only, expected in PASSWORD_CASES:
        got = resolve(
            config, headers, trusted, True, person_password_only=password_only
        )
        ok = got == expected
        print(f"{'PASS' if ok else 'FAIL'}: password: {name} -> {got!r}")
        if not ok:
            print(f"      expected {expected!r}")
            failed += 1

    for name, headers, loaded, in_people, expected in PEOPLE_CASES:
        got = resolve(
            LOOSE,
            headers,
            True,
            in_people,
            people_loaded=loaded,
            person_in_people=in_people,
        )
        ok = got == expected
        print(f"{'PASS' if ok else 'FAIL'}: people: {name} -> {got!r}")
        if not ok:
            print(f"      expected {expected!r}")
            failed += 1

    # The role account resolves as before; the provider then drops it.
    staff = resolve(SHARED, {PERSON: "kim-ip", ROLE: "staff"}, True, True)
    for name, user_id, expected in SHARED_CASES:
        got = const.password_only_account(
            SHARED, user_id, lambda person: person in PASSWORD_ONLY
        )
        ok = got is expected
        print(f"{'PASS' if ok else 'FAIL'}: shared: {name} -> {got!r}")
        if not ok:
            print(f"      expected {expected!r}")
            failed += 1
    ok = staff == "user-shared" and const.password_only_account(
        SHARED, staff, lambda person: person in PASSWORD_ONLY
    )
    print(
        f"{'PASS' if ok else 'FAIL'}: shared: a staff member resolves to it, then gets none"
    )
    failed += not ok

    total = (
        len(CASES)
        + len(KNOWN_CASES)
        + len(IDENTITY_CASES)
        + len(TRUST_CASES)
        + len(PASSWORD_CASES)
        + len(PEOPLE_CASES)
        + len(SHARED_CASES)
        + 1
    )
    print(f"\n{total - failed}/{total} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
