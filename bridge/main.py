"""TCL S45H → MQTT bridge for Home Assistant.

Headless Linux port of the Windows app's MqttBridge: connects to the soundbar over BLE
(bleak over the host's BlueZ), publishes HA MQTT Discovery configs + retained states, and
forwards MQTT commands to GATT writes. Topic layout, discovery payloads and device identity
are byte-identical to the Windows bridge (MqttBridge.cs), so HA sees the same device either
way — run exactly one of them at a time (the soundbar accepts a single BLE connection).

Configuration comes from environment variables — see docker-compose.yml / README.md.
"""

import asyncio
import json
import logging
import os
import signal
import threading
from dataclasses import dataclass

import paho.mqtt.client as mqtt
from bleak import BleakClient, BleakScanner

from tcl_protocol import (
    ATTR_ATMOS_DTS,
    ATTR_BASS,
    ATTR_GET_STATUS,
    ATTR_MUTE,
    ATTR_SOUND_MODE,
    ATTR_SOURCE,
    ATTR_TREBLE,
    ATTR_VOLUME,
    NOTIFY_CHAR_UUID,
    SERVICE_UUID,
    WRITE_CHAR_UUID,
    attr_name,
    build_set_command,
    parse_status,
)

log = logging.getLogger("tcl-bridge")

SOURCE_OPTIONS = ["hdmi", "optical", "aux"]
MODE_OPTIONS = ["music", "voice", "movie"]

BLE_SCAN_TIMEOUT = 15.0
BLE_RETRY_SECONDS = 5.0
CONNECT_RETRY_SECONDS = 20.0  # longer backoff after a failed connect — see ble_loop
MQTT_CONNECT_TIMEOUT = 10.0


@dataclass
class Config:
    device_name: str
    device_address: str
    mqtt_host: str
    mqtt_port: int
    mqtt_username: str
    mqtt_password: str
    base_topic: str
    volume_max: int
    status_refresh_seconds: int  # 0 disables the periodic GetStatus poll
    ble_pair: bool

    @staticmethod
    def _env(key: str, default: str) -> str:
        return os.environ.get(key, default).strip()

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            device_name=cls._env("TCL_DEVICE_NAME", "tcl_B14S45H0_CCEC"),
            device_address=cls._env("TCL_DEVICE_ADDRESS", ""),
            mqtt_host=cls._env("MQTT_HOST", ""),
            mqtt_port=int(cls._env("MQTT_PORT", "1883")),
            mqtt_username=cls._env("MQTT_USERNAME", ""),
            mqtt_password=os.environ.get("MQTT_PASSWORD", ""),
            base_topic=cls._env("MQTT_BASE_TOPIC", "tcl_s45h") or "tcl_s45h",
            volume_max=max(int(cls._env("VOLUME_MAX", "100")), 1),
            status_refresh_seconds=int(cls._env("STATUS_REFRESH_SECONDS", "60")),
            ble_pair=cls._env("BLE_PAIR", "0") in ("1", "true", "yes"),
        )


def clamp(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, value))


def describe_error(error: BaseException) -> str:
    """Some BLE exceptions (e.g. bleak's connect TimeoutError) have an empty message —
    include the type name so the log line stays useful."""
    message = str(error).strip()
    return f"{type(error).__name__}: {message}" if message else type(error).__name__


class TclBridge:
    """Owns the MQTT client (paho, background thread) and the BLE connection (bleak, asyncio)."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.loop: asyncio.AbstractEventLoop | None = None
        self.cmd_queue: asyncio.Queue = asyncio.Queue(maxsize=50)
        self._stop_requested = False
        # Last retained payload per state topic — republished after every MQTT (re)connect so
        # HA gets fresh values even if the broker restarted while BLE was down. Guarded by a
        # lock: written from the asyncio thread, read (snapshot) from paho's on_connect thread.
        self._states_lock = threading.Lock()
        self._last_states: dict[str, str] = {}
        self._mqtt = self._build_mqtt()

    # ---------- MQTT side ----------

    def _build_mqtt(self) -> mqtt.Client:
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id="tcl-control-bridge",
            clean_session=True,
        )
        client.on_connect = self._on_mqtt_connect
        client.on_disconnect = self._on_mqtt_disconnect
        client.on_message = self._on_mqtt_message
        # LWT: the broker flips this retained topic to offline if the container dies without
        # a clean disconnect, so HA marks the entities unavailable on its own.
        client.will_set(f"{self.base}/availability", "offline", retain=True)
        client.reconnect_delay_set(min_delay=5, max_delay=60)
        if self.cfg.mqtt_username:
            client.username_pw_set(self.cfg.mqtt_username, self.cfg.mqtt_password or None)
        return client

    @property
    def base(self) -> str:
        return self.cfg.base_topic

    def _on_mqtt_connect(self, client, userdata, flags, reason_code, properties):
        # ReasonCode object in paho v2, plain int in v1 — unwrap version-agnostically
        code = getattr(reason_code, "value", reason_code)
        if int(code) != 0:
            log.warning("MQTT connect refused: %s", reason_code)
            return
        log.info("MQTT connected to %s:%d", self.cfg.mqtt_host, self.cfg.mqtt_port)
        client.subscribe(f"{self.base}/+/set", qos=1)
        for topic, payload in self._discovery_messages():
            client.publish(topic, payload, retain=True)
        client.publish(f"{self.base}/availability", "online", retain=True)
        with self._states_lock:
            snapshot = dict(self._last_states)
        for topic, payload in snapshot.items():
            client.publish(topic, payload, retain=True)
        log.info("MQTT: published discovery + availability")

    def _on_mqtt_disconnect(self, client, userdata, flags, reason_code, properties):
        log.warning("MQTT disconnected (%s) — paho will retry", reason_code)

    def _on_mqtt_message(self, client, userdata, msg):
        topic = msg.topic
        if not topic.startswith(self.base + "/") or not topic.endswith("/set"):
            return
        object_id = topic[len(self.base) + 1:-4]
        payload = (msg.payload or b"").decode("utf-8", "replace").strip()
        command = self._map_command(object_id, payload)
        if command is None:
            log.warning("MQTT: unhandled command %s = %r", topic, payload)
            return
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._enqueue_command, command)

    def _enqueue_command(self, command):
        try:
            self.cmd_queue.put_nowait(command)
        except asyncio.QueueFull:
            log.warning("command queue full, dropped %s", command)

    def _map_command(self, object_id: str, payload: str):
        """MQTT payload → (attrId, value) for the soundbar, or None if unmappable.
        Same mapping as TclMqttBridge.TryMapCommand."""
        if not payload:
            return None
        p = payload.lower()
        try:
            if object_id == "volume":
                return ATTR_VOLUME, clamp(int(p), 0, self.cfg.volume_max)
            if object_id == "bass":
                return ATTR_BASS, clamp(int(p), -6, 6)
            if object_id == "treble":
                return ATTR_TREBLE, clamp(int(p), -6, 6)
        except ValueError:
            return None
        if object_id == "mute" and p in ("on", "1", "true", "off", "0", "false"):
            return ATTR_MUTE, 1 if p in ("on", "1", "true") else 0
        if object_id == "atmos" and p in ("on", "1", "true", "off", "0", "false"):
            return ATTR_ATMOS_DTS, 1 if p in ("on", "1", "true") else 0
        for options, attr in ((SOURCE_OPTIONS, ATTR_SOURCE), (MODE_OPTIONS, ATTR_SOUND_MODE)):
            if p in options:
                return attr, options.index(p) + 1
        return None

    def _discovery_messages(self):
        # Two availability topics with mode "all": the bridge being alive (LWT on availability)
        # AND the BLE link being up (ble_state) — HA only then shows the entities as available.
        availability = [
            {"topic": f"{self.base}/availability"},
            {"topic": f"{self.base}/ble_state"},
        ]
        device = {
            "identifiers": [self.base],
            "name": "TCL S45H Soundbar",
            "manufacturer": "TCL",
            "model": "S45H",
        }
        entities = [
            ("number", "volume", "Volume", {"min": 0, "max": self.cfg.volume_max}),
            ("number", "bass", "Bass", {"min": -6, "max": 6}),
            ("number", "treble", "Treble", {"min": -6, "max": 6}),
            ("switch", "mute", "Mute", {}),
            ("switch", "atmos", "Dolby Atmos / DTS:X", {}),
            ("select", "source", "Source", {"options": SOURCE_OPTIONS}),
            ("select", "sound_mode", "Sound Mode", {"options": MODE_OPTIONS}),
        ]
        for component, object_id, name, extra in entities:
            payload = {
                "name": name,
                "unique_id": f"{self.base}_{object_id}",
                "state_topic": f"{self.base}/{object_id}/state",
                "command_topic": f"{self.base}/{object_id}/set",
                "availability": availability,
                "availability_mode": "all",
                "device": device,
            }
            payload.update(extra)
            yield f"homeassistant/{component}/{self.base}/{object_id}/config", json.dumps(payload)

    def publish_status(self, set_attr_id: int, value: int):
        """Publish a status echo from the soundbar to the matching HA entity's state topic."""
        object_id, payload = self._status_to_state(set_attr_id, value)
        if object_id is None:
            return
        self._publish_retained(f"{self.base}/{object_id}/state", payload)

    def _status_to_state(self, set_attr_id: int, value: int):
        if set_attr_id == ATTR_VOLUME:
            return "volume", str(value)
        if set_attr_id == ATTR_BASS:
            return "bass", str(value)
        if set_attr_id == ATTR_TREBLE:
            return "treble", str(value)
        if set_attr_id == ATTR_MUTE:
            return "mute", "ON" if value == 1 else "OFF"
        if set_attr_id == ATTR_ATMOS_DTS:
            return "atmos", "ON" if value == 1 else "OFF"
        if set_attr_id == ATTR_SOURCE and 1 <= value <= len(SOURCE_OPTIONS):
            return "source", SOURCE_OPTIONS[value - 1]
        if set_attr_id == ATTR_SOUND_MODE and 1 <= value <= len(MODE_OPTIONS):
            return "sound_mode", MODE_OPTIONS[value - 1]
        return None, ""

    def publish_ble_state(self, connected: bool):
        self._publish_retained(f"{self.base}/ble_state", "online" if connected else "offline")

    def _publish_retained(self, topic: str, payload: str):
        with self._states_lock:
            self._last_states[topic] = payload
        if self._mqtt.is_connected():
            self._mqtt.publish(topic, payload, retain=True)

    # ---------- BLE side (asyncio) ----------

    async def _find_device(self):
        """Find the soundbar. Scans by advertised name by default — the soundbar's address is a
        rotating random address that isn't reliably resolvable unless the host has bonded with it
        (same gotcha as on Android/Windows, see PROGRESS.md). An explicit TCL_DEVICE_ADDRESS
        bypasses the scan.

        StartDiscovery fails with org.bluez.Error.InProgress when another client (an open
        bluetoothctl session, a leftover session) already has discovery running. The adapter is
        scanning either way and BlueZ broadcasts advertisements to every subscriber, so instead of
        failing the whole cycle we just listen passively until we spot the name."""
        if self.cfg.device_address:
            return self.cfg.device_address
        needle = self.cfg.device_name.lower()

        scanner = BleakScanner()
        started = False
        try:
            try:
                await scanner.start()
                started = True
            except Exception as error:
                if "InProgress" not in str(error):
                    raise
                log.info("discovery already active (another client scanning) — listening passively")

            deadline = asyncio.get_event_loop().time() + BLE_SCAN_TIMEOUT
            # NOTE: advertisement_data() yields nothing until a packet arrives, so a plain
            # `async for` would block past the deadline when the air is quiet — bound each
            # item wait by the remaining time instead.
            adv_iter = scanner.advertisement_data().__aiter__()
            while True:
                remaining = deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    return None
                try:
                    device, adv = await asyncio.wait_for(adv_iter.__anext__(), timeout=remaining)
                except TimeoutError:
                    return None
                except StopAsyncIteration:
                    return None
                if needle in (device.name or "").lower() or needle in (adv.local_name or "").lower():
                    return device
        finally:
            if started:
                try:
                    await scanner.stop()
                except Exception:  # noqa: BLE001 - stop is best effort
                    pass

    async def _resolve_characteristics(self, client: BleakClient):
        """The soundbar advertises duplicated characteristic UUIDs — bleak refuses ambiguous
        UUID lookups ("Multiple Characteristics with this UUID"), so resolve explicit
        characteristic objects instead: first match inside the first f500 service, mirroring
        what the Windows/Android apps do with their first-match lookups."""
        write_char = notify_char = None
        for service in client.services:
            if service.uuid.lower() != SERVICE_UUID:
                continue
            for characteristic in service.characteristics:
                uuid = characteristic.uuid.lower()
                if uuid == WRITE_CHAR_UUID and write_char is None:
                    write_char = characteristic
                elif uuid == NOTIFY_CHAR_UUID and notify_char is None:
                    notify_char = characteristic
            if write_char is not None and notify_char is not None:
                break
        if write_char is None or notify_char is None:
            raise BleakError(f"write/notify characteristics not found in service {SERVICE_UUID}")
        return write_char, notify_char

    async def _send(self, client: BleakClient, write_char, attr_id: int, value: int):
        frame = build_set_command(attr_id, value)
        await client.write_gatt_char(write_char, frame, response=False)
        log.info("TX %s=%d  %s", attr_name(attr_id), value, frame.hex(" "))

    def _on_notify(self, sender, data: bytearray):
        parsed = parse_status(bytes(data))
        if parsed is None:
            # short acks (01 aa) after every write are expected; longer unparsed frames aren't
            if len(data) > 11:
                log.info("RX unparsed %s", bytes(data).hex(" "))
            return
        set_attr_id, value = parsed
        log.info("STATUS %s = %d", attr_name(set_attr_id), value)
        self.publish_status(set_attr_id, value)

    async def ble_loop(self, stop: asyncio.Event):
        """Scan → connect → serve commands, retrying forever. One loop task for the bridge's
        whole lifetime; BLE state is mirrored to MQTT via publish_ble_state."""
        refresh = self.cfg.status_refresh_seconds
        while not stop.is_set() and not self._stop_requested:
            had_connect_attempt = False
            try:
                device = await self._find_device()
                if device is None:
                    log.info("soundbar %r not advertising — rescanning", self.cfg.device_name)
                    await asyncio.sleep(BLE_RETRY_SECONDS)
                    continue

                log.info("connecting to %s (%s)", getattr(device, "name", None) or self.cfg.device_name,
                         getattr(device, "address", device))
                had_connect_attempt = True
                async with BleakClient(device) as client:
                    write_char, notify_char = await self._resolve_characteristics(client)
                    if self.cfg.ble_pair:
                        try:
                            await client.pair()
                            log.info("BLE pairing done")
                        except Exception as pair_error:  # noqa: BLE001 - pairing is best effort
                            log.warning("BLE pairing failed (continuing): %s", pair_error)
                    await client.start_notify(notify_char, self._on_notify)
                    self.publish_ble_state(True)
                    log.info("soundbar connected")

                    await self._send(client, write_char, ATTR_GET_STATUS, 0)  # pull current state
                    last_refresh = asyncio.get_event_loop().time()
                    while client.is_connected and not stop.is_set():
                        try:
                            command = await asyncio.wait_for(self.cmd_queue.get(), timeout=1.0)
                            await self._send(client, write_char, *command)
                        except TimeoutError:
                            pass
                        if refresh > 0 and asyncio.get_event_loop().time() - last_refresh >= refresh:
                            last_refresh = asyncio.get_event_loop().time()
                            await self._send(client, write_char, ATTR_GET_STATUS, 0)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - any BLE failure just retries
                log.warning("BLE error: %s", describe_error(error))
            if not stop.is_set() and not self._stop_requested:
                self.publish_ble_state(False)
                # Observed on the real device: a failed connect leaves BlueZ unable to start a
                # fresh discovery for a while (StartDiscovery then fails with InProgress), and
                # hammering it every 5s just wedges the adapter. Back off harder after connects.
                await asyncio.sleep(CONNECT_RETRY_SECONDS if had_connect_attempt else BLE_RETRY_SECONDS)

    # ---------- lifecycle ----------

    def start_mqtt(self):
        # connect_async + loop_start keeps retrying while the broker is down
        self._mqtt.connect_async(self.cfg.mqtt_host, self.cfg.mqtt_port, keepalive=30)
        self._mqtt.loop_start()

    def stop_mqtt(self):
        try:
            # Publish offline before disconnecting: a clean MQTT disconnect does NOT fire the
            # LWT, so without this the retained "online" would go stale.
            if self._mqtt.is_connected():
                info = self._mqtt.publish(f"{self.base}/availability", "offline", retain=True)
                info.wait_for_publish(timeout=MQTT_CONNECT_TIMEOUT)
                self._mqtt.disconnect()
        finally:
            self._mqtt.loop_stop()


async def run_bridge(cfg: Config, stop: asyncio.Event):
    if not cfg.mqtt_host:
        raise SystemExit("MQTT_HOST is not set — point it at your broker (see docker-compose.yml)")

    bridge = TclBridge(cfg)
    bridge.loop = asyncio.get_running_loop()
    bridge.start_mqtt()
    log.info("bridge started (device=%r, broker=%s:%d, base=%s)",
             cfg.device_name, cfg.mqtt_host, cfg.mqtt_port, cfg.base_topic)

    ble_task = asyncio.create_task(bridge.ble_loop(stop))
    await stop.wait()

    log.info("shutting down...")
    bridge._stop_requested = True
    ble_task.cancel()
    try:
        await ble_task
    except asyncio.CancelledError:
        pass
    await asyncio.to_thread(bridge.stop_mqtt)
    log.info("bridge stopped")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s")
    cfg = Config.from_env()

    stop = asyncio.Event()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # non-POSIX (e.g. running directly on Windows for testing)
            signal.signal(sig, lambda *_: stop.set())

    try:
        loop.run_until_complete(run_bridge(cfg, stop))
    finally:
        loop.close()


if __name__ == "__main__":
    main()
