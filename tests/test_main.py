"""The main loop: the MQTT connection with backoff, the bridge started anew
on every connection, "offline" on a regular stop, and the process start."""

import asyncio
import logging
import os
import runpy
import signal
import sys
from types import SimpleNamespace

import aiomqtt
from conftest import KEY, sensor
import pytest

from upaq_bridge import __main__ as main_mod, config as cfg_module, discovery as d
from upaq_bridge.protect import CertificateMismatch

real_sleep = asyncio.sleep


def config(**extra):
    values = dict(
        protect_host="192.0.2.10",
        protect_username="u",
        protect_password="p",
        certificate_check="pin",
        certificate_fingerprint="",
        mqtt_host="broker",
        mqtt_port=1883,
        mqtt_username="addons",
        mqtt_password="secret",
        mqtt_tls=False,
        mqtt_ca=None,
        discovery_prefix="homeassistant",
        enable_controls=False,
        min_interval=0,
        log_level="INFO",
    )
    values.update(extra)
    return cfg_module.Config(**values)


class FakeBroker:
    """Hands out clients that follow a script, one entry per connection attempt:
    "refuse" fails to connect, "drop" connects and loses the connection once
    the sensor's discovery is out, "hold" stays connected."""

    def __init__(self, script):
        self.script = list(script)
        self.attempts = []
        self.sessions = []  # per connection: [(topic, payload, retain)]

    def client(self, host, port, **kwargs):
        return FakeClient(self, host, port, kwargs)

    async def wait_for(self, session, topic):
        for _ in range(200):
            if len(self.sessions) > session and topic in [t for t, _, _ in self.sessions[session]]:
                return
            await real_sleep(0.01)
        raise AssertionError(f"{topic} not published in session {session}")


class FakeClient:
    def __init__(self, broker, host, port, kwargs):
        self._broker = broker
        self._log = None
        self._plan = None
        self.connected = False
        self.incoming = asyncio.Queue()
        broker.attempts.append((host, port, kwargs))

    async def __aenter__(self):
        self._plan = self._broker.script.pop(0) if self._broker.script else "hold"
        if self._plan == "refuse":
            raise aiomqtt.MqttError("Connection refused")
        self.connected = True
        self._log = []
        self._broker.sessions.append(self._log)
        self._broker.current = self
        return self

    async def __aexit__(self, *exc):
        self.connected = False

    async def publish(self, topic, payload, qos=0, retain=False):
        if not self.connected:
            raise aiomqtt.MqttError("Disconnected during message iteration")
        self._log.append((topic, payload, retain))

    async def subscribe(self, topic, qos=0):
        if not self.connected:
            raise aiomqtt.MqttError("Disconnected")

    async def unsubscribe(self, topic):
        if not self.connected:
            raise aiomqtt.MqttError("Disconnected")

    @property
    def messages(self):
        return self._messages()

    async def _messages(self):
        if self._plan == "drop":
            topic = d.device_topic("homeassistant", KEY)
            while topic not in [t for t, _, _ in self._log]:
                await real_sleep(0.01)
            self.connected = False
            raise aiomqtt.MqttError("Disconnected during message iteration")
        while True:
            yield await self.incoming.get()


class FakeProtect:
    """A console with one sensor whose update stream stays open."""

    instances = []

    def __init__(self, *args):
        self.args = args
        self.patches = []
        FakeProtect.instances.append(self)

    async def login(self):
        pass

    async def bootstrap(self):
        return {"sensors": [sensor()], "lastUpdateId": "u1"}

    async def updates(self, last_update_id):
        await asyncio.Event().wait()
        yield b""

    async def patch_sensor(self, sensor_id, changes):
        self.patches.append((sensor_id, changes))


@pytest.fixture
def broker(monkeypatch, tmp_path):
    """The fakes in place of aiomqtt and Protect; waits in __main__ take no time."""

    def setup(script):
        fake = FakeBroker(script)
        monkeypatch.setattr(main_mod.aiomqtt, "Client", fake.client)
        return fake

    FakeProtect.instances = []
    monkeypatch.setattr(main_mod, "Protect", FakeProtect)
    monkeypatch.setattr(main_mod, "STORE", tmp_path / "sensors.json")
    monkeypatch.setattr(main_mod, "PINNED", tmp_path / "certificate.json")

    async def no_wait(delay, result=None):
        await real_sleep(0)
        return result

    fast = SimpleNamespace(
        **{name: getattr(asyncio, name) for name in dir(asyncio) if not name.startswith("_")}
    )
    fast.sleep = no_wait
    monkeypatch.setattr(main_mod, "asyncio", fast)
    monkeypatch.setenv("HOSTNAME", "0123abcd-upaq-mqtt")
    monkeypatch.setenv("APP_VERSION", "9.9.9")
    monkeypatch.setenv("SUPERVISOR_TOKEN", "token")
    return setup


async def stop(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def delays(caplog):
    return [r.args[1] for r in caplog.records if r.getMessage().startswith("MQTT: ")]


async def test_connects_again_with_backoff_and_announces_after_each_connection(broker, caplog):
    caplog.set_level(logging.INFO, logger="upaq_bridge")
    fake = broker(["refuse", "refuse", "drop", "refuse", "hold"])
    task = asyncio.create_task(main_mod.run(config()))
    device = d.device_topic("homeassistant", KEY)
    try:
        await fake.wait_for(1, device)
    finally:
        await stop(task)

    # 5 s, then 15 s; a connection resets the backoff, so the loss after it
    # waits 5 s again
    assert delays(caplog) == [5, 15, 5, 15]
    assert len(fake.attempts) == 5
    host, port, kwargs = fake.attempts[0]
    assert (host, port) == ("broker", 1883)
    assert kwargs["identifier"] == "0123abcd_upaq_mqtt-bridge"
    assert (kwargs["username"], kwargs["password"]) == ("addons", "secret")
    assert kwargs["will"].topic == d.BRIDGE_AVAILABILITY
    assert (kwargs["will"].payload, kwargs["will"].retain) == ("offline", True)
    assert kwargs["tls_context"] is None

    for session in fake.sessions:
        # "online" first, then the bridge's device and the sensor's device
        assert session[0] == (d.BRIDGE_AVAILABILITY, "online", True)
        topics = [t for t, _, _ in session]
        assert d.bridge_topic("homeassistant") in topics
        assert device in topics
    assert (
        '"configuration_url": "homeassistant://config/app/0123abcd_upaq_mqtt/info"'
        in dict((t, v) for t, v, _ in fake.sessions[0])[d.bridge_topic("homeassistant")]
    )
    # The lost connection cannot say goodbye: the broker's last will does
    assert (d.BRIDGE_AVAILABILITY, "offline", True) not in fake.sessions[0]
    # A regular stop says "offline" itself
    assert fake.sessions[1][-1] == (d.BRIDGE_AVAILABILITY, "offline", True)
    # One Protect session for all MQTT connections
    assert len(FakeProtect.instances) == 1
    assert FakeProtect.instances[0].args[1:4] == ("192.0.2.10", "u", "p")


async def test_backoff_stays_at_its_longest_step(broker, caplog):
    fake = broker(["refuse"] * 5 + ["hold"])
    task = asyncio.create_task(main_mod.run(config()))
    try:
        await fake.wait_for(0, d.BRIDGE_AVAILABILITY)
    finally:
        await stop(task)
    assert delays(caplog) == [5, 15, 60, 60, 60]


async def test_commands_reach_protect_through_the_main_loop(broker):
    fake = broker(["hold"])
    task = asyncio.create_task(main_mod.run(config(enable_controls=True)))
    try:
        await fake.wait_for(0, d.device_topic("homeassistant", KEY))
        fake.current.incoming.put_nowait(
            SimpleNamespace(
                topic=f"up_airquality/{KEY}/led_brightness/set", payload=b"55", retain=False
            )
        )
        protect = FakeProtect.instances[0]
        for _ in range(200):
            if protect.patches:
                break
            await real_sleep(0.01)
    finally:
        await stop(task)
    assert protect.patches == [(sensor()["id"], {"airQualitySettings": {"ringLedBrightness": 55}})]


async def test_without_supervisor_no_link_to_the_app(broker, monkeypatch):
    monkeypatch.delenv("SUPERVISOR_TOKEN")
    fake = broker(["hold"])
    task = asyncio.create_task(main_mod.run(config()))
    try:
        await fake.wait_for(0, d.bridge_topic("homeassistant"))
    finally:
        await stop(task)
    assert (
        "configuration_url"
        not in dict((t, v) for t, v, _ in fake.sessions[0])[d.bridge_topic("homeassistant")]
    )


# --- The process -----------------------------------------------------------------


def test_missing_options_stop_the_process_with_a_message(monkeypatch, tmp_path, caplog):
    # As the image starts it, without /data/options.json
    monkeypatch.setattr(cfg_module, "OPTIONS", tmp_path / "options.json")
    monkeypatch.setattr(
        cfg_module.load,
        "__defaults__",
        (tmp_path / "options.json", *cfg_module.load.__defaults__[1:]),
    )
    monkeypatch.delitem(sys.modules, "upaq_bridge.__main__")
    with pytest.raises(SystemExit) as stopped:
        runpy.run_module("upaq_bridge", run_name="__main__")
    assert stopped.value.code == 1
    assert "options.json not readable" in caplog.text


def test_sigterm_stops_the_bridge(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="upaq_bridge")
    monkeypatch.setattr(cfg_module, "load", lambda: config())
    started = []

    async def run(cfg):
        started.append(cfg)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.Event().wait()

    monkeypatch.setattr(main_mod, "run", run)
    main_mod.main()
    assert started == [config()]
    assert "Stopped" in caplog.text
    assert logging.getLogger("aiomqtt").level == logging.WARNING


def test_certificate_mismatch_stops_the_process(monkeypatch):
    monkeypatch.setattr(cfg_module, "load", lambda: config())

    async def run(cfg):
        raise CertificateMismatch("AA", "BB")

    monkeypatch.setattr(main_mod, "run", run)
    with pytest.raises(SystemExit) as stopped:
        main_mod.main()
    assert stopped.value.code == 1
