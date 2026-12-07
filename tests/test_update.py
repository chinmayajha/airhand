import pytest

from airhand import AirhandError, Dongle, DongleLost, _update, update


def test_a_dongle_that_runs_the_shipped_firmware_is_left_alone(plugged, bundle, monkeypatch):
    monkeypatch.setattr(_update, "shipped_firmware", bundle("0.2.0").read_bytes)
    fake = plugged(firmware="airhand 0.2.0")
    assert update(fake.serial_number) == "airhand 0.2.0 id=FAKE0001"


def test_a_file_that_is_not_an_esp_image_is_refused(tmp_path):
    path = tmp_path / "firmware.hex"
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
    with Dongle(port=fake.port), pytest.raises(DongleLost, match="another program holds it"):
        update(port=fake.port, force=True, firmware=bundle("0.2.1"))
    assert calls == []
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
    with pytest.raises(AirhandError, match="No ESP32 board"):
        update(firmware=bundle("0.2.1"))
    plugged(serial_number="A")
    plugged(serial_number="B")
    with pytest.raises(ValueError, match="Several ESP32 boards"):
        update(firmware=bundle("0.2.1"))
    with pytest.raises(AirhandError, match="No ESP32 board with USB serial"):
        update("NOSUCH", firmware=bundle("0.2.1"))
    plugged(serial_number="A")
    with pytest.raises(ValueError, match="Several ESP32 boards have the USB serial A"):
        update("A", firmware=bundle("0.2.1"))
