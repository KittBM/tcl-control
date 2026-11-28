"""Frame encode/decode for the TCL S45H BLE protocol.

1:1 port of TclProtocol.cs (Windows) / TclProtocol.kt (Android) — keep all three in sync
if the protocol changes. Frame format was reverse-engineered from btsnoop captures; see
the root PROGRESS.md for the full attribute map and gotchas.
"""

SERVICE_UUID = "0000f500-0000-1000-8000-00805f9b34fb"
WRITE_CHAR_UUID = "e49a25e0-f69a-11e8-8eb2-f2801f1b9fd1"
NOTIFY_CHAR_UUID = "e49a28e1-f69a-11e8-8eb2-f2801f1b9fd1"

ATTR_GET_STATUS = 0x01
ATTR_VOLUME = 0x02
ATTR_BASS = 0x04
ATTR_TREBLE = 0x05
ATTR_POWER_QUERY = 0x06
ATTR_MUTE = 0x0E
ATTR_SOURCE = 0x0F
ATTR_SOUND_MODE = 0x11
ATTR_ATMOS_DTS = 0x12
ATTR_GET_DEVICE_INFO = 0x18

_STATUS_OFFSET = 0x82  # status echoes use setAttrId + 0x82

_ATTR_NAMES = {
    ATTR_VOLUME: "Volume",
    ATTR_BASS: "Bass",
    ATTR_TREBLE: "Treble",
    ATTR_POWER_QUERY: "Power",
    ATTR_MUTE: "Mute",
    ATTR_SOURCE: "Source",
    ATTR_SOUND_MODE: "Sound Mode",
    ATTR_ATMOS_DTS: "Atmos/DTS",
    ATTR_GET_STATUS: "GetStatus",
    ATTR_GET_DEVICE_INFO: "DeviceInfo",
}


def attr_name(attr_id: int) -> str:
    return _ATTR_NAMES.get(attr_id, f"0x{attr_id:02x}")


def build_set_command(attr_id: int, value: int) -> bytes:
    """Build a write frame: 52 43 ("RC") | type 0x01 | seq u16 LE (always 1)
    | checksum u16 LE | 06 00 | attrId u16 LE | value u16 LE (low byte signed) | 00.

    The "checksum" field is NOT a counter — it's the low byte of the sum of the 7 inner
    payload bytes. The device silently NACKs (ack payload 01 ff instead of 01 aa) any
    frame whose checksum doesn't match; this was the biggest debugging trap (PROGRESS.md)."""
    value_lo = value & 0xFF
    inner = bytes((
        0x06, 0x00,
        attr_id & 0xFF, (attr_id >> 8) & 0xFF,
        value_lo, 0x00,
        0x00,
    ))
    checksum = sum(inner) & 0xFF
    return bytes((0x52, 0x43, 0x01, 0x01, 0x00, checksum, 0x00)) + inner


def parse_status(data: bytes):
    """Parse a notify frame. Returns (set_attr_id, value) for a numeric status echo —
    the shape 06 00 <attrId u16 LE> <value, low byte signed> 00 with attrId = setAttrId
    + 0x82 — or None for the generic short acks (01 aa) and unrecognized frames."""
    if len(data) < 7 or data[:2] != b"RC" or data[2] != 0x02:
        return None
    rest = data[7:]
    if len(rest) == 7 and rest[0] == 0x06 and rest[1] == 0x00:
        attr_id = rest[2] | (rest[3] << 8)
        value = rest[4] if rest[4] < 128 else rest[4] - 256
        set_attr_id = attr_id - _STATUS_OFFSET if attr_id >= _STATUS_OFFSET else attr_id
        return set_attr_id, value
    return None
