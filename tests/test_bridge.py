"""The bridge between Protect updates, MQTT and Home Assistant commands."""

import asyncio
import json

from conftest import KEY, FakeProtect, Recorder, packet, sensor
import pytest

from upaq_bridge import discovery as d
from upaq_bridge.bridge import Bridge, Resync
from upaq_bridge.protect import AuthError, CertificateMismatch, ProtectError

BASE = f"up_airquality/{KEY}"
ID = "5f0c1e2d3a4b5c6d7e8f9a0b"
DEVICE = f"homeassistant/device/up_airquality_{KEY}/config"


def components(mqtt, topic=DEVICE):
    return json.loads(mqtt.last(topic))["components"]


def update(changes, action="update", sensor_id=ID):
    return packet({"action": action, "modelKey": "sensor", "id": sensor_id}, changes)


@pytest.fixture
def make(ctx, tmp_path):
    def build(controls=False, min_interval=60, devices=None, held=None):
        mqtt, protect = Recorder(), FakeProtect()
        asked = []

        async def retained(filters):
            asked.extend(filters)
            return dict(held or {})

        bridge = Bridge(
            mqtt,
            protect,
            ctx,
            controls=controls,
            min_interval=min_interval,
            store=tmp_path / "sensors.json",
            retained=retained,
            migrate_wait=0,
        )
        bridge.asked = asked
        return (
            bridge,
            mqtt,
            protect,
            {"sensors": devices if devices is not None else [sensor()], "lastUpdateId": "u1"},
        )

    return build


async def test_setup_announces_and_publishes_everything(make):
    bridge, mqtt, _, boot = make()
    await bridge.setup(boot)
    assert mqtt.last(f"{BASE}/availability") == "online"
    assert mqtt.last(f"{BASE}/co2") == "655"
    assert mqtt.last(f"{BASE}/pm2p5") == "4.59"
    assert json.loads(mqtt.last(f"{BASE}/co2/attributes")) == {"status": "good"}
    assert mqtt.last(f"{BASE}/firmware_version/state") == "1.0.16"
    assert mqtt.last(f"{BASE}/firmware_update/state") == "OFF"
    assert components(mqtt)["co2"]["unique_id"] == f"up_aq_{KEY}_co2"
    assert [t for t in mqtt.topics() if t.endswith("/config")] == [DEVICE]
    # Controls off: no control entities, no settings published
    assert "led_brightness" not in components(mqtt)
    assert mqtt.last(f"{BASE}/led_brightness/state") is None
    assert all(retain for _, _, retain in mqtt.messages)


async def test_only_changed_readings_are_sent(make):
    bridge, mqtt, _, boot = make(min_interval=0)
    await bridge.setup(boot)
    mqtt.clear()
    await bridge.handle_packet(
        update({"airQuality": {"co2": {"value": 655}, "aqi": {"value": 20}}})
    )
    assert mqtt.topics() == [f"{BASE}/aqi"]


async def test_throttle_holds_and_sends_the_latest(make):
    bridge, mqtt, _, boot = make(min_interval=1)
    await bridge.setup(boot)
    flusher = asyncio.create_task(bridge.flush_loop())
    mqtt.clear()
    for value in (660, 670, 680):
        await bridge.handle_packet(update({"airQuality": {"co2": {"value": value}}}))
    assert mqtt.last(f"{BASE}/co2") is None
    await asyncio.sleep(1.2)
    assert [v for t, v, _ in mqtt.messages if t == f"{BASE}/co2"] == ["680"]
    # Back to the value already sent: nothing held, nothing sent
    await bridge.handle_packet(update({"airQuality": {"co2": {"value": 680}}}))
    flusher.cancel()


async def test_a_reading_dropped_while_flushing_does_not_stop_the_loop(make):
    bridge, mqtt, _, boot = make(min_interval=1)
    await bridge.setup(boot)
    flusher = asyncio.create_task(bridge.flush_loop())
    await bridge.handle_packet(
        update({"airQuality": {"co2": {"value": 660}, "pm2p5": {"value": 5.0}}})
    )
    mqtt.clear()

    # The flush of the first held reading waits on the broker ...
    sending, release = asyncio.Event(), asyncio.Event()

    async def slow(topic, value, retain):
        await mqtt(topic, value, retain)
        if not sending.is_set():
            sending.set()
            await release.wait()

    bridge._publish = slow
    await asyncio.wait_for(sending.wait(), 2)

    # ... while the other one goes back to the value already sent
    first = mqtt.topics()[0]
    other = {f"{BASE}/co2": ("pm2p5", 4.59), f"{BASE}/pm2p5": ("co2", 655)}[first]
    await bridge.handle_packet(update({"airQuality": {other[0]: {"value": other[1]}}}))
    release.set()
    await asyncio.sleep(0.1)

    assert not flusher.done()
    assert mqtt.topics() == [first]
    flusher.cancel()


async def test_status_change_is_sent_at_once(make):
    bridge, mqtt, _, boot = make(min_interval=3600)
    await bridge.setup(boot)
    await bridge.handle_packet(update({"airQuality": {"co2": {"value": 1500, "status": "poor"}}}))
    assert json.loads(mqtt.last(f"{BASE}/co2/attributes")) == {"status": "poor"}


async def test_new_reading_announces_its_entity(make):
    bridge, mqtt, _, boot = make(min_interval=0)
    await bridge.setup(boot)
    await bridge.handle_packet(update({"airQuality": {"voc": {"value": 107, "status": "good"}}}))
    assert components(mqtt)["voc"]["name"] == "VOC Index"
    assert mqtt.last(f"{BASE}/voc") == "107"


async def test_disconnected_sensor_turns_unavailable(make):
    bridge, mqtt, _, boot = make()
    await bridge.setup(boot)
    await bridge.handle_packet(update({"isConnected": False, "state": "DISCONNECTED"}))
    assert mqtt.last(f"{BASE}/availability") == "offline"


async def test_rename_updates_the_device(make):
    bridge, mqtt, _, boot = make()
    await bridge.setup(boot)
    await bridge.handle_packet(update({"name": "Office"}))
    assert json.loads(mqtt.last(DEVICE))["device"]["name"] == "Office"


async def test_firmware_update_available(make):
    bridge, mqtt, _, boot = make()
    await bridge.setup(boot)
    await bridge.handle_packet(update({"latestFirmwareVersion": "1.0.17"}))
    assert mqtt.last(f"{BASE}/firmware_update/state") == "ON"


async def test_added_sensor_reads_the_bootstrap_again(make):
    bridge, _, _, boot = make()
    await bridge.setup(boot)
    with pytest.raises(Resync):
        await bridge.handle_packet(update({}, action="add", sensor_id="other"))


async def test_other_devices_are_ignored(make):
    bridge, mqtt, _, boot = make(min_interval=0)
    await bridge.setup(boot)
    mqtt.clear()
    await bridge.handle_packet(update({"airQuality": {"co2": {"value": 999}}}, sensor_id="other"))
    assert mqtt.messages == []


async def test_gone_sensor_is_removed(make):
    bridge, _, _, boot = make()
    await bridge.setup(boot)
    bridge2, mqtt2, _, boot2 = make(devices=[])
    await bridge2.setup(boot2)
    assert mqtt2.last(DEVICE) == ""
    assert mqtt2.last(f"{BASE}/co2") == ""
    assert mqtt2.last(f"{BASE}/availability") == ""


async def test_equal_names_get_the_mac(make):
    other = sensor(id="x2", mac="00:00:5E:00:53:02")
    bridge, mqtt, _, boot = make(devices=[sensor(), other])
    await bridge.setup(boot)
    cfg = json.loads(mqtt.last("homeassistant/device/up_airquality_00005e005302/config"))
    assert cfg["device"]["name"] == "Living room (005302)"


async def test_single_entity_topics_are_handed_over(make):
    legacy = f"homeassistant/sensor/protect_air_quality_{KEY}/co2/config"
    bridge, mqtt, _, boot = make(
        held={legacy: '{"unique_id": "x"}', "homeassistant/sensor/other/co2/config": "{}"}
    )
    await bridge.setup(boot)
    assert (
        DEVICE in bridge.asked
        and f"homeassistant/+/protect_air_quality_{KEY}/+/config" in bridge.asked
    )
    sent = [(t, v) for t, v, _ in mqtt.messages if t in (legacy, DEVICE)]
    assert [t for t, _ in sent] == [legacy, DEVICE, legacy]
    assert json.loads(sent[0][1]) == {"migrate_discovery": True}
    assert sent[2][1] == ""
    assert mqtt.last("homeassistant/sensor/other/co2/config") is None


async def test_switched_off_controls_are_removed(make):
    on, mqtt_on, _, boot = make(controls=True)
    await on.setup(boot)
    before = mqtt_on.last(DEVICE)
    bridge, mqtt, _, boot = make(controls=False, held={DEVICE: before})
    await bridge.setup(boot)
    sent = [json.loads(v) for t, v, _ in mqtt.messages if t == DEVICE]
    assert sent[0]["components"]["led_brightness"] == {"platform": "number"}
    assert "led_brightness" not in sent[1]["components"]
    assert "co2" in sent[1]["components"]


async def test_unchanged_device_message_is_not_sent_again(make):
    bridge, mqtt, _, boot = make()
    await bridge.setup(boot)
    mqtt.clear()
    await bridge.handle_packet(update({"airQuality": {"co2": {"value": 700}}}))
    assert DEVICE not in mqtt.topics()


async def test_offline_when_protect_is_gone(make):
    bridge, mqtt, _, boot = make()
    await bridge.setup(boot)
    await bridge.offline()
    assert mqtt.last(f"{BASE}/availability") == "offline"


async def test_offline_before_the_bootstrap_uses_the_sensors_of_last_time(make):
    # After an MQTT reconnect the bridge starts over; a failing Protect login
    # must still take the readings held by the broker offline
    bridge, _, _, boot = make()
    await bridge.setup(boot)
    again, mqtt, _, _ = make()
    await again.offline()
    assert mqtt.last(f"{BASE}/availability") == "offline"


# --- Controls ------------------------------------------------------------------


async def test_controls_publish_settings(make):
    bridge, mqtt, _, boot = make(controls=True)
    await bridge.setup(boot)
    assert mqtt.last(f"{BASE}/led_brightness/state") == "40"
    assert mqtt.last(f"{BASE}/led_metric/state") == "Air Quality"
    assert mqtt.last(f"{BASE}/status_light/state") == "ON"
    assert mqtt.last(f"{BASE}/thresh/co2/high/state") == "1400"


@pytest.mark.parametrize(
    ("topic", "value", "changes", "state"),
    [
        ("led_brightness", "55", {"airQualitySettings": {"ringLedBrightness": 55}}, "55"),
        ("led_metric", "CO2", {"airQualitySettings": {"ringLedMetric": 0}}, "CO2"),
        ("status_light", "off", {"ledSettings": {"isEnabled": False}}, "OFF"),
        ("night_mode", "ON", {"airQualitySettings": {"nightModeEnabled": True}}, "ON"),
        (
            "thresh/co2/high",
            "1500",
            {"airQualitySettings": {"co2Settings": {"highThreshold": 1500}}},
            "1500",
        ),
    ],
)
async def test_commands_patch_protect(make, topic, value, changes, state):
    bridge, mqtt, protect, boot = make(controls=True)
    await bridge.setup(boot)
    await bridge.handle_command(f"{BASE}/{topic}/set", value)
    assert protect.patches == [(ID, changes)]
    assert mqtt.last(f"{BASE}/{topic}/state") == state


@pytest.mark.parametrize(
    ("topic", "value"),
    [
        ("led_brightness", "150"),
        ("led_metric", "PM2.5"),
        ("status_light", "maybe"),
        ("thresh/co2/high", "99999"),
        ("thresh/nope/high", "1"),
        ("unknown", "1"),
        ("thresh/temperature/high", "25"),  # the fixture's sensor offers no temperature threshold
    ],
)
async def test_invalid_commands_are_ignored(make, topic, value):
    bridge, _, protect, boot = make(controls=True)
    await bridge.setup(boot)
    await bridge.handle_command(f"{BASE}/{topic}/set", value)
    assert protect.patches == []


async def test_commands_need_controls(make):
    bridge, _, protect, boot = make(controls=False)
    await bridge.setup(boot)
    await bridge.handle_command(f"{BASE}/led_brightness/set", "55")
    assert protect.patches == []


async def test_failed_patch_keeps_the_state(make):
    bridge, mqtt, protect, boot = make(controls=True)
    await bridge.setup(boot)
    protect.fail = ProtectError("offline")
    await bridge.handle_command(f"{BASE}/led_brightness/set", "55")
    assert mqtt.last(f"{BASE}/led_brightness/state") == "40"


# --- Vape detection and safe zones ---------------------------------------------


def vape_sensor(status="safe", **extra):
    device = sensor(**extra)
    device["airQuality"] = {**device["airQuality"], "vape": {"value": 0, "status": status}}
    return device


async def test_vape_detected_follows_the_protect_status(make):
    bridge, mqtt, _, boot = make(devices=[vape_sensor()])
    await bridge.setup(boot)
    assert mqtt.last(f"{BASE}/vape_detected") == "OFF"
    await bridge.handle_packet(
        update({"airQuality": {"vape": {"value": 80, "status": "detected"}}})
    )
    assert mqtt.last(f"{BASE}/vape_detected") == "ON"


async def test_outside_safe_zone_at_once_without_throttle(make):
    bridge, mqtt, _, boot = make(min_interval=3600)
    await bridge.setup(boot)
    # The fixture's CO2 safe zone is 800 to 1400; 655 is below it
    assert mqtt.last(f"{BASE}/co2/outside_safe_zone") == "ON"
    assert json.loads(mqtt.last(f"{BASE}/co2/safe_zone")) == {"low": 800, "high": 1400}
    await bridge.handle_packet(update({"airQuality": {"co2": {"value": 1000}}}))
    assert mqtt.last(f"{BASE}/co2/outside_safe_zone") == "OFF"
    await bridge.handle_packet(update({"airQuality": {"co2": {"value": 1500}}}))
    assert mqtt.last(f"{BASE}/co2/outside_safe_zone") == "ON"
    assert mqtt.last(f"{BASE}/co2") == "655"  # the reading itself waits for min_interval


async def test_safe_zone_removed_in_protect_removes_its_sensor(make):
    bridge, mqtt, _, boot = make()
    await bridge.setup(boot)
    assert "co2_outside_safe_zone" in components(mqtt)
    mqtt.clear()
    await bridge.handle_packet(
        update(
            {"airQualitySettings": {"co2Settings": {"lowThreshold": None, "highThreshold": None}}}
        )
    )
    sent = [json.loads(v) for t, v, _ in mqtt.messages if t == DEVICE]
    assert sent[0]["components"]["co2_outside_safe_zone"] == {"platform": "binary_sensor"}
    assert "co2_outside_safe_zone" not in sent[-1]["components"]


async def test_new_safe_zone_adds_its_sensor(make):
    bridge, mqtt, _, boot = make()
    await bridge.setup(boot)
    await bridge.handle_packet(
        update(
            {"airQualitySettings": {"pm2p5Settings": {"lowThreshold": None, "highThreshold": 10}}}
        )
    )
    assert "pm2p5_outside_safe_zone" in components(mqtt)
    assert mqtt.last(f"{BASE}/pm2p5/outside_safe_zone") == "OFF"


async def test_event_switch_and_vape_sensitivity_commands(make):
    device = vape_sensor()
    device["airQualitySettings"]["vapeSensitivitySettings"] = {"isEnabled": True, "sensitivity": 50}
    device["airQualitySettings"]["co2Settings"]["isEnabled"] = True
    bridge, mqtt, protect, boot = make(controls=True, devices=[device])
    await bridge.setup(boot)
    assert mqtt.last(f"{BASE}/events/co2/state") == "ON"
    assert mqtt.last(f"{BASE}/vape_sensitivity/state") == "50"
    await bridge.handle_command(f"{BASE}/events/co2/set", "OFF")
    await bridge.handle_command(f"{BASE}/vape_sensitivity/set", "70")
    assert protect.patches == [
        (ID, {"airQualitySettings": {"co2Settings": {"isEnabled": False}}}),
        (ID, {"airQualitySettings": {"vapeSensitivitySettings": {"sensitivity": 70}}}),
    ]
    assert mqtt.last(f"{BASE}/events/co2/state") == "OFF"


# --- Readings switched off in Protect -------------------------------------------


async def test_switched_off_reading_turns_unknown_at_once(make):
    bridge, mqtt, _, boot = make(min_interval=3600)
    await bridge.setup(boot)
    # What Protect sends after unticking CO2 under Events to Capture
    await bridge.handle_packet(
        update({"airQuality": {"co2": {"value": None, "status": "unknown"}}})
    )
    assert mqtt.last(f"{BASE}/co2") == "None"
    assert json.loads(mqtt.last(f"{BASE}/co2/attributes")) == {"status": "unknown"}
    assert mqtt.last(f"{BASE}/co2/outside_safe_zone") == "None"


async def test_switched_on_again_the_value_returns(make):
    bridge, mqtt, _, boot = make(min_interval=0)
    await bridge.setup(boot)
    await bridge.handle_packet(
        update({"airQuality": {"co2": {"value": None, "status": "unknown"}}})
    )
    await bridge.handle_packet(update({"airQuality": {"co2": {"value": 900, "status": "neutral"}}}))
    assert mqtt.last(f"{BASE}/co2") == "900"
    assert mqtt.last(f"{BASE}/co2/outside_safe_zone") == "OFF"


async def test_switched_off_vape_is_unknown_not_detected(make):
    bridge, mqtt, _, boot = make(devices=[vape_sensor()])
    await bridge.setup(boot)
    await bridge.handle_packet(
        update({"airQuality": {"vape": {"value": None, "status": "unknown"}}})
    )
    assert mqtt.last(f"{BASE}/vape_detected") == "None"


# --- The bridge's own device and the certificate ---------------------------------

BRIDGE_DEVICE = "homeassistant/device/up_airquality_bridge/config"
CONNECTED = "up_airquality/bridge/protect"
PINNED, FOUND = "AA:" * 31 + "AA", "BB:" * 31 + "BB"


class SessionProtect(FakeProtect):
    """Logs in (or fails with error), then keeps the update stream open."""

    def __init__(self, error=None):
        super().__init__()
        self.error = error
        self.connected = asyncio.Event()

    async def login(self):
        if self.error:
            raise self.error

    async def bootstrap(self):
        return {"sensors": [sensor()], "lastUpdateId": "u1"}

    async def updates(self, _last):
        self.connected.set()
        await asyncio.Event().wait()
        yield b""


def session_bridge(ctx, tmp_path, protect):
    mqtt = Recorder()

    async def retained(_filters):
        return {}

    return Bridge(
        mqtt,
        protect,
        ctx,
        controls=False,
        min_interval=0,
        store=tmp_path / "sensors.json",
        retained=retained,
        migrate_wait=0,
    ), mqtt


async def test_the_bridge_device_has_the_protect_connection(ctx, tmp_path):
    bridge, mqtt = session_bridge(ctx, tmp_path, SessionProtect())
    await bridge.announce_bridge()
    comps = components(mqtt, BRIDGE_DEVICE)
    assert list(comps) == ["protect_connection"]
    assert comps["protect_connection"]["device_class"] == "connectivity"
    # Starting the app says nothing about Protect
    assert mqtt.last(CONNECTED) is None


async def test_the_connection_is_on_while_following_protect(ctx, tmp_path):
    protect = SessionProtect()
    bridge, mqtt = session_bridge(ctx, tmp_path, protect)
    task = asyncio.create_task(bridge.follow_protect())
    try:
        async with asyncio.timeout(2):
            await protect.connected.wait()
        assert mqtt.last(CONNECTED) == "ON"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_a_certificate_mismatch_logs_both_fingerprints_and_stops(ctx, tmp_path, caplog):
    protect = SessionProtect(CertificateMismatch(PINNED, FOUND))
    bridge, mqtt = session_bridge(ctx, tmp_path, protect)
    with pytest.raises(CertificateMismatch):
        async with asyncio.timeout(2):
            await bridge.follow_protect()
    assert f"configured fingerprint: {PINNED} found fingerprint: {FOUND}" in caplog.text
    assert mqtt.last(CONNECTED) is None  # Protect answered; it is not out of reach
    assert not protect.connected.is_set()


async def follow_until_retry(bridge, mqtt, monkeypatch):
    """Runs follow_protect until it would wait to connect again."""
    waited = asyncio.Event()

    async def sleep(_delay):
        waited.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("upaq_bridge.bridge.asyncio.sleep", sleep)
    task = asyncio.create_task(bridge.follow_protect())
    async with asyncio.timeout(2):
        await waited.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_an_unreachable_protect_turns_the_connection_off(ctx, tmp_path, monkeypatch):
    bridge, mqtt = session_bridge(
        ctx, tmp_path, SessionProtect(ProtectError("console not reachable"))
    )
    await follow_until_retry(bridge, mqtt, monkeypatch)
    assert mqtt.last(CONNECTED) == "OFF"


async def test_a_refused_login_leaves_the_connection_alone(ctx, tmp_path, monkeypatch):
    bridge, mqtt = session_bridge(ctx, tmp_path, SessionProtect(AuthError("login refused (401)")))
    await follow_until_retry(bridge, mqtt, monkeypatch)
    assert mqtt.last(CONNECTED) is None


class RestartingProtect(SessionProtect):
    """A console restarting for an update: unreachable a few times, then back."""

    def __init__(self, failures):
        super().__init__()
        self.failures = list(failures)

    async def login(self):
        if self.failures:
            raise self.failures.pop(0)


def recorded_pauses(monkeypatch):
    pauses = []
    real_sleep = asyncio.sleep

    async def sleep(delay):
        pauses.append(delay)
        await real_sleep(0)

    monkeypatch.setattr("upaq_bridge.bridge.asyncio.sleep", sleep)
    return pauses


async def test_a_restarting_console_is_followed_again_within_a_minute(
    ctx, tmp_path, monkeypatch, caplog
):
    pauses = recorded_pauses(monkeypatch)
    protect = RestartingProtect(
        [ProtectError("GET /bootstrap failed with HTTP 502")] * 2
        + [ProtectError("console not reachable")] * 5
        + [ProtectError("GET /bootstrap answered no JSON (HTTP 200)")]
    )
    bridge, mqtt = session_bridge(ctx, tmp_path, protect)
    task = asyncio.create_task(bridge.follow_protect())
    try:
        async with asyncio.timeout(2):
            await protect.connected.wait()
        assert pauses == [5, 15, 60, 60, 60, 60, 60, 60]
        assert mqtt.last(CONNECTED) == "ON"
        assert "ERROR" not in [r.levelname for r in caplog.records]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_a_refused_login_waits_five_minutes(ctx, tmp_path, monkeypatch):
    pauses = recorded_pauses(monkeypatch)
    protect = RestartingProtect([AuthError("login refused (401)")])
    bridge, _ = session_bridge(ctx, tmp_path, protect)
    task = asyncio.create_task(bridge.follow_protect())
    try:
        async with asyncio.timeout(2):
            await protect.connected.wait()
        assert pauses == [300]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_an_unexpected_error_does_not_stop_the_bridge(ctx, tmp_path, monkeypatch, caplog):
    bridge, mqtt = session_bridge(ctx, tmp_path, SessionProtect(RuntimeError("surprise")))
    await follow_until_retry(bridge, mqtt, monkeypatch)
    assert "Unexpected error while following Protect" in caplog.text


class ResyncProtect(SessionProtect):
    """Sends one add packet of a new UP-AirQuality, then keeps quiet."""

    def __init__(self):
        super().__init__()
        self.logins = 0
        self.bootstraps = 0

    async def login(self):
        self.logins += 1

    async def bootstrap(self):
        self.bootstraps += 1
        return await super().bootstrap()

    async def updates(self, _last):
        if self.bootstraps == 1:
            yield update({"type": "UP-AirQuality"}, action="add", sensor_id="new")
        self.connected.set()
        await asyncio.Event().wait()
        yield b""


async def test_a_resync_reads_the_bootstrap_again_without_logging_in(ctx, tmp_path, monkeypatch):
    pauses = []
    real_sleep = asyncio.sleep

    async def sleep(delay):
        pauses.append(delay)
        await real_sleep(0)

    monkeypatch.setattr("upaq_bridge.bridge.asyncio.sleep", sleep)
    protect = ResyncProtect()
    bridge, _ = session_bridge(ctx, tmp_path, protect)
    task = asyncio.create_task(bridge.follow_protect())
    try:
        async with asyncio.timeout(2):
            await protect.connected.wait()
        assert (protect.logins, protect.bootstraps) == (1, 2)
        assert pauses == [5.0]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_add_and_remove_of_other_devices_need_no_resync(make):
    bridge, _, _, boot = make()
    await bridge.setup(boot)
    await bridge.handle_packet(update({}, action="remove", sensor_id="other"))
    await bridge.handle_packet(update({"type": "UP-Sense"}, action="add", sensor_id="other"))
    with pytest.raises(Resync):
        await bridge.handle_packet(update({}, action="remove"))


async def test_a_gone_sensor_keeps_no_held_reading(make):
    bridge, mqtt, _, boot = make(min_interval=60)
    await bridge.setup(boot)
    await bridge.handle_packet(update({"airQuality": {"co2": {"value": 900}}}))
    assert bridge._pending
    await bridge.setup({"sensors": [], "lastUpdateId": "u2"})
    assert not bridge._pending and not bridge._last
    assert mqtt.last(f"{BASE}/co2") == ""


async def test_a_reading_held_later_but_due_earlier_is_sent_in_time(make):
    bridge, mqtt, _, boot = make(min_interval=1)
    await bridge.setup(boot)
    loop = asyncio.get_running_loop()
    flusher = asyncio.create_task(bridge.flush_loop())
    try:
        # co2 was sent just now, aqi long ago: a held co2 is due in 1 s ...
        await bridge.handle_packet(update({"airQuality": {"co2": {"value": 900}}}))
        bridge._last[f"{BASE}/aqi"] = loop.time() - 0.9
        # ... a held aqi in 0.1 s, though it came in later
        await bridge.handle_packet(update({"airQuality": {"aqi": {"value": 40}}}))
        await asyncio.sleep(0.4)
        assert mqtt.last(f"{BASE}/aqi") == "40"
        assert mqtt.last(f"{BASE}/co2") == "655"
    finally:
        flusher.cancel()


async def test_single_entity_topics_under_a_prefix_with_a_slash(ctx, tmp_path):
    prefixed = d.Context(prefix="ha/discovery", version=ctx.version, config_url=None)
    legacy = f"ha/discovery/sensor/protect_air_quality_{KEY}/co2/config"
    mqtt = Recorder()

    async def retained(_filters):
        return {legacy: '{"unique_id": "x"}'}

    bridge = Bridge(
        mqtt,
        FakeProtect(),
        prefixed,
        controls=False,
        min_interval=0,
        store=tmp_path / "sensors.json",
        retained=retained,
        migrate_wait=0,
    )
    await bridge.setup({"sensors": [sensor()], "lastUpdateId": "u1"})
    assert [v for t, v, _ in mqtt.messages if t == legacy] == ['{"migrate_discovery": true}', ""]


async def test_removed_entities_leave_no_retained_state(make):
    bridge, mqtt, _, boot = make(controls=True)
    await bridge.setup(boot)
    assert mqtt.last(f"{BASE}/thresh/co2/low/state") == "800"
    # The safe zone is removed in Protect
    await bridge.handle_packet(
        update(
            {"airQualitySettings": {"co2Settings": {"lowThreshold": None, "highThreshold": None}}}
        )
    )
    assert mqtt.last(f"{BASE}/co2/outside_safe_zone") == ""
    assert mqtt.last(f"{BASE}/co2/safe_zone") == ""
    assert mqtt.last(f"{BASE}/co2") == "655"  # the reading stays
    assert f"{BASE}/co2/outside_safe_zone" not in bridge._sent


async def test_switching_controls_off_clears_their_states(make):
    on, mqtt_on, _, boot = make(controls=True)
    await on.setup(boot)
    bridge, mqtt, _, boot = make(controls=False, held={DEVICE: mqtt_on.last(DEVICE)})
    await bridge.setup(boot)
    assert mqtt.last(f"{BASE}/led_brightness/state") == ""
    assert mqtt.last(f"{BASE}/thresh/co2/high/state") == ""
    assert mqtt.last(f"{BASE}/co2") == "655"


async def test_commands_wait_in_a_queue_and_the_newest_wins(ctx, tmp_path):
    protect = FakeProtect()
    bridge = Bridge(
        Recorder(),
        protect,
        ctx,
        controls=True,
        min_interval=0,
        store=tmp_path / "sensors.json",
        migrate_wait=0,
        command_gap=0,
    )
    await bridge.setup({"sensors": [sensor()], "lastUpdateId": "u1"})
    bridge.queue_command(f"{BASE}/led_brightness/set", "10")
    bridge.queue_command(f"{BASE}/night_mode/set", "ON")
    bridge.queue_command(f"{BASE}/led_brightness/set", "20")
    bridge.queue_command("up_airquality/unknown/led_brightness/set", "30")
    worker = asyncio.create_task(bridge.command_loop())
    try:
        for _ in range(50):
            if len(protect.patches) == 2:
                break
            await asyncio.sleep(0.01)
        assert [c for _, c in protect.patches] == [
            {"airQualitySettings": {"ringLedBrightness": 20}},
            {"airQualitySettings": {"nightModeEnabled": True}},
        ]
    finally:
        worker.cancel()


async def test_the_command_queue_is_bounded(ctx, tmp_path, caplog):
    bridge = Bridge(
        Recorder(),
        FakeProtect(),
        ctx,
        controls=True,
        min_interval=0,
        store=tmp_path / "sensors.json",
        migrate_wait=0,
    )
    await bridge.setup({"sensors": [sensor()], "lastUpdateId": "u1"})
    for n in range(100):
        bridge.queue_command(f"{BASE}/thresh/x{n}/low/set", "1")
    assert len(bridge._commands) == 64
    assert "Too many commands waiting" in caplog.text


async def test_a_command_that_fails_does_not_stop_the_queue(ctx, tmp_path):
    protect = FakeProtect()
    protect.fail = ProtectError("PATCH timed out")
    bridge = Bridge(
        Recorder(),
        protect,
        ctx,
        controls=True,
        min_interval=0,
        store=tmp_path / "sensors.json",
        migrate_wait=0,
        command_gap=0,
    )
    await bridge.setup({"sensors": [sensor()], "lastUpdateId": "u1"})
    worker = asyncio.create_task(bridge.command_loop())
    try:
        bridge.queue_command(f"{BASE}/led_brightness/set", "10")
        await asyncio.sleep(0.05)
        protect.fail = None
        bridge.queue_command(f"{BASE}/led_brightness/set", "20")
        await asyncio.sleep(0.05)
        assert protect.patches == [(ID, {"airQualitySettings": {"ringLedBrightness": 20}})]
        assert not worker.done()
    finally:
        worker.cancel()


DAMAGED = [
    "5",
    "null",
    '[["a"]]',
    '["00005e005302", 5]',
    '{"00005e005302": 1}',
    '"abc"',
    "",
    "[",
    b"\xff",
]


@pytest.mark.parametrize("content", DAMAGED)
async def test_a_damaged_sensor_list_is_set_aside(make, tmp_path, caplog, content):
    raw = content if isinstance(content, bytes) else content.encode()
    store = tmp_path / "sensors.json"
    store.write_bytes(raw)
    bridge, mqtt, _, boot = make()
    await bridge.offline()  # before the first bootstrap, e.g. Protect out of reach
    await bridge.setup(boot)
    assert (tmp_path / "sensors.json.broken").read_bytes() == raw
    assert json.loads(store.read_text()) == [KEY]
    assert caplog.text.count("was damaged, moved to") == 1
    # The sensor in Protect is served as ever, and nothing is removed
    assert mqtt.last(f"{BASE}/co2") == "655"
    assert {t.split("/")[1] for t in mqtt.topics() if t.startswith("up_airquality/")} == {KEY}
    assert "" not in [value for _, value, _ in mqtt.messages]


async def test_a_damaged_sensor_list_that_cannot_be_moved(make, tmp_path, caplog):
    store = tmp_path / "sensors.json"
    store.write_text("5")
    (tmp_path / "sensors.json.broken").mkdir()  # in the way
    bridge, mqtt, _, boot = make()
    await bridge.setup(boot)
    assert "is damaged and stays there" in caplog.text
    assert mqtt.last(f"{BASE}/co2") == "655"
    assert json.loads(store.read_text()) == [KEY]


async def test_the_first_start_has_no_sensor_list_and_no_warning(make, tmp_path, caplog):
    bridge, _, _, boot = make()
    await bridge.setup(boot)
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    assert [p.name for p in tmp_path.iterdir()] == ["sensors.json"]


async def test_an_unreadable_sensor_list_is_not_damaged(make, tmp_path, caplog):
    (tmp_path / "sensors.json").mkdir()  # reading it fails with an OSError, for root too
    bridge, mqtt, _, boot = make()
    await bridge.setup(boot)
    assert "Could not read the sensor list" in caplog.text
    assert "damaged" not in caplog.text
    assert (tmp_path / "sensors.json").is_dir()
    assert mqtt.last(f"{BASE}/co2") == "655"


async def test_the_sensor_list_of_earlier_versions_is_read(make, tmp_path, caplog):
    (tmp_path / "sensors.json").write_text('["00005e005301", "00005e005302"]')
    bridge, mqtt, _, boot = make()
    await bridge.setup(boot)
    assert mqtt.last(d.device_topic("homeassistant", "00005e005302")) == ""
    assert "damaged" not in caplog.text
