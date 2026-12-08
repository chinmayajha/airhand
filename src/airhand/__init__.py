"""Drive any phone or device via an ESP32 Bluetooth HID + audio (A2DP/HFP) dongle on USB serial."""

from airhand._dongle import (
    BUTTONS,
    KEYS,
    MEDIA,
    MODIFIERS,
    AirhandError,
    AudioStream,
    BoardRestarted,
    Dongle,
    DongleLost,
    Host,
    HostUnavailable,
    Refused,
    Unsupported,
    WrongFirmware,
    find_host,
    port_of,
    serial_numbers,
)
from airhand._frame import AudioClip, LinkEvent
from airhand._update import update

__all__ = [
    "AirhandError",
    "AudioClip",
    "AudioStream",
    "BoardRestarted",
    "BUTTONS",
    "KEYS",
    "MEDIA",
    "MODIFIERS",
    "Dongle",
    "DongleLost",
    "Host",
    "HostUnavailable",
    "LinkEvent",
    "Refused",
    "Unsupported",
    "WrongFirmware",
    "find_host",
    "port_of",
    "serial_numbers",
    "update",
]
