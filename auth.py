"""Welkom auth routing.

When enabled, this injects a Home Assistant auth provider that logs a request in
as the HA user mapped from welkom's forward-auth identity. Resolution order:

1. ``X-Welcome-Person-Id`` -> the HA user mapped to that welkom person,
2. else ``X-Welcome-Role-Id`` -> the HA user mapped to that welkom role,
3. else the configured default user.

The person/role -> user maps and the default are edited in the integration's
options UI and stored on the config entry; the live copy the provider reads is
held in ``hass.data[DOMAIN]["auth"]`` and mutated in place so remapping takes
effect without a restart.

Getting the request (and thus welkom's headers) to an auth provider requires
replacing HA's ``LoginFlowIndexView`` with a subclass that puts the request in
a context variable around HA's own ``post`` — the flow context HA builds has no
room for it. The provider injection follows the approach proven by
BeryJu/hass-auth-header, reimplemented here against HA's own APIs.
"""

from __future__ import annotations

from collections import OrderedDict
from contextvars import ContextVar
from ipaddress import ip_address
import logging
import os.path
from typing import Any, cast

from aiohttp.web import Request, Response

from homeassistant.auth.models import Credentials, RefreshToken, UserMeta
from homeassistant.auth.providers import (
    AUTH_PROVIDERS,
    AuthFlowResult,
    AuthProvider,
    LoginFlow,
)
from homeassistant.auth.providers.trusted_networks import (
    InvalidAuthError,
    InvalidUserError,
    IPAddress,
)
from homeassistant.components import frontend
from homeassistant.components.auth import DOMAIN as AUTH_DOMAIN
from homeassistant.components.auth.login_flow import LoginFlowIndexView
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant, callback

from . import grants
from .const import (
    AUTH_SCRIPT_URL,
    AUTH_SCRIPT_VERSION,
    CONF_ALLOW_BYPASS_LOGIN,
    CONF_AUTH_ENABLED,
    DOMAIN,
    WELKOM_FIELD_HEADERS,
    identity_known,
    password_only_account,
    person_trust,
    resolve_mapped_user_id,
)

_LOGGER = logging.getLogger(__name__)

# Key under hass.data[DOMAIN] holding the live auth config dict the provider
# reads on every flow, and a flag recording that injection has happened.
DATA_AUTH_CONFIG = "auth_config"
DATA_AUTH_INJECTED = "auth_injected"

PROVIDER_TYPE = "welkom"


def _password_only(person: Any) -> bool:
    """Whether welkom must never sign this person in; see grants.password_only."""
    attrs = person.attrs.homeassistant
    return grants.password_only(attrs.grants, attrs.sign_in)


@AUTH_PROVIDERS.register(PROVIDER_TYPE)
class WelkomAuthProvider(AuthProvider):
    """Resolve a request to an HA user via welkom's identity headers."""

    DEFAULT_TITLE = "Welkom"

    @property
    def type(self) -> str:
        return PROVIDER_TYPE

    @property
    def support_mfa(self) -> bool:
        """Header-derived identity does not support MFA."""
        return False

    def _people_loaded(self) -> bool:
        """Whether any entry has actually fetched welkom's people.

        `runtime_data` is assigned before the coordinator's first refresh, so a
        setup that failed — welkom unreachable during an options reload, say —
        leaves a coordinator in place with `people` still None. That is not the
        same as "this person is unknown", and the two must not be conflated.
        """
        return any(
            getattr(getattr(entry, "runtime_data", None), "people", None) is not None
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        )

    def _person(self, person_id: str) -> Any | None:
        """The welkom person with this id, from the welkom coordinator.

        Sourced from ``/api/people`` (via the coordinator's people cache), not a
        header, so no forge-able input decides trust. Returns None when unknown.
        """
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            coordinator = getattr(entry, "runtime_data", None)
            people = getattr(coordinator, "people", None)
            person = people.get(person_id) if people else None
            if person is not None:
                return person
        return None

    def _assigned_role(self, person_id: str) -> str | None:
        """The person's uncapped assigned role, or None when unknown."""
        return getattr(self._person(person_id), "role_id", None)

    def _person_trusted(self, request: Request, person_id: str) -> bool | None:
        """Whether the request's person identity may unlock their own account.

        The decision itself lives in `person_trust`; this just gathers what it
        needs out of Home Assistant. None means "can't tell" — see there.
        """
        return person_trust(
            self.config,
            request.headers,
            self._assigned_role(person_id) if person_id else None,
            self._people_loaded(),
        )

    def _resolve_user_id(self, request: Request | None) -> str | None:
        """Map the request's welkom fields to an HA user id, or None."""
        if not self.config.get(CONF_AUTH_ENABLED) or request is None:
            return None

        person_id = request.headers.get(WELKOM_FIELD_HEADERS["person"], "").strip()
        person_trusted = self._person_trusted(request, person_id)
        if person_trusted is None:
            # We can't judge this identity, so we don't act on it. No account is
            # unlocked and the normal login form takes over — the one outcome
            # that can't hand anybody an account that isn't theirs.
            _LOGGER.warning(
                "Welkom people are unavailable; not auto-identifying this request"
            )
            return None

        # An unknown device's person id is its IP, which welkom has no person
        # for, so it is not known here and never reaches the role map.
        person = self._person(person_id) if person_id else None
        person_known = identity_known(request.headers, person is not None)
        user_id = resolve_mapped_user_id(
            self.config,
            request.headers,
            person_trusted,
            person_known,
            # Never signed in by welkom: they log in with their password.
            person_password_only=person is not None and _password_only(person),
            people_loaded=self._people_loaded(),
            person_in_people=person is not None,
        )
        # A role or another person sharing that account: the session would be
        # refused on every refresh (see async_validate_refresh_token), a loop.
        if self._password_only_account(user_id):
            return None
        return user_id

    def _password_only_account(self, user_id: str | None) -> bool:
        """Whether the account belongs to a person who signs in with their
        password; see const.password_only_account."""

        def check(person_id: str) -> bool:
            person = self._person(person_id)
            return person is not None and _password_only(person)

        return password_only_account(self.config, user_id, check)

    @callback
    def async_validate_refresh_token(
        self, refresh_token: RefreshToken, remote_ip: str | None = None
    ) -> None:
        """Stop renewing a welkom-made session of a password-only person.

        Home Assistant asks the provider a session came in through before every
        new access token. A welkom session of somebody who must sign in with
        their password (one from before that was set, or one opened with a
        copied address) ends here, so revoking it by hand isn't the only guard.
        While welkom's people aren't loaded this can't tell and lets it be; the
        bridge refuses such a session either way.
        """
        if self._password_only_account(refresh_token.user.id):
            raise InvalidAuthError(
                "this account signs in with its password, not through welkom"
            )

    async def async_login_flow(self, context: dict[str, Any] | None) -> LoginFlow:
        """Return a login flow pre-resolved to the mapped user (if any)."""
        request = _LOGIN_REQUEST.get()
        user_id = self._resolve_user_id(request)
        return WelkomLoginFlow(
            self,
            user_id,
            # The direct peer, before HA swaps in X-Forwarded-For: what
            # `async_validate_access` checks against the trusted proxies.
            ip_address(_get_actual_ip(request)) if request is not None else None,
            bool(self.config.get(CONF_ALLOW_BYPASS_LOGIN, True)),
        )

    async def async_get_or_create_credentials(
        self, flow_result: dict[str, str]
    ) -> Credentials:
        """Return the credential linking the resolved user to this provider."""
        user_id = flow_result["user"]
        users = await self.store.async_get_users()
        for user in users:
            if user.system_generated or not user.is_active or user.id != user_id:
                continue
            for credential in await self.async_credentials():
                if credential.data["user_id"] == user_id:
                    return credential
            cred = self.async_create_credentials({"user_id": user_id})
            await self.store.async_link_user(user, cred)
            return cred
        # Never create a user; only ever log in as one that already exists.
        raise InvalidUserError

    async def async_user_meta_for_credentials(
        self, credentials: Credentials
    ) -> UserMeta:
        """Not supported: this provider never creates users."""
        raise NotImplementedError

    @callback
    def async_validate_access(self, ip_addr: IPAddress) -> None:
        """Ensure the direct connection came from a configured trusted proxy.

        Otherwise anyone able to reach HA directly could forge welkom's headers.
        """
        if not self.hass.http.trusted_proxies:
            _LOGGER.warning("trusted_proxies is not configured")
            raise InvalidAuthError("trusted_proxies is not configured")
        if not any(
            ip_addr in trusted_network
            for trusted_network in self.hass.http.trusted_proxies
        ):
            _LOGGER.warning("Remote IP not in trusted proxies: %s", ip_addr)
            raise InvalidAuthError("Not in trusted_proxies")


class WelkomLoginFlow(LoginFlow):
    """Finish the login as the pre-resolved user, after a trusted-proxy check."""

    def __init__(
        self,
        auth_provider: WelkomAuthProvider,
        user_id: str | None,
        ip_address: IPAddress | None,
        allow_bypass_login: bool,
    ) -> None:
        """Initialise with the already-resolved HA user id (or None)."""
        super().__init__(auth_provider)
        self._user_id = user_id
        self._ip_address = ip_address
        self._allow_bypass_login = allow_bypass_login

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> AuthFlowResult:
        """Resolve to the mapped user, or hand back to other providers.

        With no mapped user we show the (empty) form rather than aborting, so
        the request falls through to HA's other providers instead of looping.
        """
        if self._user_id is None:
            return self.async_show_form(step_id="init", data_schema=None)

        if user_input is None and not self._allow_bypass_login:
            return self.async_show_form(step_id="init", data_schema=None)

        provider = cast("WelkomAuthProvider", self._auth_provider)
        try:
            if self._ip_address is None:
                raise InvalidAuthError("No request to check the peer of")
            provider.async_validate_access(self._ip_address)
        except InvalidAuthError as exc:
            _LOGGER.debug("Invalid auth: %s", exc)
            return self.async_show_form(step_id="init", data_schema=None)

        users = await provider.store.async_get_users()
        if any(
            user.id == self._user_id and user.is_active and not user.system_generated
            for user in users
        ):
            return await self.async_finish({"user": self._user_id})

        _LOGGER.warning("Mapped HA user %s no longer exists/active", self._user_id)
        return self.async_show_form(step_id="init", data_schema=None)


def _get_actual_ip(request: Request) -> str:
    """Return the direct peer IP, before HA overrides ``remote`` with XFF.

    HA replaces ``request.remote`` with the ``X-Forwarded-For`` value behind a
    reverse proxy, but we need the actual peer to verify it is a trusted proxy.
    """
    peername = request._transport_peername
    if isinstance(peername, (list, tuple)):
        return peername[0]
    return cast("str", peername)


_LOGIN_REQUEST: ContextVar[Request | None] = ContextVar(
    "welkom_login_request", default=None
)
"""The request behind the login flow being created, for `async_login_flow`.

Home Assistant's flow manager builds the provider's flow inside the view's own
task, so a context variable set around the view reaches it; the flow context
itself is built by core and has no room for the request."""


class RequestLoginFlowIndexView(LoginFlowIndexView):
    """HA's login-flow init view, letting auth providers see the request.

    Everything else is Home Assistant's own ``post``: its validation, PKCE
    (``code_challenge``, since 2026.11) and whatever it accepts next. This
    used to be a copy of core's ``post`` with the request added to the flow
    context; the copy fell behind when 2026.11 added PKCE and rejected every
    login from a Home Assistant app that sends a ``code_challenge`` ("not a
    valid option at 'code_challenge'"), first seen with Gaby's new iPhone on
    2026-12-04.
    """

    async def post(self, request: Request) -> Response:  # type: ignore[override]
        """Create a new login flow, with the request in reach of the provider."""
        token = _LOGIN_REQUEST.set(request)
        try:
            return await super().post(request)  # type: ignore[call-arg]
        finally:
            _LOGIN_REQUEST.reset(token)


@callback
def _replace_login_flow_view(hass: HomeAssistant) -> None:
    """Swap HA's login-flow init view for the request-carrying one."""
    router = hass.http.app.router
    for route in list(router._resources):
        if route.canonical == RequestLoginFlowIndexView.url:
            router._resources.remove(route)
    resource_index = getattr(router, "_resource_index", None)
    if isinstance(resource_index, dict):
        routes = resource_index.get(RequestLoginFlowIndexView.url)
        if routes:
            for route in list(routes):
                if route.canonical == RequestLoginFlowIndexView.url:
                    routes.remove(route)

    store_result = hass.data[AUTH_DOMAIN]
    hass.http.register_view(
        RequestLoginFlowIndexView(hass.auth.login_flow, store_result)
    )


async def async_setup_welkom_auth(hass: HomeAssistant, config: dict[str, Any]) -> None:
    """Inject the auth provider and register the token-persistence script.

    Injection happens once per HA instance; the provider then reads a single
    stable dict (held in ``hass.data[DOMAIN]``) that later updates mutate in
    place, so remapping takes effect without a restart. Idempotent.
    """
    domain_data = hass.data.setdefault(DOMAIN, {})

    if domain_data.get(DATA_AUTH_INJECTED):
        async_update_welkom_auth(hass, config)
        return

    live = dict(config)
    domain_data[DATA_AUTH_CONFIG] = live
    domain_data[DATA_AUTH_INJECTED] = True

    provider = WelkomAuthProvider(hass, hass.auth._store, live)
    providers: OrderedDict = OrderedDict()
    providers[(provider.type, provider.id)] = provider
    providers.update(hass.auth._providers)
    hass.auth._providers = providers
    _LOGGER.debug("Injected welkom auth provider")

    _replace_login_flow_view(hass)

    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                AUTH_SCRIPT_URL,
                os.path.join(os.path.dirname(__file__), "store-token.js"),
                True,
            )
        ]
    )
    frontend.add_extra_js_url(hass, f"{AUTH_SCRIPT_URL}?v={AUTH_SCRIPT_VERSION}")


@callback
def async_update_welkom_auth(hass: HomeAssistant, config: dict[str, Any]) -> None:
    """Refresh the live auth config in place (mutating the shared dict)."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    live = domain_data.get(DATA_AUTH_CONFIG)
    if live is None:
        domain_data[DATA_AUTH_CONFIG] = dict(config)
        return
    live.clear()
    live.update(config)
