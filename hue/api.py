from __future__ import annotations

import asyncio
import json
import random
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Dict, List, Literal, NamedTuple, Optional, Tuple

import aiohttp
from discord.backoff import ExponentialBackoff
from red_commons.logging import getLogger
from yarl import URL
from zoneinfo import ZoneInfo

log = getLogger("red.trusty-cogs.hue")


class GammaCorrection:
    """
    Class for correcting gamma of rgb values.
    Mainly used for the sRGB conversion to CIE XY

    Code converted from https://viereck.ch/hue-xy-rgb/ColorSpace.js
    """

    def __init__(self, gamma: float, transition: float, slope: float, offset: float):
        self.gamma = gamma
        self.transition = transition
        self.slope = slope
        self.offset = offset

    def transform(self, value: float) -> float:
        if value <= self.transition:
            return self.slope * value
        return (1 + self.offset) * value**self.gamma - self.offset

    def inv_transform(self, value: float):
        gamma_inv = 1 / self.gamma
        transition_inv = self.transform(self.transition)
        slope_inv = 1 / self.slope
        if value <= transition_inv:
            return value * slope_inv
        return ((value + self.offset) / (1 + self.offset)) ** gamma_inv


GAMMA_CORRECTION = GammaCorrection(0.42, 0.0031308, 12.92, 0.055)


class HueError(Exception):
    pass


class HueAuthError(Exception):
    def __init__(self, error: dict):
        super().__init__(self)
        self.description = error.get("description", "Unknown reason")


@dataclass
class Bridge:
    id: str
    owner: Owner
    bridge_id: str
    time_zone: Dict[Literal["time_zone"], str]
    type: str


class Service(NamedTuple):
    rid: str
    rtype: str


@dataclass
class ProductData:
    model_id: str
    manufacturer_name: str
    product_name: str
    product_archetype: str
    certified: bool
    software_version: str
    hardware_platform_type: str

    @classmethod
    def from_json(cls, data: dict) -> ProductData:
        return cls(
            model_id=data["model_id"],
            manufacturer_name=data["manufacturer_name"],
            product_name=data["product_name"],
            product_archetype=data["product_archetype"],
            certified=data["certified"],
            software_version=data["software_version"],
            hardware_platform_type=data.get("hardware_platform_type", ""),
        )


@dataclass
class MetaData:
    name: str
    archetype: str

    @classmethod
    def from_json(cls, data: dict) -> MetaData:
        return cls(name=data["name"], archetype=data["archetype"])


@dataclass
class Device:
    id: str
    id_v1: str
    product_data: ProductData
    metadata: MetaData
    identify: dict
    services: List[Service]
    type: str
    _client: Client
    _raw: dict

    def __repr__(self):
        return f"<Hue Device {self.name=} {self.type=}>"

    @property
    def name(self):
        return self.metadata.name

    @classmethod
    def from_json(cls, data: dict, client: Client) -> Device:
        return cls(
            id=data["id"],
            id_v1=data.get("id_v1", ""),
            product_data=ProductData.from_json(data["product_data"]),
            metadata=MetaData.from_json(data["metadata"]),
            identify=data.get("identify", {}),
            services=[Service(**i) for i in data["services"]],
            type=data["type"],
            _client=client,
            _raw=data,
        )


class Owner(NamedTuple):
    rid: str
    rtype: str


@dataclass
class On:
    on: bool

    @classmethod
    def from_json(cls, data: dict) -> On:
        return cls(on=data["on"])

    def to_json(self):
        return {"on": self.on}


@dataclass
class Dimming:
    brightness: float
    min_dim_level: float

    def to_json(self):
        return {
            "brightness": max(min(100.0, self.brightness), self.min_dim_level),
        }

    def set_brightness(self, brightness: float) -> float:
        self.brightness = max(min(100.0, brightness), self.min_dim_level)
        return self.brightness


@dataclass
class MirekSchema:
    mirek_minimum: int
    mirek_maximum: int

    def to_json(self):
        return {
            "mirek_maximum": self.mirek_maximum,
            "mirek_minimum": self.mirek_minimum,
        }


@dataclass
class ColourTemp:
    mirek: int
    mirek_valid: bool
    mirek_schema: MirekSchema

    @classmethod
    def from_json(cls, data: dict) -> ColourTemp:
        return cls(
            mirek=data["mirek"] or data["mirek_schema"]["mirek_minimum"],
            mirek_valid=data["mirek_valid"],
            mirek_schema=MirekSchema(**data["mirek_schema"]),
        )

    def validate(self, new_value: int) -> int:
        return max(
            min(self.mirek_schema.mirek_maximum, new_value), self.mirek_schema.mirek_minimum
        )

    def to_json(self):
        return {
            "mirek": self.validate(self.mirek),
        }

    def set_kelvin(self, temperature: int) -> int:
        self.mirek = self.validate(int(1000000 / temperature))
        return int(1000000 / self.mirek)

    def set(self, mirek: int) -> int:
        self.mirek = self.validate(mirek)
        return self.mirek


class ValidRGBColour(NamedTuple):
    valid: bool
    r: int
    g: int
    b: int

    @property
    def clamped(self) -> Tuple[int, ...]:
        return max(min(self.r, 255), 0), max(min(self.g, 255), 0), max(min(self.b, 255), 0)


@dataclass
class XYColour:
    x: float
    y: float
    sRGB_to_XYZ = [
        0.4124564,
        0.3575761,
        0.1804375,
        0.2126729,
        0.7151522,
        0.0721750,
        0.0193339,
        0.1191920,
        0.9503041,
    ]
    XYZ_to_sRGB = [
        3.2404542,
        -1.5371385,
        -0.4985314,
        -0.9692660,
        1.8760108,
        0.0415560,
        0.0556434,
        -0.2040259,
        1.0572252,
    ]
    # http://www.brucelindbloom.com/

    def to_json(self):
        return {"x": self.x, "y": self.y}

    @property
    def as_hex(self):
        r, g, b = self.to_rgb()
        return f"#{r:02x}{g:02x}{b:02x}"

    @staticmethod
    def matrix_times_array(matrix: list, arr: list) -> list:
        result = [0.0 for i in range(len(arr))]
        for i in range(len(arr)):
            for n in range(len(arr)):
                result[i] += matrix[i * 3 + n] * arr[n]
        return result

    def colour_from_xyz(self, x: float, y: float, z: float):
        # print(f"Colour from XYZ {x} - {y} - {z}")

        result = self.matrix_times_array(self.XYZ_to_sRGB, [x, y, z])

        red = GAMMA_CORRECTION.transform(result[0])
        green = GAMMA_CORRECTION.transform(result[1])
        blue = GAMMA_CORRECTION.transform(result[2])
        return red, green, blue

    def colour_from_xyy(self, x: float, y: float, Y: float):
        z = 1.0 - x - y
        return self.colour_from_xyz((Y / y) * x, Y, (Y / y) * z)

    def find_maximum_y(self, x: float, y: float, iterations: int = 10):
        bri = 1.0
        for i in range(iterations):
            colour = self.colour_from_xyy(x, y, bri)
            max_ = max(colour[0], colour[1], colour[2])
            bri = bri / max_
        return bri

    def to_rgb(self) -> tuple:
        Y = self.find_maximum_y(self.x, self.y)
        r, g, b = self.colour_from_xyy(self.x, self.y, Y)
        return (int(r * 255), int(g * 255), int(b * 255))

    def valid_rgb(self) -> ValidRGBColour:
        rgb = self.to_rgb()
        valid = not any(i > 255 for i in rgb) or not any(i < 0 for i in rgb)
        return ValidRGBColour(valid, rgb[0], rgb[1], rgb[2])

    @classmethod
    def from_rgb(cls, red: int, green: int, blue: int) -> XYColour:
        """
        Returns an XY Colour from given RGB
        """
        r = GAMMA_CORRECTION.inv_transform(red / 255.0)
        g = GAMMA_CORRECTION.inv_transform(green / 255.0)
        b = GAMMA_CORRECTION.inv_transform(blue / 255.0)
        # log.trace("Red: %s - Green: %s - Blue: %s", red, green, blue)
        result = cls.matrix_times_array(cls.sRGB_to_XYZ, [r, g, b])
        # https://viereck.ch/hue-xy-rgb/ColorSpace.js
        X = result[0]
        Y = result[1]
        Z = result[2]
        print(f"{X=} - {Y=} - {Z=}")
        # log.trace("X: %s - Y: %s - Z: %s", X, Y, Z)
        try:
            x = X / (X + Y + Z)
            y = Y / (X + Y + Z)
            print("x: %s - y: %s", x, y)
        except ZeroDivisionError:
            x = 1.0
            y = 1.0
        return cls(x=max(min(1.0, x), 0.0), y=max(min(1.0, y), 0.0))

    def clamp(self, gamut: ColourGamut):
        self.x = max(min(self.x, gamut.max_x), gamut.min_x)
        self.y = max(min(self.y, gamut.max_y), gamut.min_y)
        return self

    @classmethod
    def from_xy(cls, x: float, y: float) -> XYColour:
        return cls(x=max(min(1.0, x), 0.0), y=max(min(1.0, y), 0.0))

    @classmethod
    def from_hex(cls, hex_code: str) -> XYColour:
        hex_code = hex_code.replace("#", "")
        r, g, b = tuple(int(hex_code[i : i + 2], 16) for i in (0, 2, 4))
        return cls.from_rgb(r, g, b)

    def set(self, x: float, y: float) -> XYColour:
        self.x = max(min(1.0, x), 0.0)
        self.y = max(min(1.0, y), 0.0)
        return self

    def set_random(self):
        return self.set(random.random(), random.random())


@dataclass
class ColourGamut:
    red: XYColour
    green: XYColour
    blue: XYColour

    @classmethod
    def from_json(cls, data: dict) -> ColourGamut:
        return cls(
            red=XYColour(**data["red"]),
            green=XYColour(**data["green"]),
            blue=XYColour(**data["blue"]),
        )

    def to_json(self):
        return {
            "red": self.red.to_json(),
            "green": self.green.to_json(),
            "blue": self.blue.to_json(),
        }

    @property
    def min_x(self):
        return min(self.red.x, self.green.x, self.blue.x)

    @property
    def max_x(self):
        return max(self.red.x, self.green.x, self.blue.x)

    @property
    def min_y(self):
        return min(self.red.y, self.green.y, self.blue.y)

    @property
    def max_y(self):
        return max(self.red.y, self.green.y, self.blue.y)


@dataclass
class Colour:
    xy: XYColour
    gamut: Optional[ColourGamut]
    gamut_type: Optional[str]

    @classmethod
    def from_json(cls, data: dict) -> Colour:
        return cls(
            xy=XYColour(**data["xy"]),
            gamut=ColourGamut.from_json(data["gamut"]),
            gamut_type=data["gamut_type"],
        )

    @classmethod
    def from_xy(cls, x: float, y: float) -> Colour:
        return cls(xy=XYColour.from_xy(x, y), gamut=None, gamut_type=None)

    def to_json(self):
        return {
            "xy": self.xy.to_json(),
        }

    @property
    def as_hex(self):
        return self.xy.as_hex

    @property
    def valid_rgb(self) -> ValidRGBColour:
        return self.xy.valid_rgb()

    def set(self, x: float, y: float) -> XYColour:
        return self.xy.set(x, y)

    def replace(self, xy_colour: XYColour) -> XYColour:
        self.xy = xy_colour
        return self.xy

    def set_rgb(self, red: int, green: int, blue: int) -> XYColour:
        self.xy = XYColour.from_rgb(red, green, blue)
        return self.xy

    def set_hex(self, hex_code: str) -> XYColour:
        self.xy = XYColour.from_hex(hex_code)
        return self.xy

    def set_random(self):
        self.xy.set_random()
        return self.xy


@dataclass
class Dynamics:
    status: str
    status_values: List[str]
    speed: float
    speed_valid: bool

    @classmethod
    def from_json(cls, data: dict) -> Dynamics:
        return cls(
            status=data["status"],
            status_values=data["status_values"],
            speed=data["speed"],
            speed_valid=data["speed_valid"],
        )


@dataclass
class Alert:
    action_values: List[str]


class Signal(Enum):
    no_signal = "no_signal"
    on_off = "on_off"
    on_off_color = "on_off_color"
    alternating = "alternating"


@dataclass
class Signaling:
    signal: Signal
    duration: int
    colours: List[Colour]

    @property
    def colors(self) -> List[Colour]:
        return self.colours

    @classmethod
    def from_json(cls, data: dict) -> Signaling:
        return cls(
            signal=Signal(data.get("signal", "no_signal")),
            duration=data.get("duration", 0),
            colours=data.get("colors", []),
        )

    def to_json(self) -> dict:
        return {
            "signal": self.signal.value,
            "duration": max(min(65534000, self.duration), 0),
            "colors": [c.to_json() for c in self.colors],
        }


@dataclass
class Light:
    id: str
    id_v1: str
    owner: Owner
    metadata: MetaData
    _on: On
    dimming: Dimming
    dimming_delta: dict
    colour_temperature: ColourTemp
    colour_temperature_delta: dict
    colour: Colour
    dynamics: Dynamics
    _alert: Alert
    signaling: Signaling
    mode: str
    type: str
    _client: Client
    _lock: asyncio.Lock
    _raw: dict
    _last_update: str

    def __repr__(self):
        return f"<Hue Light {self.name=} {self.on=} {self.type=}>"

    def __str__(self):
        return f"{self.name}\n{self.last_update}"

    @property
    def name(self):
        return self.metadata.name

    @property
    def url(self):
        return URL(f"/clip/v2/resource/light/{self.id}")

    @property
    def on(self):
        return self._on.on

    @property
    def last_update(self) -> str:
        return self._last_update

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        data = await self.edit()
        ret = ""
        desc = "\n".join([e["description"] for e in data.get("errors", [])])
        if desc:
            ret = f"{self.name} had the following error: {desc}."
        return ret

    @classmethod
    def from_json(cls, data: dict, client: Client) -> Light:
        return cls(
            id=data["id"],
            id_v1=data.get("id_v1", ""),
            owner=Owner(**data["owner"]),
            metadata=MetaData.from_json(data["metadata"]),
            _on=On(**data["on"]),
            dimming=Dimming(**data["dimming"]),
            dimming_delta=data["dimming_delta"],
            colour_temperature=ColourTemp.from_json(data["color_temperature"]),
            colour_temperature_delta=data["color_temperature_delta"],
            colour=Colour.from_json(data["color"]),
            dynamics=Dynamics.from_json(data["dynamics"]),
            _alert=Alert(**data["alert"]),
            signaling=Signaling.from_json(data.get("signalning", {})),
            mode=data["mode"],
            type=data["type"],
            _client=client,
            _lock=asyncio.Lock(),
            _raw=data,
            _last_update="",
        )

    def to_json(self) -> dict:
        return {
            "dimming": self.dimming.to_json(),
            "on": self._on.to_json(),
            "color": self.colour.to_json(),
            "color_temperature": self.colour_temperature.to_json(),
        }

    def set_xy(self, x: float, y: float) -> XYColour:
        """Set the light x,y colour values

        Note: This function, along with all the 'set' methods do not
        perform the change but rather need an awaited call to edit them.
        Consider using `async with light:` instead or remember to do
        `await light.edit()` when done making changes.
        """
        return self.colour.set(x, y)

    def set_rgb(self, red: float, green: float, blue: float) -> XYColour:
        return self.colour.set_rgb(red, green, blue)

    def set_hex(self, hex_code: str) -> XYColour:
        return self.colour.set_hex(hex_code)

    def set_brightness(self, brightness: float) -> float:
        """Set the light brightness and return the new brightness value

        Note: This function, along with all the 'set' methods do not
        perform the change but rather need an awaited call to edit them.
        Consider using `async with light:` instead or remember to do
        `await light.edit()` when done making changes.
        """
        return self.dimming.set_brightness(brightness)

    def set_colour_temperature(self, mirek: int) -> int:
        return self.colour_temperature.set(mirek)

    def set_colour_temperature_k(self, temperature: int) -> int:
        return self.colour_temperature.set_kelvin(temperature)

    def set_random_colour(self):
        return self.colour.set_random()

    def update(self, event: HueEvent):
        updated = ""
        for new in event.data:
            if new["id"] != self.id:
                continue
            if "on" in new:
                self._on = On(**new["on"])
                updated += "- Turned " + ("On.\n" if self.on else "Off.\n")
            if "color" in new:
                new_colour = XYColour(**new["color"]["xy"])
                if self.colour != new_colour:
                    self.set_xy(new_colour.x, new_colour.y)
                    updated += f"- Colour changed to x={new_colour.x} y={new_colour.y}.\n"
            if "color_temperature" in new:
                temp = new["color_temperature"]["mirek"]
                if temp is not None and self.colour_temperature.mirek != temp:
                    self.set_colour_temperature(temp)
                    updated += f"- Colour temperature changed to {temp}.\n"
            if "dimming" in new:
                br = new["dimming"]["brightness"]
                if self.dimming.brightness != br:
                    self.set_brightness(br)
                    updated += f"- brightness set tp {br}%.\n"
        if updated:
            ts = f"<t:{int(event.datetime.timestamp())}:R>"
            self._last_update = f"Last update {ts}\n{updated}"

    async def edit(self, max_retries: Optional[int] = None, _bypass_lock: bool = False):
        """
        This function actually calls the PUT request on the bridge for this light

        max_retries can limit the number of attempts we try to remake the same request.
        When we're flashing the lights we don't want to overload it since
        flashing the lights constantly if they fail is not good. Everything else
        is meant to be low frequency so has a default max retries of 5.
        """
        if not _bypass_lock:
            # We only want to bypass the lock when editing inside the flash function
            # since that will be handling multiple requests b2b2b and already acquires the lock
            # we need a simple way to bypass it for all other single requests.
            await self._lock.acquire()
        try:
            body = self.to_json()
            # log.verbose("Light - edit - body: %s", body)
            data = await self._client.request("PUT", self.url, body=body, max_retries=max_retries)
            for error in data.get("errors", []):
                log.error("%s Error: %s", self.name, error["description"])
            for item in data.get("data", []):
                # log.trace("Light - response - data: %s", item)
                for error in item.get("errors", []):
                    log.error("Item %s Error: %s", self.name, error)
            return data
        except Exception:
            log.exception("Error editing light %r", self)
        finally:
            if not _bypass_lock:
                self._lock.release()

    async def flash(
        self, xy_1: Tuple[float, ...], xy_2: Tuple[float, ...], number: int, freq: float
    ):
        async with self._lock:
            old_colour = self.colour.to_json()
            on = self.on
            if not self.on:
                # if the light is not turned on
                # turn it on and check for errors
                # If it has any errors we may want to just ignore it
                # for the rest of this function
                self._on.on = not self.on
                ret = await self.edit(max_retries=1, _bypass_lock=True)
                if ret.get("errors", []):
                    log.info(
                        "%s saw error turning on, ignoring the rest of the flashing.", self.name
                    )
                    return
            old_brightness = self.dimming.to_json()
            colour_1 = XYColour(xy_1[0], xy_1[1])
            colour_2 = XYColour(xy_2[0], xy_2[1])
            for i in range(number):
                # async with self:
                self.colour.replace(colour_1)
                self.set_brightness(100.0)
                await self.edit(max_retries=1, _bypass_lock=True)

                await asyncio.sleep(freq)

                self.colour.replace(colour_2)
                await self.edit(max_retries=1, _bypass_lock=True)

                await asyncio.sleep(freq)

            self.set_xy(old_colour["xy"]["x"], old_colour["xy"]["y"])
            self._on.on = on
            self.set_brightness(old_brightness["brightness"])
            await self.edit(max_retries=5, _bypass_lock=True)

    async def switch(self):
        """Switch the light state from on to off"""
        self._on.on = not self.on
        return await self.edit()

    async def turn_on(self):
        self._on.on = True
        return await self.edit()

    async def turn_off(self):
        self._on.on = False
        return await self.edit()

    async def alert(self):
        return await self._client.request("PUT", self.url, body={"alert": {"action": "breathe"}})

    async def edit_temperature(self, mirek: int):
        self.set_colour_temperature(mirek)
        return await self.edit()

    async def edit_temperature_k(self, temperature: int):
        self.set_colour_temperature_k(temperature)
        return await self.edit()

    async def edit_brightness(self, brightness: float):
        self.set_brightness(brightness)
        return await self.edit()

    async def edit_colour(self, new_colour: XYColour):
        self.colour.xy = new_colour
        return await self.edit()

    async def edit_colour_rgb(self, red: int, green: int, blue: int):
        new_colour = XYColour.from_rgb(red, green, blue)
        return await self.edit_colour(new_colour)

    async def edit_colour_hex(self, hex_code: str):
        new_colour = XYColour.from_hex(hex_code)
        return await self.edit_colour(new_colour)

    async def edit_xy(self, x: float, y: float):
        self.set_xy(x, y)
        return await self.edit()


class EventType(Enum):
    ADD = "add"
    UPDATE = "update"
    DELETE = "delete"


class HueEvent:
    def __init__(
        self, creationtime: str, data: List[dict], id: str, type: EventType, timezone: ZoneInfo
    ):
        self.creationtime = creationtime
        self.data = data
        self.id = id
        self.type = EventType(type)
        self.timezone = timezone

    @property
    def datetime(self) -> datetime:
        dt = datetime.strptime(self.creationtime, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
        return dt.astimezone(tz=self.timezone)


class Client:
    def __init__(self, ip: str, username: Optional[str] = None, clientkey: Optional[str] = None):
        self.ip = ip
        self.session: aiohttp.ClientSession = aiohttp.ClientSession(
            base_url=URL(f"https://{ip}"),
            connector=aiohttp.TCPConnector(ssl=False, limit_per_host=3),
        )
        self.username = username
        self.clientkey = clientkey
        if self.username and self.clientkey:
            self.session.headers["hue-application-key"] = self.username
        self.name = "TrustyCogs#hue-cog"
        self._devices: Dict[str, Device] = {}
        self._lights: Dict[str, Light] = {}
        self._closing = False
        self._last_event_id = ""
        self._loop = asyncio.create_task(self.__event_reader())
        self.bridge = None
        self.bridge_device = None
        self.max_retries = 5

    def __repr__(self):
        return f"<Hue Client {self.ip=}>"

    async def close(self):
        self._closing = True
        if not self.session.closed:
            await self.session.close()
        self._loop.cancel()

    @property
    def id(self) -> str:
        if self.bridge is None:
            return ""
        return self.bridge.id

    @property
    def bridge_name(self) -> str:
        if self.bridge_device is None:
            return ""
        return self.bridge_device.name

    @property
    def timezone(self) -> ZoneInfo:
        if self.bridge is None:
            return ZoneInfo("UTC")
        return ZoneInfo(self.bridge.time_zone["time_zone"])

    async def initialize(self):
        if self.authed:
            await self.get_bridge()
            devices = await self.get_devices()
            for device in devices:
                for service in device.services:
                    if service.rid == self.id:
                        self.bridge_device = device

    @property
    def authed(self) -> bool:
        return self.clientkey is not None

    async def request(
        self,
        method: str,
        url: str,
        body: Optional[dict] = None,
        params: Optional[dict] = None,
        max_retries: Optional[int] = None,
    ) -> dict:

        retries = 0
        backoff = ExponentialBackoff()
        if max_retries is None:
            max_retries = self.max_retries

        while retries < max_retries:
            retries += 1
            if retries > 1:
                delay = backoff.delay()
                log.debug("Received an error code, retrying in %s seconds", delay)
                await asyncio.sleep(delay)

            async with self.session.request(method, url, json=body, params=params) as resp:
                if resp.status == 503:
                    continue
                if resp.status == 429:
                    continue

                resp.raise_for_status()
                data = await resp.json()
                # data["status"] = resp.status
            # log.verbose("Light - request - data: %s", data)
            return data
        raise HueError(f"There was an error contacting bridge {self.ip}")

    async def __event_reader(self):
        await self.initialize()
        connect_attempts = 0
        headers = {
            "Accept": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "close",
        }
        while not self._closing:
            connect_attempts += 1
            if self._last_event_id:
                headers["last-event-id"] = self._last_event_id
            try:
                async with self.session.request(
                    "GET",
                    URL("/eventstream/clip/v2"),
                    timeout=aiohttp.ClientTimeout(total=0, sock_read=90),
                    headers=headers,
                ) as resp:
                    async for line in resp.content:
                        # log.info("Stream event saw %s", line.decode())
                        await self._parse_event(line)
            except Exception:
                log.exception("Error on event stream for %s", self.ip)

    async def _parse_event(self, msg: bytes):
        try:
            line = msg.decode().strip()
            if not line or ":" not in line:
                return
            key, value = line.split(":", 1)
            if not key:
                return
            if key == "id":
                self._last_event_id = value
                return
            if key == "data":
                events = json.loads(value)
                for event_dict in events:
                    try:
                        event = HueEvent(**event_dict, timezone=self.timezone)
                    except Exception:
                        log.error("Unknown event type")
                        continue

                    if event.type is EventType.UPDATE:
                        for item in event.data:
                            if item["type"] != "light":
                                continue
                            item_id = item["id"]
                            if item["id"] not in self._lights:
                                continue
                            self._lights[item_id].update(event)

        except Exception:
            log.exception("Error parsing event on %s", self.ip)

    async def auth(self):
        data = await self.request(
            "POST",
            URL("/api"),
            body={"devicetype": self.name, "generateclientkey": True},
        )
        for resp in data:
            if "success" in resp:
                self.username = resp["success"]["username"]
                self.clientkey = resp["success"]["clientkey"]
                self.session.headers["hue-application-key"] = self.username
                return resp
            if "error" in resp:
                raise HueAuthError(resp["error"])
        return data

    @property
    def devices(self) -> List[Device]:
        return list(self._devices.values())

    @property
    def lights(self) -> List[Light]:
        return list(self._lights.values())

    async def get_light_named(self, name: str) -> Optional[Light]:
        if not self.lights:
            await self.get_lights()
        for light in self.lights:
            if name.lower() in light.name.lower():
                return light
        return None

    async def get_lights(self):
        data = await self.request("GET", URL("/clip/v2/resource/light"))
        for light in data["data"]:
            self._lights[light["id"]] = Light.from_json(light, self)
        return self.lights

    async def get_devices(self) -> List[Device]:
        data = await self.request("GET", URL("/clip/v2/resource/device"))
        for d in data["data"]:
            self._devices[d["id"]] = Device.from_json(d, self)
        return self.devices

    async def get_bridge(self) -> Optional[Bridge]:
        data = await self.request("GET", URL("/clip/v2/resource/bridge"))
        b = data.get("data", [])
        if len(b) != 1:
            log.info("Attempted to get bridge info but found %s bridges.", len(b))
            return
        self.bridge = Bridge(**b[0])
        return self.bridge


if __name__ == "__main__":
    hex_code = "3498DB"
    colour = XYColour.from_hex(hex_code)
    r, g, b = tuple(int(hex_code[i : i + 2], 16) for i in (0, 2, 4))
    print(str((r, g, b)))
    print(f"{colour.x}, {colour.y}")
    print(colour.valid_rgb())
    # print(GAMMA_CORRECTION.inv_transform(0.5))
