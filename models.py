from datetime import datetime
from enum import StrEnum
from typing import Any
import urllib.parse

from pydantic import BaseModel, ConfigDict, computed_field, field_validator


class Network(BaseModel):
    id: str
    display_name: str

    class Attrs(BaseModel):
        mdi_icon: str | None = None

    attrs: Attrs = Attrs()

    @computed_field
    @property
    def icon(self) -> str | None:
        return "mdi:" + self.attrs.mdi_icon if self.attrs.mdi_icon else None


class DeviceType(StrEnum):
    phone = "phone"
    wearable = "wearable"
    handheld = "handheld"

    laptop = "laptop"
    tablet = "tablet"
    desktop = "desktop"

    other = "other"

    @property
    def mdi_icon(self) -> str:
        match self:
            case DeviceType.phone | DeviceType.handheld:
                return "cellphone"
            case DeviceType.wearable:
                return "watch"

            case DeviceType.tablet:
                return "tablet"
            case DeviceType.desktop:
                return "desktop-classic"
            case DeviceType.laptop:
                return "laptop"

            case _:
                return "devices"


class Device(BaseModel):
    known: bool
    ids: list[str]
    display_name: str

    attrs: dict[str, Any] = {}

    type: DeviceType | None
    tracker: bool
    personal: bool

    @computed_field
    @property
    def icon(self) -> str:
        return "mdi:" + (self.type.mdi_icon if self.type else "devices")


def _ids(value: Any) -> list[str]:
    """A hand-written list of ids, forgivingly: None is none, a bare value is
    a list of one, and every id is a string."""
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    return [str(item) for item in items if item is not None and str(item)]


class Person(BaseModel):
    known: bool
    id: str
    display_name: str

    avatar_url: str | None

    # Welkom's *assigned* (uncapped) role for this person, from /api/people.
    # Auth routing compares it against the request's capped role to decide
    # whether to trust person-based identity (see auth.py).
    role_id: str | None = None

    class Attrs(BaseModel):
        phone: str | None = None
        email: str | None = None
        door_code: str | int | None = None

        mdi_icon: str | None = None

        class HomeAssistant(BaseModel):
            """Hints for this integration, set on the person in welkom.yml."""

            gps_tracker: str | None = None
            """device_tracker carrying the person's phone GPS; the integration's
            own option for the person overrides it."""

            handles: dict[str, list[str]] = {}
            """How other systems know this person, by system: the opaque ids
            they see instead of a name -- `schlage` access codes, `home_key`
            credentials, `whatsapp` ids. Passed through untouched, so the
            household can resolve a handle back to a person in one place."""

            duties: list[str] = []
            """Household jobs that explain who did something when presence
            alone cannot -- `driver`, `trash`. Free-form; the household's
            automations decide what each one means."""

            grants: Any = None
            """What this person may see and do through a shared instance. Raw,
            read by `grants.parse`, so a typo costs that entry only."""

            sign_in: Any = None
            """How this person's own account must have signed in for their own
            grants to apply (`password`). Any other value matches nothing."""

            @field_validator("handles", mode="before")
            @classmethod
            def _handles(cls, value: Any) -> Any:
                # Hand-edited and free-form, and one person's typo must not
                # take every entity down with it: setup validates the whole
                # roster at once. A WhatsApp id is all digits, and YAML reads
                # an unquoted one as a number -- it is an identifier, not a
                # quantity. A bare id is a list of one; an empty one is none.
                if not isinstance(value, dict):
                    return {}
                return {
                    str(system): _ids(ids) for system, ids in value.items() if _ids(ids)
                }

            @field_validator("duties", mode="before")
            @classmethod
            def _duties(cls, value: Any) -> Any:
                return _ids(value)

        homeassistant: HomeAssistant = HomeAssistant()

    attrs: Attrs = Attrs()

    @computed_field
    @property
    def icon(self) -> str:
        if self.known:
            return "mdi:" + (self.attrs.mdi_icon or "account")
        else:
            return "mdi:account-question"

    @computed_field
    @property
    def unique_id(self) -> str:
        """The unique ID of the person."""
        return f"person_{self.id}"


class Role(BaseModel):
    id: str
    display_name: str

    class Attrs(BaseModel):
        mdi_icon: str | None = None

        class HomeAssistant(BaseModel):
            """Hints for this integration, set on the role in welkom.yml."""

            grants: Any = None
            """What holders may see and do through a shared instance."""

        homeassistant: HomeAssistant = HomeAssistant()

    attrs: Attrs = Attrs()

    @computed_field
    @property
    def icon(self) -> str | None:
        return "mdi:" + self.attrs.mdi_icon if self.attrs.mdi_icon else None


class Area(BaseModel):
    id: str
    display_name: str

    @computed_field
    @property
    def unique_id(self) -> str:
        """The unique ID of the room."""

        raise NotImplementedError

    @computed_field
    @property
    def icon(self) -> str | None:
        raise NotImplementedError

    def __hash__(self):
        return hash(self.id)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Room):
            return self.id == other.id
        return False


class Room(Area):
    class Attrs(BaseModel):
        mdi_icon: str | None = None

    attrs: Attrs = Attrs()

    @computed_field
    @property
    def icon(self) -> str | None:
        return "mdi:" + (self.attrs.mdi_icon or "home-map-marker")

    @computed_field
    @property
    def unique_id(self) -> str:
        """The unique ID of the room."""

        return f"room_{self.id}"


class Home(Area):
    connected: bool | None = None

    rooms: list[Room] = []

    class Attrs(BaseModel):
        class Wifi(BaseModel):
            ssid: str | None = None
            password: str | None = None

        class Address(BaseModel):
            street: str | None = None
            neighborhood: str | None = None
            postal_code: str | int | None = None
            city: str | None = None
            state: str | None = None
            country: str | None = None

            @computed_field
            @property
            def google_maps_url(self) -> str | None:
                parts = [
                    part
                    for part in [
                        self.street,
                        self.neighborhood,
                        str(self.postal_code),
                        self.city,
                        self.state,
                        self.country,
                    ]
                    if part
                ]
                query = ", ".join(parts)
                return f"https://www.google.com/maps/search/?api=1&query={urllib.parse.quote_plus(query)}"

        class Link(BaseModel):
            label: str
            url: str

            class Attrs(BaseModel):
                mdi_icon: str | None = None
                roles: list[str] | None = None

            attrs: Attrs = Attrs()

            @computed_field
            @property
            def icon(self) -> str | None:
                return "mdi:" + self.attrs.mdi_icon if self.attrs.mdi_icon else None

            @computed_field
            @property
            def roles(self) -> list[str] | None:
                return self.attrs.roles

        links: list[Link] = []

        address: Address | None = None
        wifi: Wifi | None = None

        class DoorCode(BaseModel):
            prefix: str | None = None
            code: str | int | None = None

        door_code: DoorCode | None = None

        avatar_url: str | None = None

        mdi_icon: str | None = None

        class HomeAssistant(BaseModel):
            """Hints for this integration, set on the home in welkom.yml."""

            roaming: bool = False
            """Whether this home moves: a travel router, whose position is
            borrowed from the phones connected to it — see `roaming.py`."""

            places: list[Any] = []
            """Places the household recognises that no circle describes — a
            name plus `geocodes_as` matchers and/or a `polygon`. Kept raw here
            and read tolerantly by `places.places_from_config`, so a typo in
            one entry costs that entry and not the home."""

        homeassistant: HomeAssistant = HomeAssistant()

    attrs: Attrs = Attrs()

    @computed_field
    @property
    def icon(self) -> str | None:
        return "mdi:" + (self.attrs.mdi_icon or "home")

    def door_code(self, person: Person | None = None) -> str | None:
        door_code = self.attrs.door_code
        if not door_code:
            return None

        code = door_code.code or (person and person.attrs.door_code)

        if not code:
            return None

        code = str(code)
        if prefix := door_code.prefix:
            code = prefix + code

        return code

    # Resolved by welkom: an absolute URL whether the picture is hosted
    # elsewhere or a file welkom serves itself (the raw attr may be a path).
    avatar_url: str | None = None

    class Image(BaseModel):
        """One of the home's pictures, and where it sits on the map."""

        url: str
        bounds: list[list[float]] | None = None
        """[[south lat, west lon], [north lat, east lon]]"""

    images: dict[str, Image] = {}

    def __hash__(self):
        return hash(self.id)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Home):
            return self.id == other.id
        return False

    @computed_field
    @property
    def unique_id(self) -> str:
        """The unique ID of the home."""
        return f"home_{self.id}"


class Uplink(BaseModel):
    """What a home's router is plugged into, from welkom's `/uplink`."""

    interface: str
    ssid: str | None = None


class Metadata(BaseModel):
    model_config = ConfigDict(extra="allow")

    ip: str | None = None
    mac: str | None = None
    mac_is_private: bool = False
    wifi_ssid: str | None = None

    online: bool | None = None
    last_seen: datetime | None = None

    # country: CountryAlpha2 | None = None


class Connection(BaseModel):
    summary: str

    known: bool

    active_ids: list[str]
    known_active_ids: list[str]

    network: Network

    device: Device
    person: Person | None = None

    role: Role

    home: Home | None = None
    room: Room | None = None

    metadata: Metadata

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Connection):
            return (
                self.network.id == other.network.id
                and self.active_ids == other.active_ids
            )
        return False


class Activity(BaseModel):
    """A person's most recent use of a tracked service (e.g. Home Assistant)."""

    device: str
    device_type: DeviceType | None = None
    network_id: str
    role_id: str
    room_id: str | None = None
    host: str
    last_seen_at: datetime
    summary: str | None = None
    metadata: Metadata = Metadata()


class ConnectedPerson(BaseModel):
    known: bool

    person: Person

    home: Home | None = None
    room: Room | None = None

    role: Role

    connection: Connection

    presence: str = "network"
    """What welkom's placement rests on: `network` (a device on the WiFi, or
    heard on DNS) or `door` (a credential at the front door, held for a while
    with no device behind it). Older welkoms don't say, and only had the
    network."""

    activity: Activity | None = None
