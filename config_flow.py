"""Config flow for the Welkom integration."""

from __future__ import annotations

import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.components.device_tracker import DOMAIN as DEVICE_TRACKER_DOMAIN
from homeassistant.config_entries import (
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ID, CONF_URL
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import EntitySelector, EntitySelectorConfig

from .const import (
    CONF_ALLOW_BYPASS_LOGIN,
    CONF_AUTH_ENABLED,
    CONF_BRIDGE_APPLY_GROUPS,
    CONF_BRIDGE_ENTRANCES,
    CONF_BRIDGE_HOME_NETWORKS,
    CONF_BRIDGE_OWNER_ROLE,
    CONF_BRIDGE_PERIMETER,
    CONF_BRIDGE_TARGET,
    CONF_BRIDGE_TOKEN,
    CONF_BRIDGE_USERS,
    CONF_CREATE_ENTITIES,
    CONF_DEFAULT_USER,
    CONF_HOME_ID,
    CONF_PERSON_GPS_TRACKERS,
    CONF_PERSON_USERS,
    CONF_REQUIRE_FULL_ROLE,
    CONF_ROLE_REQUIRES_PERSON,
    CONF_ROLE_USERS,
    DEFAULT_ALLOW_BYPASS_LOGIN,
    DEFAULT_AUTH_ENABLED,
    DEFAULT_CREATE_ENTITIES,
    DEFAULT_REQUIRE_FULL_ROLE,
    DEFAULT_ROLE_REQUIRES_PERSON,
    DOMAIN,
)

# Sentinel option meaning "no explicit mapping — fall through to the next step
# of the resolution chain". Empty string so it round-trips cleanly through vol.
_UNMAPPED = ""

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ID): str,
        vol.Required(CONF_URL): str,
        vol.Optional(CONF_HOME_ID): str,
    }
)

STEP_RECONFIGURE_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_URL): str,
        vol.Optional(CONF_HOME_ID): str,
    }
)


async def validate_input(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Validate the user input by connecting to the Welkom API."""
    session = async_get_clientsession(hass)
    url = data[CONF_URL].rstrip("/")

    try:
        async with session.get(f"{url}/api/homes") as response:
            response.raise_for_status()
    except (aiohttp.ClientError, TimeoutError) as err:
        raise CannotConnect from err

    return {"title": data[CONF_ID]}


class WelkomConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Welkom."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_ID])
            self._abort_if_unique_id_configured()

            try:
                info = await validate_input(self.hass, user_input)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                return self.async_create_entry(title=info["title"], data=user_input)

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_DATA_SCHEMA, errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: Any) -> WelkomOptionsFlow:
        """Return the options flow (auth routing + person/role -> user map)."""
        return WelkomOptionsFlow()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration of an existing entry."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                await validate_input(self.hass, {**entry.data, **user_input})
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates=user_input,
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                data_schema=STEP_RECONFIGURE_DATA_SCHEMA,
                suggested_values={
                    CONF_URL: entry.data[CONF_URL],
                    CONF_HOME_ID: entry.data.get(CONF_HOME_ID),
                },
            ),
            errors=errors,
        )


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""


class WelkomOptionsFlow(OptionsFlow):
    """Options: phone trackers per person, auth routing, people/roles -> HA users."""

    def __init__(self) -> None:
        """Initialise the accumulated options and per-step key maps."""
        self._options: dict[str, Any] = {}
        # display label -> welkom id, rebuilt each step so submitted form keys
        # (which are labels, for a readable UI) map back to welkom ids.
        self._person_keys: dict[str, str] = {}
        self._role_keys: dict[str, str] = {}

    async def _user_labels(self) -> dict[str, str]:
        """Return {HA user id: display name} for real, active users."""
        users = await self.hass.auth.async_get_users()
        return {
            user.id: (user.name or user.id)
            for user in users
            if user.is_active and not user.system_generated
        }

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """General auth-routing settings, then the person map."""
        users = await self._user_labels()
        current = self.config_entry.options

        if user_input is not None:
            self._options[CONF_CREATE_ENTITIES] = user_input[CONF_CREATE_ENTITIES]
            self._options[CONF_AUTH_ENABLED] = user_input[CONF_AUTH_ENABLED]
            self._options[CONF_ALLOW_BYPASS_LOGIN] = user_input[CONF_ALLOW_BYPASS_LOGIN]
            self._options[CONF_REQUIRE_FULL_ROLE] = user_input[CONF_REQUIRE_FULL_ROLE]
            self._options[CONF_ROLE_REQUIRES_PERSON] = user_input[
                CONF_ROLE_REQUIRES_PERSON
            ]
            self._options[CONF_DEFAULT_USER] = user_input.get(CONF_DEFAULT_USER, "")
            return await self.async_step_locations()

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_CREATE_ENTITIES,
                    default=current.get(CONF_CREATE_ENTITIES, DEFAULT_CREATE_ENTITIES),
                ): bool,
                vol.Required(
                    CONF_AUTH_ENABLED,
                    default=current.get(CONF_AUTH_ENABLED, DEFAULT_AUTH_ENABLED),
                ): bool,
                vol.Required(
                    CONF_ALLOW_BYPASS_LOGIN,
                    default=current.get(
                        CONF_ALLOW_BYPASS_LOGIN, DEFAULT_ALLOW_BYPASS_LOGIN
                    ),
                ): bool,
                vol.Required(
                    CONF_REQUIRE_FULL_ROLE,
                    default=current.get(
                        CONF_REQUIRE_FULL_ROLE, DEFAULT_REQUIRE_FULL_ROLE
                    ),
                ): bool,
                vol.Required(
                    CONF_ROLE_REQUIRES_PERSON,
                    default=current.get(
                        CONF_ROLE_REQUIRES_PERSON, DEFAULT_ROLE_REQUIRES_PERSON
                    ),
                ): bool,
                vol.Optional(
                    CONF_DEFAULT_USER,
                    default=current.get(CONF_DEFAULT_USER, _UNMAPPED),
                ): vol.In({_UNMAPPED: "— none —", **users}),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)

    def _person_labels(self) -> tuple[dict[str, str], bool]:
        """Return {display label: welkom person id} and whether welkom answered.

        Labels make the form readable; the map turns submitted keys back into
        ids. "Welkom has no people" and "we couldn't ask welkom" both arrive as
        an empty map — the flag tells them apart, because only the first is a
        reason to clear an existing mapping.
        """
        coordinator = getattr(self.config_entry, "runtime_data", None)
        known_people = getattr(coordinator, "people", None)
        people = list(known_people.values()) if known_people else []

        labels: dict[str, str] = {}
        for person in people:
            label = person.display_name
            if label in labels:
                label = f"{person.display_name} ({person.id})"
            labels[label] = person.id
        return labels, known_people is not None

    async def async_step_locations(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """One phone device tracker per welkom person.

        The person's welkom tracker then carries the phone's position while
        they're out, and lets a fresh fix overrule a lingering network
        placement — see ``device_tracker.WelkomTracker``.
        """
        current: dict[str, str] = self.config_entry.options.get(
            CONF_PERSON_GPS_TRACKERS, {}
        )
        self._person_keys, people_known = self._person_labels()

        if user_input is not None:
            mapping = {
                self._person_keys[label]: entity_id
                for label, entity_id in user_input.items()
                if label in self._person_keys and entity_id
            }
            self._options[CONF_PERSON_GPS_TRACKERS] = mapping
            return await self.async_step_people()

        if not self._person_keys:
            if not people_known:
                _LOGGER.warning(
                    "Welkom people are unavailable; keeping the existing phone trackers"
                )
            self._options[CONF_PERSON_GPS_TRACKERS] = {} if people_known else current
            return await self.async_step_people()

        schema = vol.Schema(
            {
                vol.Optional(label): EntitySelector(
                    EntitySelectorConfig(domain=DEVICE_TRACKER_DOMAIN)
                )
                for label in self._person_keys
            }
        )
        return self.async_show_form(
            step_id="locations",
            data_schema=self.add_suggested_values_to_schema(
                schema,
                {
                    label: current[person_id]
                    for label, person_id in self._person_keys.items()
                    if person_id in current
                },
            ),
        )

    async def async_step_people(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """One HA-user dropdown per welkom person (auto-identified login)."""
        users = await self._user_labels()
        current: dict[str, str] = self.config_entry.options.get(CONF_PERSON_USERS, {})
        self._person_keys, people_known = self._person_labels()

        if user_input is not None:
            mapping = {
                self._person_keys[label]: user_id
                for label, user_id in user_input.items()
                if label in self._person_keys and user_id
            }
            self._options[CONF_PERSON_USERS] = mapping
            return await self.async_step_roles()

        if not self._person_keys:
            # Clearing on "couldn't ask welkom" would throw away hand-built
            # person mappings because welkom happened to be down when options
            # opened; only clear when welkom actually said there is nobody.
            if not people_known:
                _LOGGER.warning(
                    "Welkom people are unavailable; keeping the existing person mapping"
                )
            self._options[CONF_PERSON_USERS] = {} if people_known else current
            return await self.async_step_roles()

        options = {_UNMAPPED: "— fall back to role —", **users}
        schema = vol.Schema(
            {
                vol.Optional(label, default=current.get(person_id, _UNMAPPED)): vol.In(
                    options
                )
                for label, person_id in self._person_keys.items()
            }
        )
        return self.async_show_form(step_id="people", data_schema=schema)

    async def async_step_roles(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """One HA-user dropdown per welkom role (shared fallback account)."""
        coordinator = getattr(self.config_entry, "runtime_data", None)
        known_roles = getattr(coordinator, "roles", None)
        roles = list(known_roles) if known_roles else []
        users = await self._user_labels()
        current: dict[str, str] = self.config_entry.options.get(CONF_ROLE_USERS, {})

        self._role_keys = {}
        for role in roles:
            label = role.display_name
            if label in self._role_keys:
                label = f"{role.display_name} ({role.id})"
            self._role_keys[label] = role.id

        if user_input is not None:
            mapping = {
                self._role_keys[label]: user_id
                for label, user_id in user_input.items()
                if label in self._role_keys and user_id
            }
            self._options[CONF_ROLE_USERS] = mapping
            return await self.async_step_bridge()

        if not self._role_keys:
            # Same distinction as the people step: only clear when welkom
            # actually told us there is nothing to map.
            if known_roles is None:
                _LOGGER.warning(
                    "Welkom roles are unavailable; keeping the existing role mapping"
                )
            self._options[CONF_ROLE_USERS] = {} if known_roles is not None else current
            return await self.async_step_bridge()

        options = {_UNMAPPED: "— use default —", **users}
        schema = vol.Schema(
            {
                vol.Optional(label, default=current.get(role_id, _UNMAPPED)): vol.In(
                    options
                )
                for label, role_id in self._role_keys.items()
            }
        )
        return self.async_show_form(step_id="roles", data_schema=schema)

    async def async_step_bridge(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The bridge (bridge.py): every part refuses until set."""
        users = await self._user_labels()
        current = self.config_entry.options
        coordinator = getattr(self.config_entry, "runtime_data", None)
        roles = {
            role.id: role.display_name
            for role in getattr(coordinator, "roles", None) or []
        }
        if user_input is not None:
            networks = str(user_input.get(CONF_BRIDGE_HOME_NETWORKS, ""))
            self._options.update(
                {
                    CONF_BRIDGE_USERS: list(user_input.get(CONF_BRIDGE_USERS, [])),
                    CONF_BRIDGE_OWNER_ROLE: user_input.get(CONF_BRIDGE_OWNER_ROLE, ""),
                    CONF_BRIDGE_HOME_NETWORKS: [
                        n.strip() for n in networks.split(",") if n.strip()
                    ],
                    CONF_BRIDGE_PERIMETER: user_input.get(CONF_BRIDGE_PERIMETER, ""),
                    CONF_BRIDGE_ENTRANCES: user_input[CONF_BRIDGE_ENTRANCES],
                    CONF_BRIDGE_APPLY_GROUPS: user_input[CONF_BRIDGE_APPLY_GROUPS],
                    CONF_BRIDGE_TARGET: user_input.get(CONF_BRIDGE_TARGET, ""),
                    # Blank keeps the stored token: the form never shows it.
                    CONF_BRIDGE_TOKEN: user_input.get(CONF_BRIDGE_TOKEN)
                    or current.get(CONF_BRIDGE_TOKEN, ""),
                }
            )
            return self.async_create_entry(title="", data=self._options)
        owner = current.get(CONF_BRIDGE_OWNER_ROLE, _UNMAPPED)
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_BRIDGE_USERS,
                    default=[
                        u for u in current.get(CONF_BRIDGE_USERS, []) if u in users
                    ],
                ): cv.multi_select(users),
                vol.Optional(
                    CONF_BRIDGE_OWNER_ROLE,
                    default=owner if owner in roles else _UNMAPPED,
                ): vol.In({_UNMAPPED: "none: the bridge refuses", **roles}),
                vol.Optional(
                    CONF_BRIDGE_HOME_NETWORKS,
                    default=", ".join(current.get(CONF_BRIDGE_HOME_NETWORKS, [])),
                ): str,
                vol.Optional(
                    CONF_BRIDGE_PERIMETER,
                    description={
                        "suggested_value": current.get(CONF_BRIDGE_PERIMETER) or None
                    },
                ): EntitySelector(EntitySelectorConfig(domain="alarm_control_panel")),
                vol.Required(
                    CONF_BRIDGE_ENTRANCES,
                    default=current.get(CONF_BRIDGE_ENTRANCES, False),
                ): bool,
                vol.Required(
                    CONF_BRIDGE_APPLY_GROUPS,
                    default=current.get(CONF_BRIDGE_APPLY_GROUPS, False),
                ): bool,
                vol.Optional(
                    CONF_BRIDGE_TARGET, default=current.get(CONF_BRIDGE_TARGET, "")
                ): str,
                vol.Optional(CONF_BRIDGE_TOKEN): str,
            }
        )
        return self.async_show_form(step_id="bridge", data_schema=schema)
