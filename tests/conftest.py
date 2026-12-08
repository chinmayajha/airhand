import struct
import sys
import zipfile

import pytest

from airhand import _dongle
from airhand._update import ESP_APP_DESC_MAGIC, ESP_APP_DESC_OFFSET
from airhand.testing import FakeDongle

collect_ignore_glob = ["*.py"] if sys.platform == "win32" else []


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(_dongle, "HOST_WAIT_S", 0.5)
    monkeypatch.setattr(_dongle, "PORT_WAIT_S", 1.0)
    monkeypatch.setattr(_dongle, "REPLY_WAIT_S", 0.3)
    monkeypatch.setattr(_dongle, "RESTART_WAIT_S", 1.0)
    monkeypatch.setattr(_dongle, "GUARD_WAIT_S", 1.0)


@pytest.fixture
def plugged(monkeypatch, fast):
    fakes: list[FakeDongle] = []

    def plug(**behaviour) -> FakeDongle:
        fakes.append(FakeDongle(**behaviour))
        return fakes[-1]

    monkeypatch.setattr(
        _dongle.list_ports,
        "comports",
        lambda: [
            type(
                "Port",
                (),
                {"serial_number": f.serial_number, "device": f.port, "vid": 0x10C4, "pid": 0xEA60, "location": f.port},
            )
            for f in fakes
            if f.plugged
        ],
    )
    yield plug
    for fake in fakes:
        fake.unplug()


def _esp_app_bin(version: str, project: str = "airhand") -> bytes:
    header = bytearray(ESP_APP_DESC_OFFSET + 96)
    struct.pack_into("<I", header, ESP_APP_DESC_OFFSET, ESP_APP_DESC_MAGIC)
    header[ESP_APP_DESC_OFFSET + 16 : ESP_APP_DESC_OFFSET + 16 + len(version)] = version.encode()
    header[ESP_APP_DESC_OFFSET + 48 : ESP_APP_DESC_OFFSET + 48 + len(project)] = project.encode()
    return bytes(header)


@pytest.fixture
def bundle(tmp_path):
    def build(version: str):
        path = tmp_path / f"airhand-{version}.zip"
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("bootloader.bin", b"\xe9boot")
            zf.writestr("partition-table.bin", b"\xaa\x50part")
            zf.writestr("airhand.bin", _esp_app_bin(version))
        return path

    return build
