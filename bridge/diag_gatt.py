"""One-shot diagnostic: connect to the soundbar and dump the full GATT table
(services, characteristics, handles, properties). Used to pick the right
write/notify characteristic when the device advertises duplicated UUIDs —
run with the bridge stopped, since the soundbar takes a single connection:

    docker run --rm --privileged -v /var/run/dbus:/var/run/dbus \
        tcl-control-bridge:latest python diag_gatt.py
"""

import asyncio
import os

from bleak import BleakClient, BleakScanner

NAME = os.environ.get("TCL_DEVICE_NAME", "tcl_B14S45H0_CCEC")


async def main():
    device = await BleakScanner.find_device_by_filter(
        lambda d, adv: NAME.lower() in (d.name or "").lower(),
        timeout=20.0,
    )
    if device is None:
        print(f"{NAME!r} not advertising")
        return
    print(f"connecting to {device.name} ({device.address})")
    async with BleakClient(device) as client:
        for service in client.services:
            print(f"SVC {service.uuid}  handle={service.handle}")
            for characteristic in service.characteristics:
                props = ",".join(characteristic.properties)
                print(f"  CH  uuid={characteristic.uuid}  handle={characteristic.handle}  props=[{props}]")
    print("--- dump done ---")


if __name__ == "__main__":
    asyncio.run(main())
