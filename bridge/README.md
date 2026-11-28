# TCL S45H → Home Assistant bridge (CasaOS / Docker)

Headless MQTT bridge that lets **Home Assistant** control the TCL S45H soundbar. Runs as a Docker container next to your CasaOS apps, talks BLE to the soundbar (via the host's BlueZ) and publishes HA **MQTT Discovery** configs — HA sees a device named **TCL S45H Soundbar** with these entities:

| Entity | Type | Values |
|---|---|---|
| Volume | number | 0 – VOLUME_MAX (default 100) |
| Bass / Treble | number | −6 … 6 |
| Mute | switch | ON / OFF |
| Dolby Atmos / DTS:X | switch | ON / OFF |
| Source | select | hdmi / optical / aux |
| Sound Mode | select | music / voice / movie |

Topic layout, discovery payloads and device identity are **identical to the Windows app's bridge** (`windows/TclControlWin/MqttBridge.cs`) — HA needs no reconfiguration if you switch between them. Run **only one at a time**: the soundbar accepts a single BLE connection, and both bridges publish the same entity IDs.

## Prerequisites

- **A Bluetooth LE adapter on the CasaOS host, in range of the soundbar.** Built-in adapter or a cheap USB dongle both work. Check with `bluetoothctl list` (via SSH) — it must show a controller. If BlueZ isn't installed on the host: `sudo apt install bluez`.
- **An MQTT broker** reachable from the container — e.g. **Mosquitto** installed from the CasaOS App Store (port 1883, set a username/password). If you don't have one yet, install it first.
- **Home Assistant with the MQTT integration** pointing at that broker: Settings → Devices & Services → Add Integration → MQTT.

## Install (SSH route — recommended)

```bash
# on the CasaOS host
git clone https://github.com/<you>/tcl-control.git
cd tcl-control/bridge

# edit docker-compose.yml: set MQTT_HOST (broker IP), MQTT_USERNAME/PASSWORD
nano docker-compose.yml

docker compose up -d --build
docker logs -f tcl-control-bridge
```

Expect to see `soundbar connected` once the soundbar is powered and advertising, then discovery configs are published and HA picks the device up automatically.

## Install (CasaOS UI route)

1. Build the image once via the SSH route above (`docker compose build`), or `docker build -t tcl-control-bridge:latest .`
2. CasaOS App Store → top-right **⋯** → **Custom Install** → switch to the Docker Compose / YAML input, and paste the compose file **without** the `build:` line (the image already exists locally).
3. Set the environment values in the YAML before saving.

## Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `TCL_DEVICE_NAME` | `tcl_B14S45H0_CCEC` | BLE advertised-name substring to scan for |
| `TCL_DEVICE_ADDRESS` | *(empty)* | Skip scanning and connect to this address directly (only useful on a host that has bonded with the soundbar) |
| `MQTT_HOST` / `MQTT_PORT` | — / `1883` | Broker address (required) |
| `MQTT_USERNAME` / `MQTT_PASSWORD` | *(empty)* | Broker credentials |
| `MQTT_BASE_TOPIC` | `tcl_s45h` | State/command topic root + HA device identifier |
| `VOLUME_MAX` | `100` | Upper bound for HA's volume entity — the device's real ceiling was never confirmed (see [PROGRESS.md](../PROGRESS.md)); lower it if the soundbar rejects high values |
| `STATUS_REFRESH_SECONDS` | `60` | Poll the soundbar (`GetStatus`) this often; `0` = only publish on changes |
| `BLE_PAIR` | `0` | Set `1` to attempt BlueZ pairing after connecting — only needed if GATT operations fail with an encryption error |

## Troubleshooting

- **`bluetoothctl list` shows nothing** → no adapter on the host; plug in a USB dongle (or enable it in BIOS).
- **Adapter keeps wedging** (`InProgress` errors, controller vanishing mid-scan) → cheap "Unbranded CSR clone" USB dongles are the known culprit (check `journalctl -k | grep -i CSR`); they get kernel workarounds and still flake. Use the machine's built-in adapter. A built-in adapter that shows up in `lsusb` but with no driver/interfaces in `lsusb -t` is disabled in BIOS — enable Bluetooth there and reboot.
- **BLE permission/dbus errors in the log** → make sure the compose keeps `privileged: true` and the `/var/run/dbus` mount.
- **`soundbar ... not advertising`** → the soundbar only advertises when powered on/idle; check it's not connected to something else (a phone running TCL Home, the Windows app — single-connection device). Bonded Android devices reconnect silently the moment the soundbar powers on — turn their Bluetooth off while pairing/connecting the server.
- **Connects but writes fail / no status echoes** → try `BLE_PAIR: "1"`, or pair manually: `bluetoothctl scan on` → `pair XX:XX:...` → retry.
- **Entity states stay empty after connect** → expected: this firmware NACKs `GetStatus` polls (`01 ff` ack), so states populate only from real command echoes. Run any command once (e.g. move the volume slider in HA) and states flow from then on.
- **HA shows entities unavailable** → check both availability topics: `tcl_s45h/availability` (bridge container alive) and `tcl_s45h/ble_state` (BLE link). Inspect with `mosquitto_sub -t 'tcl_s45h/#' -v`.
- **Wrong values after switching from the Windows app** → both use the same topics; make sure only one bridge is running.

## Device quirks (verified on real hardware)

- The soundbar exposes the write/notify characteristic UUIDs under **two** vendor services (`e49a25f8-…` and the documented `0000f500-…`). Only the `0000f500` pair echoes — the bridge resolves that pair explicitly, since bleak refuses ambiguous UUID lookups.
- `diag_gatt.py`, `diag_echo.py` and `diag_set.py` (in this folder) re-verify the GATT layout, which service pair is live, and the SET/echo path respectively. Run them with the bridge stopped, e.g.:
  `docker run --rm --privileged -v /var/run/dbus:/var/run/dbus -v ~/tcl-control/bridge/diag_set.py:/diag_set.py tcl-control-bridge:latest python /diag_set.py`
