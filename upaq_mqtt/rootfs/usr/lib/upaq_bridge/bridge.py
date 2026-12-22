"""Follows the UP-AirQuality sensors in Protect and mirrors them to MQTT.

Each reading has its own retained state topic and is only sent when it
changed, at most once per min_interval per reading; the latest value is
always the one sent. Settings, firmware and connection state are sent when
they change. Commands from Home Assistant are written back to Protect.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
import json
import logging
import math
from pathlib import Path

import aiomqtt

from . import discovery as d
from .jsontypes import Json, JsonObject, section
from .protect import AuthError, Bootstrap, CertificateMismatch, Protect, ProtectError, decode_update

LOGGER = logging.getLogger(__name__)

SENSOR_TYPE = "UP-AirQuality"
FIRMWARE_FIELDS = ("firmwareVersion", "latestFirmwareVersion", "fwUpdateState")
# Retry delays after errors, in seconds: a console restarting for an update
# is back within minutes, so the bridge follows it again within a minute
BACKOFF = (5, 15, 60)
# Pause after a refused login, so a wrong password cannot hammer the login
AUTH_PAUSE = 300
# Pause before reading the bootstrap again after sensors came or went, so a
# flapping sensor cannot make the bridge hammer the console
RESYNC_PAUSE = 5.0
# Commands from MQTT: at most this many waiting (the newest value per control
# replaces a waiting one), and at least this many seconds between two writes
# to Protect
MAX_COMMANDS = 64
COMMAND_GAP = 1.0

Publish = Callable[[str, str, bool], Awaitable[None]]
# Reads the retained messages on topic filters: topic -> payload
Retained = Callable[[list[str]], Awaitable[dict[str, str]]]
MIGRATE = json.dumps({"migrate_discovery": True})
# The MQTT payload Home Assistant shows as unknown
UNKNOWN = "None"


class Resync(Exception):
    """Sensors were added or removed in Protect: read the bootstrap again."""


def deep_merge(base: JsonObject, changes: JsonObject) -> None:
    for field, value in changes.items():
        current = base.get(field)
        if isinstance(value, dict) and isinstance(current, dict):
            deep_merge(current, value)
        else:
            base[field] = value


def payload(value: Json) -> str:
    """A reading as MQTT payload: 4.59, 656, or the text itself."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if isinstance(value, str) else json.dumps(value)


def display_names(devices: list[JsonObject]) -> dict[str, str]:
    """Device names by sensor key; equal names get the end of the MAC."""
    names = {d.device_key(dev): str(dev.get("name") or "Protect Air Quality") for dev in devices}
    seen: dict[str, int] = {}
    for name in names.values():
        seen[name] = seen.get(name, 0) + 1
    return {key: f"{name} ({key[-6:]})" if seen[name] > 1 else name for key, name in names.items()}


def is_connected(device: JsonObject) -> bool:
    if "isConnected" in device:
        return bool(device["isConnected"])
    return device.get("state", "CONNECTED") == "CONNECTED"


def _component_topics(component: JsonObject) -> list[str]:
    """The retained topics a discovery component reads, full or abbreviated."""
    return [
        t
        for f in ("state_topic", "stat_t", "json_attributes_topic", "json_attr_t")
        if isinstance(t := component.get(f), str) and t
    ]


class Bridge:
    def __init__(
        self,
        publish: Publish,
        protect: Protect,
        ctx: d.Context,
        *,
        controls: bool,
        min_interval: int,
        store: Path,
        retained: Retained | None = None,
        migrate_wait: float = 2.0,
        command_gap: float = COMMAND_GAP,
    ) -> None:
        self._publish = publish
        self._retained = retained
        self._migrate_wait = migrate_wait
        self._protect = protect
        self._ctx = ctx
        self._controls = controls
        self._min_interval = min_interval
        self._store = store
        self.sensors: dict[str, JsonObject] = {}  # sensor key -> Protect device
        self._ids: dict[Json, str] = {}  # Protect id -> sensor key
        self._names: dict[str, str] = {}
        self._sent: dict[str, str] = {}  # topic -> last payload sent
        self._last: dict[str, float] = {}  # reading topic -> time sent
        self._pending: dict[str, str] = {}  # reading topic -> held payload
        self._wake = asyncio.Event()
        # sensor key -> entity -> (platform, the retained topics it reads)
        self._announced: dict[str, dict[str, tuple[Json, list[str]]]] = {}
        self._commands: dict[str, str] = {}  # command topic -> newest payload
        self._command_ready = asyncio.Event()
        self._command_gap = command_gap

    # --- MQTT ----------------------------------------------------------------
    async def _send(self, topic: str, value: str, retain: bool = True) -> None:
        await self._publish(topic, value, retain)
        self._sent[topic] = value
        LOGGER.debug("%s = %s", topic, value)

    async def _changed(self, topic: str, value: str) -> None:
        if self._sent.get(topic) != value:
            await self._send(topic, value)

    async def _reading(self, topic: str, value: str, now: float) -> None:
        """Sends a changed reading, or holds it until min_interval has passed."""
        if self._sent.get(topic) == value:
            self._pending.pop(topic, None)
            return
        if now >= self._last.get(topic, -math.inf) + self._min_interval:
            self._pending.pop(topic, None)
            self._last[topic] = now
            await self._send(topic, value)
        else:
            self._pending[topic] = value
            self._wake.set()

    async def flush_loop(self) -> None:
        """Sends held readings once their interval has passed."""
        loop = asyncio.get_running_loop()
        while True:
            self._wake.clear()
            if not self._pending:
                await self._wake.wait()
                continue
            due = min(self._last[t] + self._min_interval for t in self._pending)
            if due > loop.time():
                # A reading held meanwhile may be due earlier: wake up for it
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(due - loop.time()):
                        await self._wake.wait()
                continue
            now = loop.time()
            for topic in list(self._pending):
                if now >= self._last[topic] + self._min_interval:
                    # Each send yields: a reading that came in meanwhile may
                    # have replaced or dropped the held value
                    value = self._pending.pop(topic, None)
                    if value is None:
                        continue
                    self._last[topic] = now
                    await self._send(topic, value)

    # --- Sensors ---------------------------------------------------------------
    def _known(self) -> set[str]:
        """The sensors followed last time. A file with anything but a list of
        keys is set aside. An empty answer removes nothing: only the entities
        of sensors that left Protect since the last run then stay behind."""
        try:
            raw = self._store.read_bytes()
        except FileNotFoundError:
            return set()  # the first start
        except OSError as err:
            LOGGER.warning("Could not read the sensor list: %s", err)
            return set()
        try:
            stored: Json = json.loads(raw)
        except ValueError:
            stored = None
        if isinstance(stored, list):
            keys = [key for key in stored if isinstance(key, str)]
            if len(keys) == len(stored):
                return set(keys)
        broken = self._store.with_name(f"{self._store.name}.broken")
        try:
            self._store.replace(broken)
        except OSError as err:
            LOGGER.warning("The sensor list %s is damaged and stays there: %s", self._store, err)
        else:
            LOGGER.warning("The sensor list %s was damaged, moved to %s", self._store, broken)
        return set()

    def _forget(self, topics: list[str]) -> None:
        """Drops what the bridge holds for topics it no longer serves."""
        for topic in topics:
            self._sent.pop(topic, None)
            self._pending.pop(topic, None)
            self._last.pop(topic, None)

    async def setup(self, bootstrap: Bootstrap) -> None:
        devices = [
            dev
            for dev in bootstrap.get("sensors") or []
            if isinstance(dev, dict)
            and dev.get("type") == SENSOR_TYPE
            and dev.get("id")
            and d.sensor_key(dev)
        ]
        previous = set(self.sensors)
        self.sensors = {d.device_key(dev): dev for dev in devices}
        self._ids = {dev["id"]: key for key, dev in self.sensors.items()}
        self._names = display_names(devices)
        LOGGER.info(
            "Following %d UP-AirQuality sensor(s): %s",
            len(self.sensors),
            ", ".join(self._names.values()) or "none",
        )

        # What the broker holds from earlier runs: the device messages, and
        # the single entity topics of the versions before 2.1.0
        prefix = self._ctx.prefix
        known = self._known() | previous | set(self.sensors)
        filters = [
            f for key in known for f in (d.device_topic(prefix, key), d.legacy_filter(prefix, key))
        ]
        held = await self._retained(filters) if self._retained and filters else {}

        def singles(key: str) -> list[str]:
            # <prefix>/<component>/<node>/<object>/config; the prefix may hold "/"
            node = f"protect_air_quality_{key}"
            return [
                t
                for t, v in held.items()
                if v
                and t.startswith(f"{prefix}/")
                and t.removeprefix(f"{prefix}/").split("/")[1:2] == [node]
            ]

        # Sensors removed from Protect since the last run: remove their entities
        for key in known - set(self.sensors):
            LOGGER.info("Sensor %s is gone from Protect, removing its entities", key)
            for topic in [d.device_topic(prefix, key), *singles(key), *d.state_topics(key)]:
                await self._send(topic, "")
            # Nothing held back may bring a value of it back later
            self._forget(
                [
                    t
                    for t in [*self._sent, *self._pending, *self._last]
                    if t.startswith(f"{d.base_topic(key)}/")
                ]
            )
            self._announced.pop(key, None)
        try:
            self._store.write_text(json.dumps(sorted(self.sensors)))
        except OSError as err:
            LOGGER.warning("Could not save the sensor list: %s", err)

        # Entities announced one by one before: Home Assistant hands them over
        # to the device message, with entity IDs and history
        moved = [t for key in self.sensors for t in singles(key)]
        for topic in moved:
            await self._send(topic, MIGRATE)
        for key in self.sensors:
            await self._announce(key, held.get(d.device_topic(prefix, key)))
        if moved:
            await asyncio.sleep(self._migrate_wait)
            for topic in moved:
                await self._send(topic, "")
            LOGGER.info("%d entities moved to device discovery", len(moved))

        now = asyncio.get_running_loop().time()
        for key in self.sensors:
            await self._update(key, self.sensors[key], now, initial=True)

    async def _announce(self, key: str, before: str | None = None) -> None:
        """Sends the sensor's device message when it changed.

        Entities of the previous message that are gone (controls switched
        off, a safe zone removed in Protect) are first sent with their
        platform only, which removes them. The previous message is the one
        held by the broker at the start, later the last one sent.
        """
        payload = d.device_payload(self.sensors[key], self._names[key], self._ctx, self._controls)
        topic = d.device_topic(self._ctx.prefix, key)
        if before is not None or key not in self._announced:
            try:
                held: JsonObject = (json.loads(before) if before else {}).get("components") or {}
                old: dict[str, tuple[Json, list[str]]] = {
                    k: (v.get("platform") or v.get("p"), _component_topics(v))
                    for k, v in held.items()
                    if isinstance(v, dict)
                }
            except ValueError, AttributeError:
                old = {}
        else:
            old = self._announced[key]
        now: dict[str, tuple[Json, list[str]]] = {
            k: (v["platform"], _component_topics(v)) for k, v in payload["components"].items()
        }
        self._announced[key] = now
        gone: dict[str, JsonObject] = {
            k: {"platform": platform}
            for k, (platform, _) in old.items()
            if k not in now and platform
        }
        if gone:
            removal: d.DeviceMessage = {**payload, "components": {**payload["components"], **gone}}
            await self._send(topic, json.dumps(removal))
        await self._changed(topic, json.dumps(payload))
        # The retained states of removed entities go as well, so that nothing
        # stale is left on the broker or shows up when they come back
        used = {t for _, topics in now.values() for t in topics}
        own = f"{d.base_topic(key)}/"
        stale = sorted({t for k in gone for t in old[k][1] if t not in used and t.startswith(own)})
        for state_topic in stale:
            await self._send(state_topic, "")
        self._forget(stale)

    async def _update(
        self, key: str, changes: JsonObject, now: float, initial: bool = False
    ) -> None:
        """Publishes what changed on one sensor."""
        device = self.sensors[key]
        base = d.base_topic(key)
        if initial or "isConnected" in changes or "state" in changes:
            await self._changed(
                d.availability_topic(key), "online" if is_connected(device) else "offline"
            )
        if "name" in changes and not initial:
            self._names = display_names(list(self.sensors.values()))
            await self._announce(key)
        if isinstance(air_quality := changes.get("airQuality"), dict):
            if not initial and any(
                m in d.METRICS and m not in self._announced.get(key, {}) for m in air_quality
            ):
                await self._announce(key)  # a reading the sensor did not report before
            for metric, entry in air_quality.items():
                if metric not in d.METRICS or not isinstance(entry, dict):
                    continue
                full = section(section(device, "airQuality"), metric)
                if full.get("value") is not None:
                    await self._reading(f"{base}/{metric}", payload(full["value"]), now)
                elif "value" in entry:
                    # Switched off under Events to Capture: Protect sends no
                    # value any more. Unknown at once, not the last value.
                    self._pending.pop(f"{base}/{metric}", None)
                    await self._changed(f"{base}/{metric}", UNKNOWN)
                if full.get("status") is not None:
                    await self._changed(
                        f"{base}/{metric}/attributes", json.dumps({"status": full["status"]})
                    )
        if "airQualitySettings" in changes and not initial:
            await self._announce(key)  # safe zones and switches may have come or gone
        if initial or "airQuality" in changes or "airQualitySettings" in changes:
            await self._status(key)
        if initial or any(f in changes for f in FIRMWARE_FIELDS):
            await self._firmware(key)
        if self._controls and (
            initial or "airQualitySettings" in changes or "ledSettings" in changes
        ):
            await self._settings(key)

    async def _status(self, key: str) -> None:
        """Vape detection and the safe zones; sent at once, not throttled."""
        device = self.sensors[key]
        base = d.base_topic(key)
        readings = section(device, "airQuality")
        vape = readings.get("vape")
        if isinstance(vape, dict) and vape.get("status") is not None:
            # Protect rates the vape index "safe" until it detects vaping, and
            # "unknown" while the reading is switched off
            status = vape["status"]
            state = (
                "OFF"
                if status == "safe"
                else UNKNOWN
                if status == "unknown" or vape.get("value") is None
                else "ON"
            )
            await self._changed(f"{base}/vape_detected", state)
        for metric in d.threshold_metrics(device):
            zone = d.safe_zone(device, metric)
            entry = readings.get(metric)
            if not zone or not isinstance(entry, dict):
                continue
            await self._changed(
                f"{base}/{metric}/safe_zone", json.dumps({"low": zone[0], "high": zone[1]})
            )
            value = entry.get("value")
            state = (
                UNKNOWN
                if not isinstance(value, (int, float))
                else ("ON" if d.outside_safe_zone(value, zone) else "OFF")
            )
            await self._changed(f"{base}/{metric}/outside_safe_zone", state)

    async def _firmware(self, key: str) -> None:
        device = self.sensors[key]
        base = d.base_topic(key)
        fw, latest = device.get("firmwareVersion"), device.get("latestFirmwareVersion")
        if fw:
            await self._changed(f"{base}/firmware_version/state", str(fw))
        update = device.get("fwUpdateState") not in (None, "upToDate") or bool(
            latest and fw and latest != fw
        )
        await self._changed(f"{base}/firmware_update/state", "ON" if update else "OFF")

    async def _settings(self, key: str) -> None:
        device = self.sensors[key]
        base = d.base_topic(key)
        aqs = section(device, "airQualitySettings")
        led = section(device, "ledSettings")
        reverse: dict[Json, str] = {v: k for k, v in d.LED_METRICS.items()}
        values: JsonObject = {
            "led_brightness": aqs.get("ringLedBrightness"),
            "led_metric": reverse.get(aqs.get("ringLedMetric")),
            "status_light": None
            if led.get("isEnabled") is None
            else ("ON" if led["isEnabled"] else "OFF"),
            "night_mode": None
            if aqs.get("nightModeEnabled") is None
            else ("ON" if aqs["nightModeEnabled"] else "OFF"),
            "night_brightness": aqs.get("nightModeBrightness"),
        }
        for name, value in values.items():
            if value is not None:
                await self._changed(f"{base}/{name}/state", payload(value))
        for metric in d.event_metrics(device):
            on = section(aqs, f"{metric}Settings")["isEnabled"]
            await self._changed(f"{base}/events/{metric}/state", "ON" if on else "OFF")
        if (sensitivity := d.vape_sensitivity(device)) is not None:
            await self._changed(f"{base}/vape_sensitivity/state", payload(sensitivity))
        for metric in d.threshold_metrics(device):
            limits = section(aqs, f"{metric}Settings")
            for bound, field in d.BOUNDS.items():
                if limits.get(field) is not None:
                    await self._changed(
                        f"{base}/thresh/{metric}/{bound}/state", payload(limits[field])
                    )

    async def handle_packet(self, data: bytes) -> None:
        try:
            decoded = decode_update(data, "sensor", self._ids)
        except ValueError as err:
            LOGGER.debug("Undecodable update packet: %s", err)
            return
        if not decoded:
            return
        action, changes = decoded
        # Only a sensor the bridge follows going, or a new UP-AirQuality (or
        # one whose type the packet does not say), needs a new bootstrap
        if action.get("action") == "remove" and action.get("id") in self._ids:
            raise Resync
        if action.get("action") == "add" and changes.get("type") in (None, SENSOR_TYPE):
            raise Resync
        if action.get("action") in ("add", "remove"):
            return
        key = self._ids.get(action.get("id"))
        if key is None or not changes:
            return
        deep_merge(self.sensors[key], changes)
        await self._update(key, changes, asyncio.get_running_loop().time())

    async def offline(self) -> None:
        """The readings are no longer current. Before the first bootstrap of
        this connection the sensors are the ones followed last time."""
        for key in self.sensors or self._known():
            await self._changed(d.availability_topic(key), "offline")

    # --- Commands --------------------------------------------------------------
    def queue_command(self, topic: str, raw: str) -> None:
        """Takes a command from MQTT without waiting for Protect; the newest
        value per control wins, and the queue is bounded."""
        parts = topic.split("/")
        if not self._controls or len(parts) < 4 or parts[1] not in self.sensors:
            return
        if topic not in self._commands and len(self._commands) >= MAX_COMMANDS:
            LOGGER.warning("Too many commands waiting, ignoring %s", topic)
            return
        self._commands[topic] = raw
        self._command_ready.set()

    async def command_loop(self) -> None:
        """Writes the queued commands to Protect one after another."""
        while True:
            self._command_ready.clear()
            if not self._commands:
                await self._command_ready.wait()
                continue
            topic = next(iter(self._commands))
            raw = self._commands.pop(topic)
            try:
                await self.handle_command(topic, raw)
            except aiomqtt.MqttError:
                raise
            except Exception:
                LOGGER.exception("Command %s failed", topic)
            await asyncio.sleep(self._command_gap)

    async def handle_command(self, topic: str, raw: str) -> None:
        """up_airquality/<key>/<control>/set or .../thresh/<metric>/<bound>/set"""
        parts = topic.split("/")
        key = parts[1] if len(parts) > 2 else None
        if not self._controls or key not in self.sensors or parts[-1] != "set":
            return
        device = self.sensors[key]
        value = raw.strip()
        try:
            changes, state_topic, state = self._command(parts[2:-1], value, device)
        except (ValueError, KeyError) as err:
            LOGGER.warning("Ignoring %s = %r: %s", topic, value, err)
            return
        try:
            await self._protect.patch_sensor(str(device["id"]), changes)
        except ProtectError as err:
            LOGGER.error("Could not change %s: %s", self._names[key], err)
            return
        deep_merge(device, changes)
        await self._changed(f"{d.base_topic(key)}/{state_topic}", state)
        LOGGER.info("%s: %s set to %s", self._names[key], "/".join(parts[2:-1]), state)

    @staticmethod
    def _command(path: list[str], value: str, device: JsonObject) -> tuple[JsonObject, str, str]:
        def percent() -> int:
            number = float(value)
            if not 0 <= number <= 100:
                raise ValueError("not within 0 to 100")
            return round(number)

        def on_off() -> bool:
            if value.upper() not in ("ON", "OFF"):
                raise ValueError("not ON or OFF")
            return value.upper() == "ON"

        match path:
            case ["led_brightness"]:
                v = percent()
                return (
                    {"airQualitySettings": {"ringLedBrightness": v}},
                    "led_brightness/state",
                    str(v),
                )
            case ["led_metric"]:
                return (
                    {"airQualitySettings": {"ringLedMetric": d.LED_METRICS[value]}},
                    "led_metric/state",
                    value,
                )
            case ["status_light"]:
                on = on_off()
                return (
                    {"ledSettings": {"isEnabled": on}},
                    "status_light/state",
                    "ON" if on else "OFF",
                )
            case ["night_mode"]:
                on = on_off()
                return (
                    {"airQualitySettings": {"nightModeEnabled": on}},
                    "night_mode/state",
                    "ON" if on else "OFF",
                )
            case ["night_brightness"]:
                v = percent()
                return (
                    {"airQualitySettings": {"nightModeBrightness": v}},
                    "night_brightness/state",
                    str(v),
                )
            case ["events", metric]:
                if metric not in d.event_metrics(device):
                    raise ValueError("no such reading")
                on = on_off()
                return (
                    {"airQualitySettings": {f"{metric}Settings": {"isEnabled": on}}},
                    f"events/{metric}/state",
                    "ON" if on else "OFF",
                )
            case ["vape_sensitivity"]:
                if d.vape_sensitivity(device) is None:
                    raise ValueError("the sensor has no vape sensitivity")
                v = percent()
                return (
                    {"airQualitySettings": {"vapeSensitivitySettings": {"sensitivity": v}}},
                    "vape_sensitivity/state",
                    str(v),
                )
            case ["thresh", metric, bound]:
                if metric not in d.threshold_metrics(device) or bound not in d.BOUNDS:
                    raise ValueError("no such threshold")
                low, high = d.RANGES[metric]
                number = float(value)
                if not low <= number <= high:
                    raise ValueError(f"not within {low} to {high}")
                limit = int(number) if number.is_integer() else number
                return (
                    {"airQualitySettings": {f"{metric}Settings": {d.BOUNDS[bound]: limit}}},
                    f"thresh/{metric}/{bound}/state",
                    payload(limit),
                )
        raise ValueError("unknown control")

    # --- The bridge's own device ------------------------------------------------
    async def announce_bridge(self) -> None:
        """The bridge's device with the Protect connection sensor. Its state is
        only set by what the bridge finds: on when following Protect, off when
        Protect cannot be reached; starting or stopping the app changes nothing."""
        await self._send(d.bridge_topic(self._ctx.prefix), json.dumps(d.bridge_payload(self._ctx)))

    # --- Protect session ---------------------------------------------------------
    async def _bootstrap(self, reuse: bool) -> Bootstrap:
        """The bootstrap, with the current session when reuse is set."""
        if reuse:
            try:
                return await self._protect.bootstrap()
            except AuthError as err:
                if isinstance(err, CertificateMismatch):
                    raise
                LOGGER.info("Protect: %s, logging in again", err)
        await self._protect.login()
        return await self._protect.bootstrap()

    async def follow_protect(self) -> None:
        """Logs in, reads the bootstrap and follows the updates; never returns."""
        failures = 0
        # After a resync the session is still good: only read the bootstrap
        resync = False
        while True:
            started = asyncio.get_running_loop().time()
            try:
                bootstrap = await self._bootstrap(resync)
                resync = False
                await self.setup(bootstrap)
                await self._changed(d.PROTECT_CONNECTED, "ON")
                if not self.sensors:
                    LOGGER.warning("Protect has no UP-AirQuality sensor; checking again later")
                async with contextlib.aclosing(
                    self._protect.updates(str(bootstrap.get("lastUpdateId", "")))
                ) as packets:
                    async for packet in packets:
                        await self.handle_packet(packet)
                LOGGER.info("Protect closed the update stream")
            except Resync:
                LOGGER.info(
                    "Sensors changed in Protect, reading them again in %.0f s", RESYNC_PAUSE
                )
                await asyncio.sleep(RESYNC_PAUSE)
                resync = True
                continue
            except CertificateMismatch as err:
                # Never send the password to another certificate: stop, an
                # admin decides
                LOGGER.error(
                    "Certificate mismatch, configured fingerprint: %s found fingerprint: %s",
                    err.pinned,
                    err.presented,
                )
                LOGGER.error(
                    "If the console got a new certificate, set certificate_fingerprint to the "
                    "found fingerprint; the app stops until then"
                )
                await self.offline()
                raise
            except AuthError as err:
                LOGGER.error("Protect: %s", err)
                await self.offline()
                LOGGER.info("Logging in again in %d s", AUTH_PAUSE)
                await asyncio.sleep(AUTH_PAUSE)
                continue
            except ProtectError as err:
                # Protect cannot be reached (network, HTTP error): the only case
                # the connection sensor turns off
                LOGGER.warning("Protect: %s", err)
                await self._changed(d.PROTECT_CONNECTED, "OFF")
                await self.offline()
            except aiomqtt.MqttError:
                raise  # the broker is gone: __main__ connects again
            except Exception:
                # Data Protect sent in an unexpected shape, or any other error:
                # start over instead of stopping the bridge
                LOGGER.exception("Unexpected error while following Protect")
                await self.offline()
            # A connection that held for a while resets the backoff
            if asyncio.get_running_loop().time() - started > 120:
                failures = 0
            delay = BACKOFF[min(failures, len(BACKOFF) - 1)]
            failures += 1
            LOGGER.info("Connecting to Protect again in %d s", delay)
            await asyncio.sleep(delay)
