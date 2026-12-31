"""The Welkom integration."""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ID, CONF_URL, Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.typing import ConfigType

from .actions import Candidate, usable
from .auth import (
    DATA_AUTH_INJECTED,
    async_setup_welkom_auth,
    async_update_welkom_auth,
)
from .bridge import async_setup_bridge
from .changes import follow_changes
from .client import WelkomClient, WelkomRefused
from .const import (
    CONF_ALLOW_BYPASS_LOGIN,
    CONF_AUTH_ENABLED,
    CONF_BRIDGE_APPLY_GROUPS,
    CONF_CREATE_ENTITIES,
    CONF_DEFAULT_USER,
    CONF_HOME_ID,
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
    FRONTEND_SCRIPT_URL,
    FRONTEND_SCRIPT_VERSION,
    MAP_IMAGE_SCRIPT_URL,
    TIMINGS_SCRIPT_URL,
    TIMINGS_SCRIPT_VERSION,
)
from .coordinator import WelkomConfigEntry, WelkomCoordinator
from .gazetteer_store import async_setup_gazetteer
from .groups import async_apply_groups
from .images import WelkomImageView
from .ping import WelkomPingView

DATA_IMAGES_REGISTERED = "images_registered"

_PLATFORMS: list[Platform] = [
    Platform.DEVICE_TRACKER,
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
]


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

DATA_SHARED_REGISTERED = "shared_registered"


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register welkom's actions as soon as the integration loads.

    Not in async_setup_entry: there they only appeared once the first fetch
    from welkom had succeeded, so an automation that ran at start before that
    (welkom slow or unreachable) found no action and left a repair behind.
    """
    _async_register_actions(hass)
    return True


@callback
def _coordinators(hass: HomeAssistant, *, writes: bool) -> list[WelkomCoordinator]:
    """The coordinators an action may use; see actions.py."""
    candidates: list[Candidate[WelkomCoordinator]] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        coordinator = getattr(entry, "runtime_data", None)
        candidates.append(
            Candidate(
                loaded=entry.state is ConfigEntryState.LOADED,
                entities=bool(
                    entry.options.get(CONF_CREATE_ENTITIES, DEFAULT_CREATE_ENTITIES)
                ),
                coordinator=coordinator
                if isinstance(coordinator, WelkomCoordinator)
                else None,
            )
        )
    try:
        return usable(candidates, writes=writes)
    except LookupError as err:
        raise HomeAssistantError(str(err)) from err


@callback
def _async_register_actions(hass: HomeAssistant) -> None:
    """welkom's actions, registered once; each acts on the loaded entries."""

    async def _handle_refresh(call: ServiceCall) -> None:
        for coordinator in _coordinators(hass, writes=False):
            await coordinator.async_request_refresh()

    hass.services.async_register(DOMAIN, "refresh", _handle_refresh)

    async def _handle_set_device_suspended(call: ServiceCall) -> None:
        """Suspend/unsuspend a device's current-device activity in welkom.

        Wire this to real-world device state — e.g. suspend the MacBook when
        its companion app's Active sensor turns off — so a device that keeps
        rendering dashboards while nobody is at it can't hold the slot.
        """
        device = call.data["device"]
        suspended = call.data.get("suspended", True)
        for coordinator in _coordinators(hass, writes=True):
            try:
                await coordinator.client.set_device_suspended(device, suspended)
            except (aiohttp.ClientError, TimeoutError, ValueError) as e:
                raise HomeAssistantError(f"Couldn't reach welkom: {e}") from e
            await coordinator.async_request_refresh()

    hass.services.async_register(
        DOMAIN, "set_device_suspended", _handle_set_device_suspended
    )

    async def _handle_report_sighting(call: ServiceCall) -> ServiceResponse:
        """Tell welkom a person was seen in a room, e.g. by a door credential.

        Sent by the integration so it goes with the integration's own access
        to welkom. Raises with welkom's status and reason when it refuses, so
        a failure shows in the calling automation's trace."""
        home_id = call.data.get("home")
        at = call.data.get("at")
        for coordinator in _coordinators(hass, writes=True):
            home = home_id or coordinator.home.id
            try:
                homes = await coordinator.client.homes
            except (aiohttp.ClientError, TimeoutError, ValueError) as e:
                raise HomeAssistantError(f"Couldn't reach welkom: {e}") from e
            if home not in homes:
                continue
            try:
                sighting = await coordinator.client.report_sighting(
                    home,
                    call.data["person"],
                    call.data["room"],
                    at if at is not None else time.time(),
                    call.data["source"],
                )
            except WelkomRefused as e:
                raise HomeAssistantError(str(e)) from e
            except (aiohttp.ClientError, TimeoutError) as e:
                raise HomeAssistantError(f"Couldn't reach welkom: {e}") from e
            await coordinator.async_request_refresh()
            return {"sighting": sighting}
        raise HomeAssistantError(f"No welkom entry knows home {home_id!r}")

    hass.services.async_register(
        DOMAIN,
        "report_sighting",
        _handle_report_sighting,
        schema=vol.Schema(
            {
                vol.Required("person"): cv.string,
                vol.Required("room"): cv.string,
                # A timestamp or anything a template renders as one.
                vol.Optional("at"): vol.All(
                    vol.Coerce(float), vol.Range(min=0, min_included=False)
                ),
                vol.Optional("home"): cv.string,
                vol.Optional("source", default="door"): vol.In(["door"]),
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )


async def _async_setup_shared(hass: HomeAssistant) -> None:
    """Register the frontend scripts and beacon views, once across entries.

    The frontend script pings a same-origin URL on dashboard load/foreground so
    the viewing device registers forward-auth activity with welkom, then calls
    welkom.refresh so the fresh activity shows up within seconds instead of on
    the next poll.
    """
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(DATA_SHARED_REGISTERED):
        return
    domain_data[DATA_SHARED_REGISTERED] = True

    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                FRONTEND_SCRIPT_URL,
                str(Path(__file__).parent / "welkom-activity.js"),
                cache_headers=True,
            ),
            # How the dashboards feel on each device (load, cameras, stutter),
            # beaconed to welkom through Traefik and logged to Logfire there.
            StaticPathConfig(
                TIMINGS_SCRIPT_URL,
                str(Path(__file__).parent / "welkom-timings.js"),
                cache_headers=True,
            ),
        ]
    )
    # Dedicated beacon endpoints: welkom's forward auth counts these (and only
    # these) as current-device claims/sustains, and the view applies them to
    # the sensor instantly from the ping's own forward-auth headers.
    hass.http.register_view(WelkomPingView(hass))
    frontend.add_extra_js_url(
        hass, f"{FRONTEND_SCRIPT_URL}?v={FRONTEND_SCRIPT_VERSION}"
    )
    frontend.add_extra_js_url(hass, f"{TIMINGS_SCRIPT_URL}?v={TIMINGS_SCRIPT_VERSION}")


async def async_setup_entry(
    hass: HomeAssistant, config_entry: WelkomConfigEntry
) -> bool:
    """Set up Welkom from a config entry."""

    client = WelkomClient(
        id=config_entry.data[CONF_ID],
        url=config_entry.data[CONF_URL],
        home_id=config_entry.data.get(CONF_HOME_ID),
    )

    coordinator = WelkomCoordinator(hass, config_entry, client)
    config_entry.runtime_data = coordinator

    await coordinator.async_config_entry_first_refresh()

    # Pictures are proxied whatever mode the entry runs in: an auth-only
    # instance still shows dashboards whose entity pictures (bridged from
    # another instance) and map overlays point at this same-origin proxy.
    await _async_setup_images(hass)

    # Both bridge views refuse until their options are set; see bridge.py.
    await async_setup_bridge(hass)
    if config_entry.options.get(CONF_BRIDGE_APPLY_GROUPS):
        await async_apply_groups(hass, coordinator, dict(config_entry.options))

    # Auth routing only needs the coordinator (for each person's assigned role);
    # the presence entities are optional (see CONF_CREATE_ENTITIES).
    platforms = _selected_platforms(config_entry)
    if platforms:
        await _async_setup_shared(hass)
        # One gazetteer for every entry's trackers; loads in the background.
        async_setup_gazetteer(hass)

        # TODO: Auto-create through entity?
        device_registry = dr.async_get(hass)
        hub = device_registry.async_get_or_create(
            config_entry_id=config_entry.entry_id,
            identifiers={(DOMAIN, client.unique_id)},  # TODO: connections as well?
            manufacturer="@DouweM",
            name=f"Welkom: {client.id}",
            # sw_version=config.swversion,
            # hw_version=config.hwversion,
        )

        @callback
        def _prune_removed_people() -> None:
            """Remove devices for people no longer present in the configuration."""
            current_ids = set(coordinator.people or {})
            for device in dr.async_entries_for_config_entry(
                device_registry, config_entry.entry_id
            ):
                for domain, identifier in device.identifiers:
                    if domain != DOMAIN or not identifier.startswith("person_"):
                        continue
                    if identifier.removeprefix("person_") not in current_ids:
                        device_registry.async_remove_device(device.id)
                    break

        _prune_removed_people()
        config_entry.async_on_unload(
            coordinator.async_add_listener(_prune_removed_people)
        )

        @callback
        def _link_to_hub() -> None:
            """Hang this entry's devices under its hub device.

            Set in the registry, not with DeviceInfo's `via_device`: Home
            Assistant deprecated that parameter of async_get_or_create, and
            `via_device_id` isn't there in every version this runs on.
            """
            for device in dr.async_entries_for_config_entry(
                device_registry, config_entry.entry_id
            ):
                if device.id != hub.id and device.via_device_id != hub.id:
                    device_registry.async_update_device(device.id, via_device_id=hub.id)

        config_entry.async_on_unload(coordinator.async_add_listener(_link_to_hub))

        await hass.config_entries.async_forward_entry_setups(config_entry, platforms)
        _link_to_hub()

        # Changes as they happen instead of on the next poll; see changes.py.
        config_entry.async_create_background_task(
            hass, follow_changes(coordinator), f"{DOMAIN} change stream"
        )
    else:
        # With no entities nothing listens to the coordinator, and one with no
        # listeners stops polling: welkom's people would be read only at load,
        # so a person's new grants (a `sign_in: password`, say) wouldn't reach
        # the sign-in until a reload. Keep it refreshing.
        config_entry.async_on_unload(coordinator.async_add_listener(lambda: None))

    await _async_setup_auth(hass, config_entry)
    config_entry.async_on_unload(
        config_entry.add_update_listener(_async_options_updated)
    )

    return True


async def _async_setup_images(hass: HomeAssistant) -> None:
    """Register the picture proxy and the map-card plugin, once per instance."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(DATA_IMAGES_REGISTERED):
        return
    domain_data[DATA_IMAGES_REGISTERED] = True

    hass.http.register_view(WelkomImageView(hass))
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                MAP_IMAGE_SCRIPT_URL,
                str(Path(__file__).parent / "welkom-map-image.js"),
                cache_headers=True,
            ),
        ]
    )


@callback
def _selected_platforms(config_entry: WelkomConfigEntry) -> list[Platform]:
    """The entity platforms to set up: all of them, or none in auth-only mode."""
    if config_entry.options.get(CONF_CREATE_ENTITIES, DEFAULT_CREATE_ENTITIES):
        return list(_PLATFORMS)
    return []


def _auth_config(config_entry: WelkomConfigEntry) -> dict[str, Any]:
    """Build the auth-routing config dict from the entry's options."""
    options = config_entry.options
    return {
        CONF_AUTH_ENABLED: options.get(CONF_AUTH_ENABLED, DEFAULT_AUTH_ENABLED),
        CONF_ALLOW_BYPASS_LOGIN: options.get(
            CONF_ALLOW_BYPASS_LOGIN, DEFAULT_ALLOW_BYPASS_LOGIN
        ),
        CONF_REQUIRE_FULL_ROLE: options.get(
            CONF_REQUIRE_FULL_ROLE, DEFAULT_REQUIRE_FULL_ROLE
        ),
        CONF_ROLE_REQUIRES_PERSON: options.get(
            CONF_ROLE_REQUIRES_PERSON, DEFAULT_ROLE_REQUIRES_PERSON
        ),
        CONF_PERSON_USERS: dict(options.get(CONF_PERSON_USERS, {})),
        CONF_ROLE_USERS: dict(options.get(CONF_ROLE_USERS, {})),
        CONF_DEFAULT_USER: options.get(CONF_DEFAULT_USER, ""),
    }


async def _async_setup_auth(
    hass: HomeAssistant, config_entry: WelkomConfigEntry
) -> None:
    """Set up (or refresh) welkom auth routing from the entry's options.

    The provider is injected the first time routing is enabled and then stays;
    disabling it again takes full effect on the next restart, but is inert in
    the meantime (an unmapped request falls through to HA's other providers).
    """
    config = _auth_config(config_entry)
    injected = hass.data.get(DOMAIN, {}).get(DATA_AUTH_INJECTED)
    if config[CONF_AUTH_ENABLED] and not injected:
        await async_setup_welkom_auth(hass, config)
    else:
        async_update_welkom_auth(hass, config)


async def _async_options_updated(
    hass: HomeAssistant, config_entry: WelkomConfigEntry
) -> None:
    """Apply option changes.

    Reload so entity-platform changes take effect; the reload re-runs
    ``_async_setup_auth``, which also picks up the new person/role -> user map.
    """
    await hass.config_entries.async_reload(config_entry.entry_id)


async def async_unload_entry(
    hass: HomeAssistant, config_entry: WelkomConfigEntry
) -> bool:
    """Unload a config entry."""
    platforms = _selected_platforms(config_entry)
    if platforms:
        return await hass.config_entries.async_unload_platforms(config_entry, platforms)
    return True
