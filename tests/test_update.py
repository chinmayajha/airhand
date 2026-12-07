import struct
import sys
import zipfile

import pytest

from airhand import AirhandError, _update, update
from airhand._update import ESP_APP_DESC_MAGIC, ESP_APP_DESC_OFFSET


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


def test_a_dongle_that_runs_the_shipped_firmware_is_left_alone(plugged, bundle, monkeypatch):
    monkeypatch.setattr(_update, "shipped_firmware", bundle("0.2.0").read_bytes)
    fake = plugged(firmware="airhand 0.2.0")
    assert update(fake.serial_number) == "airhand 0.2.0 id=FAKE0001"


def test_an_install_without_the_update_extra_names_it_before_touching_the_dongle(plugged, bundle, monkeypatch):
    monkeypatch.setitem(sys.modules, "esptool", None)
    fake = plugged(firmware="airhand 0.2.0")
    with pytest.raises(AirhandError, match=r"airhand\[update\]"):
        update(fake.serial_number, firmware=bundle("0.2.1"))


def test_a_file_that_is_not_an_esp_image_is_refused(tmp_path):
    path = tmp_path / "zephyr.hex"
    path.write_text(":00000001FF\n")
    with pytest.raises(AirhandError, match="not an airhand ESP32 image"):
        update("FAKE0001", firmware=path)


def test_update_invokes_esptool_without_touching_nvs(plugged, bundle, monkeypatch):
    fake = plugged(firmware="airhand 0.2.0")
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        fake.firmware = "airhand 0.2.1"
        return type("Proc", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(_update.subprocess, "run", fake_run)
    progress: list[tuple[int, int]] = []
    identity = update(port=fake.port, firmware=bundle("0.2.1"), progress=lambda s, t: progress.append((s, t)))
    assert identity == "airhand 0.2.1 id=FAKE0001"
    assert len(calls) == 1
    cmd = calls[0]
    assert "esptool" in cmd
    assert "0x1000" in cmd and "0x8000" in cmd and "0x10000" in cmd
    assert "0x9000" not in cmd
    assert progress[-1][0] == progress[-1][1] > 0


def test_update_resolves_single_or_fails_on_missing_or_multiple(plugged, bundle):
    with pytest.raises(AirhandError, match="No airhand dongle"):
        update(firmware=bundle("0.2.1"))
    plugged(serial_number="A")
    plugged(serial_number="B")
    with pytest.raises(ValueError, match="Several airhand dongles"):
        update(firmware=bundle("0.2.1"))
    with pytest.raises(AirhandError, match="No dongle with serial"):
        update("NOSUCH", firmware=bundle("0.2.1"))
