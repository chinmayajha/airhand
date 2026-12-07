"""Install airhand ESP32 firmware over USB using esptool — hands-free, preserving NVS pairing bonds."""

from __future__ import annotations

import io
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable
from pathlib import Path

from airhand._dongle import (
    BAUDRATE,
    FIRMWARE,
    POLL_S,
    AirhandError,
    Dongle,
    DongleLost,
    WrongFirmware,
    only_board,
    port_of,
)

# ESP-IDF embeds esp_app_desc_t at offset 32 of every application .bin, starting with 0xABCD5432.
ESP_APP_DESC_OFFSET = 32
ESP_APP_DESC_MAGIC = 0xABCD5432
ESP_APP_DESC_MIN_LEN = ESP_APP_DESC_OFFSET + 80
BOOTLOADER_ADDR = "0x1000"
PARTITIONS_ADDR = "0x8000"
APP_ADDR = "0x10000"
BOOT_WAIT_S = 10.0

Progress = Callable[[int, int], None]


def update(
    serial: str | None = None,
    *,
    port: str | None = None,
    firmware: str | Path | None = None,
    force: bool = False,
    progress: Progress | None = None,
) -> str:
    """Flash airhand ESP32 firmware over USB with no button presses; returns the dongle's new identity.

    Uses the firmware bundle shipped with the package unless ``firmware`` (a ``.zip`` bundle or ``airhand.bin``)
    is given. Paired phones stored in NVS (``0x9000``) are never erased.
    """
    if serial is not None and port is not None:
        raise ValueError("give serial or port, not both")
    parts = _load_bundle(Path(firmware).read_bytes() if firmware is not None else shipped_firmware())
    target = image_version(parts["airhand.bin"])
    device = port or _resolve_port(serial)
    current = _skip_if_current(device, target) if (firmware is None and not force) else None
    if current is not None:
        return current
    _flash(device, parts, progress)
    return _wait_boot(device, target)


def _skip_if_current(device: str, target: str) -> str | None:
    current = running_identity(device)
    return current if current and current.split()[1] == target else None


def shipped_firmware() -> bytes:
    """The ESP32 firmware bundle (``firmware.zip``) shipped inside this package."""
    from importlib import resources

    shipped = resources.files("airhand").joinpath("firmware.zip")
    if not shipped.is_file():
        raise AirhandError("This airhand build ships no firmware; pass a firmware bundle or .bin with firmware=")
    return shipped.read_bytes()


def shipped_version() -> str | None:
    """The version of the firmware shipped inside this package, or None when it ships none."""
    try:
        return image_version(_load_bundle(shipped_firmware())["airhand.bin"])
    except AirhandError:
        return None


def image_version(app_bin: bytes) -> str:
    """The version string embedded in an ESP-IDF ``airhand.bin`` (``esp_app_desc_t`` at offset 32)."""
    if len(app_bin) < ESP_APP_DESC_MIN_LEN:
        raise AirhandError("The firmware file is not an airhand ESP32 image")
    (magic,) = struct.unpack_from("<I", app_bin, ESP_APP_DESC_OFFSET)
    if magic != ESP_APP_DESC_MAGIC:
        raise AirhandError("The firmware file is not an airhand ESP32 image (missing ESP-IDF app header)")
    ver_bytes = app_bin[ESP_APP_DESC_OFFSET + 16 : ESP_APP_DESC_OFFSET + 48]
    proj_bytes = app_bin[ESP_APP_DESC_OFFSET + 48 : ESP_APP_DESC_OFFSET + 80]
    version = ver_bytes.split(b"\x00", 1)[0].decode("ascii", "ignore")
    project = proj_bytes.split(b"\x00", 1)[0].decode("ascii", "ignore")
    if project != FIRMWARE or not version:
        raise AirhandError(f"The firmware file is for project '{project or '?'}', not '{FIRMWARE}'")
    return version


def _load_bundle(raw: bytes) -> dict[str, bytes]:
    if raw[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            names = set(zf.namelist())
            if "airhand.bin" not in names:
                raise AirhandError("The firmware zip does not contain airhand.bin")
            wanted = ("bootloader.bin", "partition-table.bin", "airhand.bin")
            return {name: zf.read(name) for name in wanted if name in names}
    return {"airhand.bin": raw}


def _resolve_port(serial: str | None) -> str:
    if serial is None:
        return only_board().port
    found = port_of(serial)
    if found is None:
        raise DongleLost(f"No ESP32 board with USB serial '{serial}' is plugged in")
    return found


class _Probe(Dongle):
    _series = None
    _sets_mode = False


def running_identity(port: str) -> str | None:
    """What the board on ``port`` answers to ``version``, of any series, or None when it runs no airhand firmware.

    Sends only ``version``, so a session's mode is left alone; raises DongleLost when the port cannot be opened.
    """
    try:
        with _Probe(port=port) as dongle:
            return dongle.identity
    except WrongFirmware:
        return None


def _flash(port: str, parts: dict[str, bytes], progress: Progress | None) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        args = [
            sys.executable,
            "-m",
            "esptool",
            "--chip",
            "esp32",
            "--port",
            port,
            "--baud",
            str(BAUDRATE),
            "--before",
            "default-reset",
            "--after",
            "hard-reset",
            "write-flash",
            "--flash-mode",
            "dio",
            "--flash-freq",
            "40m",
            "--flash-size",
            "detect",
            "-z",
        ]
        total = 0
        for name, addr in (
            ("bootloader.bin", BOOTLOADER_ADDR),
            ("partition-table.bin", PARTITIONS_ADDR),
            ("airhand.bin", APP_ADDR),
        ):
            if name in parts:
                path = Path(tmp) / name
                path.write_bytes(parts[name])
                args += [addr, str(path)]
                total += len(parts[name])
        if progress:
            progress(0, total)
        proc = subprocess.run(args, capture_output=True, text=True)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip().splitlines()
            msg = detail[-1] if detail else f"esptool exited with {proc.returncode}"
            raise DongleLost(f"Flashing {port} failed: {msg}")
        if progress:
            progress(total, total)


def _wait_boot(port: str, target: str) -> str:
    deadline = time.monotonic() + BOOT_WAIT_S
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with Dongle(port=port) as dongle:
                identity = dongle.identity
            if identity.split()[1] != target:
                raise AirhandError(f"Expected firmware {target}, but dongle booted {identity}")
            return identity
        except (DongleLost, WrongFirmware) as exc:
            last_err = exc
            time.sleep(POLL_S)
        except OSError as exc:
            last_err = exc
            time.sleep(POLL_S)
    raise DongleLost(f"The dongle on {port} did not answer after flashing ({last_err})")
