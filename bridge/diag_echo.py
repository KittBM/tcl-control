"""Determines which characteristic pair is actually live on the soundbar.

The device exposes duplicated write/notify characteristic UUIDs under TWO
vendor services (e49a25f8-... and 0000f500-...). This script subscribes to
BOTH notify characteristics, sends GetStatus to BOTH write characteristics
and reports which one echoes back. Run with the bridge stopped (single
connection device):

    docker run --rm --privileged -v /var/run/dbus:/var/run/dbus \
        -v ~/tcl-control/bridge/diag_echo.py:/diag_echo.py \
        tcl-control-bridge:latest python /diag_echo.py
"""

import asyncio
import os
import sys

sys.path.insert(0, "/app")

from bleak import BleakClient, BleakScanner  # noqa: E402

from tcl_protocol import ATTR_GET_STATUS, build_set_command  # noqa: E402

NAME = os.environ.get("TCL_DEVICE_NAME", "tcl_B14S45H0_CCEC")
echoes = []


def make_callback(tag):
    def callback(characteristic, data):
        print(f"ECHO via handle {characteristic.handle} (svc {tag}): {bytes(data).hex(' ')}")
        echoes.append(characteristic.handle)

    return callback


async def main():
    device = await BleakScanner.find_device_by_filter(
        lambda d, adv: NAME.lower() in (d.name or "").lower(),
        timeout=20.0,
    )
    if device is None:
        print(f"{NAME!r} not advertising")
        return

    async with BleakClient(device) as client:
        pairs = []
        for service in client.services:
            writes = [c for c in service.characteristics if c.uuid.startswith("e49a25e0")]
            notifies = [c for c in service.characteristics if c.uuid.startswith("e49a28e1")]
            if writes and notifies:
                pairs.append((writes[0], notifies[0], service.uuid[:8]))

        for write_char, notify_char, tag in pairs:
            await client.start_notify(notify_char, make_callback(tag))
            print(f"subscribed svc {tag}: write=h{write_char.handle} notify=h{notify_char.handle}")

        frame = build_set_command(ATTR_GET_STATUS, 0)
        for write_char, notify_char, tag in pairs:
            print(f"--- GetStatus -> svc {tag} (write handle {write_char.handle}) ---")
            await client.write_gatt_char(write_char, frame, response=False)
            await asyncio.sleep(4)

        print("echoes seen on handles:", sorted(set(echoes)) or "NONE")


if __name__ == "__main__":
    asyncio.run(main())
