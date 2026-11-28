"""Sends a harmless SET (Bass=0) and listens for the status echo — proves the
write path end-to-end. GetStatus polls are NACKed (01 ff) by this firmware,
so the bridge's initial state pull stays empty until the first real command
echoes. Run with the bridge stopped (single connection device):

    docker run --rm --privileged -v /var/run/dbus:/var/run/dbus \
        -v ~/tcl-control/bridge/diag_set.py:/diag_set.py \
        tcl-control-bridge:latest python /diag_set.py
"""

import asyncio
import os
import sys

sys.path.insert(0, "/app")

from bleak import BleakClient, BleakScanner  # noqa: E402

from tcl_protocol import ATTR_BASS, build_set_command  # noqa: E402

NAME = os.environ.get("TCL_DEVICE_NAME", "tcl_B14S45H0_CCEC")


def on_notify(characteristic, data):
    print(f"NOTIFY h{characteristic.handle}: {bytes(data).hex(' ')}")


async def main():
    device = await BleakScanner.find_device_by_filter(
        lambda d, adv: NAME.lower() in (d.name or "").lower(),
        timeout=20.0,
    )
    if device is None:
        print(f"{NAME!r} not advertising")
        return

    async with BleakClient(device) as client:
        service = next(s for s in client.services if s.uuid.startswith("0000f500"))
        write_char = next(c for c in service.characteristics if c.uuid.startswith("e49a25e0"))
        notify_char = next(c for c in service.characteristics if c.uuid.startswith("e49a28e1"))
        await client.start_notify(notify_char, on_notify)

        frame = build_set_command(ATTR_BASS, 0)
        print(f"SET Bass=0 -> handle {write_char.handle}: {frame.hex(' ')}")
        await client.write_gatt_char(write_char, frame, response=False)
        await asyncio.sleep(6)
        print("done")


if __name__ == "__main__":
    asyncio.run(main())
