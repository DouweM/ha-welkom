"""The bridge: actions from a shared instance, checked on the main one.

A shared Home Assistant (a guest dashboard) can't be trusted with the main
instance's controls, and the main instance can't see who used it. So the shared
instance sends each action here with who asked, and the main instance checks it
against the grants in welkom (see grants.py) before doing anything.

- On the shared instance, ``WelkomActView`` takes a dashboard button's request
  from a signed-in user, through the trusted proxy only. It takes the role,
  network and (for a shared role account) the person from that request's own
  welkom headers, the person from the account when it is someone's own, and how
  the session signed in from its refresh token's credential. It never retries.
- On the main instance, ``WelkomBridgeView`` takes it from the bridge's own
  user only, accepts each tap id once, decides, calls the service in the
  entity's own domain with only the data grants.service_data lets through, and
  fires ``welkom_bridge_action`` either way.

Whatever can't be decided is refused. The main instance believes what the
shared one says about who asked: see grants.py for what that leaves open.
"""

from __future__ import annotations

from http import HTTPStatus
import logging
from pathlib import Path
import time
from typing import Any

import aiohttp
from aiohttp import web

from homeassistant.components import frontend
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import grants
from .auth import DATA_AUTH_CONFIG, _get_actual_ip
from .const import (
    BRIDGE_ACT_URL,
    BRIDGE_EVENT,
    BRIDGE_SCRIPT_URL,
    BRIDGE_SCRIPT_VERSION,
    BRIDGE_URL,
    CONF_BRIDGE_ENTRANCES,
    CONF_BRIDGE_HOME_NETWORKS,
    CONF_BRIDGE_OWNER_ROLE,
    CONF_BRIDGE_PERIMETER,
    CONF_BRIDGE_TARGET,
    CONF_BRIDGE_TOKEN,
    CONF_BRIDGE_USERS,
    CONF_PERSON_USERS,
    DOMAIN,
)
from .coordinator import WelkomCoordinator

_LOGGER = logging.getLogger(__name__)

TIMEOUT = 10
DATA_BRIDGE_REGISTERED = "bridge_registered"

NO_ANSWER = (
    "no answer from the main instance: not sure it happened, look before tapping again"
)


def _answer(allowed: bool, reason: str, status: int) -> web.Response:
    return web.json_response({"allowed": allowed, "reason": reason}, status=status)


def _refused(reason: str, status: int = HTTPStatus.FORBIDDEN) -> web.Response:
    return _answer(False, reason, status)


def _options(hass: HomeAssistant) -> dict[str, Any]:
    """The bridge options of the first welkom entry that has any."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        if any(key.startswith("bridge_") for key in entry.options):
            return dict(entry.options)
    return {}


def _coordinator(hass: HomeAssistant) -> WelkomCoordinator | None:
    for entry in hass.config_entries.async_entries(DOMAIN):
        coordinator = getattr(entry, "runtime_data", None)
        if isinstance(coordinator, WelkomCoordinator):
            return coordinator
    return None


async def _json(request: web.Request) -> dict[str, Any] | None:
    try:
        body = await request.json()
    except ValueError:
        return None
    return dict(body) if isinstance(body, dict) else None


def _signed_in_by(hass: HomeAssistant, request: web.Request) -> str | None:
    """How the session behind this request signed in, from its refresh token's
    credential. None without one: a long-lived token has no credential."""
    token_id = request.get("hass_refresh_token_id")
    token = hass.auth.async_get_refresh_token(token_id) if token_id else None
    credential = token.credential if token else None
    if credential is None:
        return None
    return {"homeassistant": "password", "welkom": "welkom"}.get(
        credential.auth_provider_type
    )


class WelkomActView(HomeAssistantView):
    """On the shared instance: a dashboard button, sent to the main instance."""

    url = BRIDGE_ACT_URL
    name = f"api:{DOMAIN}:act"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def post(self, request: web.Request) -> web.Response:
        hass = self.hass
        user_id = getattr(request.get("hass_user"), "id", None)
        if not user_id:
            return _refused("not signed in", HTTPStatus.UNAUTHORIZED)
        body = await _json(request)
        if body is None:
            return _refused("malformed request", HTTPStatus.BAD_REQUEST)

        auth = hass.data.get(DOMAIN, {}).get(DATA_AUTH_CONFIG) or {}
        account_person = next(
            (
                person_id
                for person_id, mapped in auth.get(CONF_PERSON_USERS, {}).items()
                if mapped == user_id
            ),
            None,
        )
        actor = grants.actor_from_request(
            request.headers,
            grants.is_trusted_peer(
                _get_actual_ip(request), hass.http.trusted_proxies or []
            ),
            account_person,
            _signed_in_by(hass, request),
        )
        if actor is None:
            return _refused("not through the proxy")

        options = _options(hass)
        target, token = options.get(CONF_BRIDGE_TARGET), options.get(CONF_BRIDGE_TOKEN)
        if not target or not token:
            return _refused(
                "the bridge is not configured", HTTPStatus.SERVICE_UNAVAILABLE
            )

        payload = {
            "tap": body.get("tap"),
            "entity_id": body.get("entity_id"),
            "service": body.get("service"),
            "data": body.get("data"),
            "role": actor.role,
            "network": actor.network,
            "person": actor.person,
            "person_from_account": actor.person_from_account,
            "signed_in_by": actor.signed_in_by,
        }
        session = async_get_clientsession(hass)
        # Sent once. A gate toggles: a retry after a lost answer could close what
        # the first request opened, so a lost answer is reported as unknown.
        try:
            async with session.post(
                f"{str(target).rstrip('/')}{BRIDGE_URL}",
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
                timeout=aiohttp.ClientTimeout(total=TIMEOUT),
            ) as response:
                status = response.status
                answer = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            _LOGGER.warning("No answer over the bridge: %s", err)
            return _refused(NO_ANSWER, HTTPStatus.GATEWAY_TIMEOUT)
        if not isinstance(answer, dict):
            return _refused(NO_ANSWER, HTTPStatus.BAD_GATEWAY)
        allowed = answer.get("allowed") is True and status == HTTPStatus.OK
        return _answer(allowed, str(answer.get("reason", "")), status)


def world(hass: HomeAssistant, options: dict[str, Any]) -> grants.World | None:
    """What the main instance knows, or None if welkom isn't loaded."""
    coordinator = _coordinator(hass)
    if coordinator is None or coordinator.people is None or coordinator.roles is None:
        return None
    people = list(coordinator.people.values())
    perimeter_id = options.get(CONF_BRIDGE_PERIMETER)
    perimeter = hass.states.get(perimeter_id) if perimeter_id else None
    return grants.World(
        role_order=[role.id for role in coordinator.roles],
        owner_role=options.get(CONF_BRIDGE_OWNER_ROLE) or "",
        role_grants={
            role.id: grants.parse(role.attrs.homeassistant.grants)
            for role in coordinator.roles
        },
        person_grants={
            person.id: grants.parse(person.attrs.homeassistant.grants)
            for person in people
        },
        person_roles={person.id: person.role_id for person in people},
        # Any value counts: one that is no sign-in kind matches no session.
        person_sign_in={
            person.id: str(person.attrs.homeassistant.sign_in)
            for person in people
            if person.attrs.homeassistant.sign_in is not None
        },
        home_networks=frozenset(options.get(CONF_BRIDGE_HOME_NETWORKS) or ()),
        perimeter=perimeter.state if perimeter else None,
        entrances=bool(options.get(CONF_BRIDGE_ENTRANCES, False)),
    )


class WelkomBridgeView(HomeAssistantView):
    """On the main instance: check an action from the shared one, then do it."""

    url = BRIDGE_URL
    name = f"api:{DOMAIN}:bridge"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.taps = grants.TapLedger()

    async def post(self, request: web.Request) -> web.Response:
        hass = self.hass
        options = _options(hass)
        user_id = getattr(request.get("hass_user"), "id", None)
        if not user_id or user_id not in (options.get(CONF_BRIDGE_USERS) or []):
            return _refused("not the bridge")
        parsed = await _json(request)
        if parsed is None:
            return _refused("malformed request", HTTPStatus.BAD_REQUEST)
        body: dict[str, Any] = parsed

        def text(key: str) -> str | None:
            value = body.get(key)
            return value if isinstance(value, str) and value else None

        entity_id, service = text("entity_id") or "", text("service") or ""
        actor = grants.Actor(
            role=text("role"),
            network=text("network"),
            person=text("person"),
            person_from_account=body.get("person_from_account") is True,
            signed_in_by=text("signed_in_by"),
        )
        known = world(hass, options)
        if not self.taps.accept(body.get("tap"), time.monotonic()):
            decision = grants.Decision(False, "this tap was already handled")
        elif known is None:
            decision = grants.Decision(False, "welkom's people and roles aren't loaded")
        else:
            decision = grants.decide(known, actor, entity_id, service)

        context = Context(user_id=user_id)
        if decision.allowed:
            try:
                await hass.services.async_call(
                    entity_id.split(".")[0],
                    service,
                    grants.service_data(entity_id, service, body.get("data")),
                    blocking=True,
                    context=context,
                )
            except (HomeAssistantError, ValueError) as err:
                decision = grants.Decision(False, f"the action failed: {err}")
        hass.bus.async_fire(
            BRIDGE_EVENT,
            {
                "entity_id": entity_id,
                "service": service,
                "role": actor.role,
                "network": actor.network,
                "person": actor.person,
                "allowed": decision.allowed,
                "reason": decision.reason,
            },
            context=context,
        )
        if not decision.allowed:
            _LOGGER.info(
                "Bridge refused %s %s: %s", service, entity_id, decision.reason
            )
            return _refused(decision.reason)
        return _answer(True, decision.reason, HTTPStatus.OK)


async def async_setup_bridge(hass: HomeAssistant) -> None:
    """Register both views and the dashboard hook, once per instance. Each view
    refuses until its options are set."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(DATA_BRIDGE_REGISTERED):
        return
    domain_data[DATA_BRIDGE_REGISTERED] = True
    hass.http.register_view(WelkomActView(hass))
    hass.http.register_view(WelkomBridgeView(hass))
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                BRIDGE_SCRIPT_URL,
                str(Path(__file__).parent / "welkom-act.js"),
                cache_headers=True,
            )
        ]
    )
    frontend.add_extra_js_url(hass, f"{BRIDGE_SCRIPT_URL}?v={BRIDGE_SCRIPT_VERSION}")
