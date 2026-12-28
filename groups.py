"""Permission groups on the shared instance, built from welkom's grants.

With ``bridge_apply_groups`` on, every account the sign-in maps name for a
person or role below the owner role gets one group of its own, made from its
grants by ``grants.policy``: it reads the entities of every domain but cameras,
cameras only where a grant names them, and controls nothing, since actions go
through the bridge. Owners, admins, system users and the accounts of people at
the owner role or above are never touched; without an owner role nothing is.

Home Assistant has no public API for groups with a policy, so this writes the
auth store's groups directly, the way core loads them from storage. A policy
doesn't stop an integration from acting on a call before Home Assistant checks
it: an instance that mirrors another one's entities forwards their service
calls first. So these groups limit what the shared instance shows, and the
main instance's own account for the mirror, made read-only, limits what it
does.
"""

from __future__ import annotations

from collections import defaultdict
import logging
from typing import Any

from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.auth.models import Group
from homeassistant.core import HomeAssistant

from . import grants
from .const import CONF_BRIDGE_OWNER_ROLE, CONF_PERSON_USERS, CONF_ROLE_USERS
from .coordinator import WelkomCoordinator

_LOGGER = logging.getLogger(__name__)

GROUP_PREFIX = "welkom-"


def account_grants(
    coordinator: WelkomCoordinator, options: dict[str, Any]
) -> dict[str, list[grants.Grant]] | None:
    """Each bridged account's grants, or None when welkom isn't loaded or no
    owner role is set."""
    if coordinator.people is None or coordinator.roles is None:
        return None
    order = [role.id for role in coordinator.roles]
    owner = options.get(CONF_BRIDGE_OWNER_ROLE) or ""
    if owner not in order:
        return None

    def bridged(role_id: str | None) -> bool:
        return (
            role_id is not None
            and role_id in order
            and order.index(role_id) < order.index(owner)
        )

    role_grants = {
        role.id: grants.parse(role.attrs.homeassistant.grants)
        for role in coordinator.roles
    }
    out: dict[str, list[grants.Grant]] = defaultdict(list)
    for role_id, user_id in options.get(CONF_ROLE_USERS, {}).items():
        if bridged(role_id):
            out[user_id] += grants.expand(role_grants.get(role_id, ()), role_grants)
    for person_id, user_id in options.get(CONF_PERSON_USERS, {}).items():
        person = coordinator.people.get(person_id)
        if person is None or not bridged(person.role_id):
            continue
        own = grants.parse(person.attrs.homeassistant.grants)
        out[user_id] += grants.expand(own, role_grants)
        out[user_id] += grants.expand(
            role_grants.get(person.role_id or "", ()), role_grants
        )
    return dict(out)


async def async_apply_groups(
    hass: HomeAssistant, coordinator: WelkomCoordinator, options: dict[str, Any]
) -> None:
    """Give every bridged account its own group from its grants."""
    per_account = account_grants(coordinator, options)
    if per_account is None:
        _LOGGER.warning(
            "Welkom people or the owner role are unavailable; not changing groups"
        )
        return
    domains = {state.domain for state in hass.states.async_all()}
    store = hass.auth._store
    groups: dict[str, Group] = store._groups
    for user_id, account in per_account.items():
        user = await hass.auth.async_get_user(user_id)
        if user is None or user.system_generated or user.is_owner:
            continue
        if any(group.id == GROUP_ID_ADMIN for group in user.groups):
            continue
        group_id = f"{GROUP_PREFIX}{user_id}"
        policy = grants.policy(account, domains)
        group = groups.get(group_id)
        if group is None:
            groups[group_id] = Group(
                id=group_id,
                name=f"Welkom: {user.name or user_id}",
                policy=policy,  # type: ignore[arg-type]
                system_generated=False,
            )
        else:
            group.policy = policy  # type: ignore[assignment]
        await hass.auth.async_update_user(user, group_ids=[group_id])
        invalidate = getattr(user, "invalidate_cache", None)
        if callable(invalidate):
            invalidate()
        _LOGGER.info("Welkom group set for %s", user.name or user_id)
    store._async_schedule_save()
