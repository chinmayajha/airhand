import threading

from airhand import AudioClip, Dongle, _update
from airhand._cli import main


def test_cli_hosts_and_use(plugged, capsys):
    fake = plugged(hosts=[("AA:BB:CC:DD:EE:01", "iPhone"), ("AA:BB:CC:DD:EE:02", "Pixel")])
    assert main(["hosts", "--port", fake.port]) == 0
    out = capsys.readouterr().out
    assert "iPhone (AA:BB:CC:DD:EE:01)  [connected]" in out
    assert "Pixel (AA:BB:CC:DD:EE:02)" in out

    assert main(["use", "Pixel", "--port", fake.port]) == 0
    assert "Connected to Pixel" in capsys.readouterr().out

    assert main(["use", "any", "--port", fake.port]) == 0
    assert "Any paired host" in capsys.readouterr().out


def test_cli_audio_status_record_and_play(plugged, tmp_path, capsys):
    fake = plugged(a2dp_state="streaming", hfp_state="connected", hfp_rate=16000)
    assert main(["audio", "status", "--port", fake.port]) == 0
    assert "a2dp=streaming" in capsys.readouterr().out

    out_wav = tmp_path / "out.wav"
    pcm = b"\x01\x02" * 400

    def feeder():
        fake.wait_rx_enabled(timeout=1.0)
        fake.inject_audio(pcm, sample_rate=16000, channels=1, source="a2dp")

    t = threading.Thread(target=feeder, daemon=True)
    t.start()
    assert main(["audio", "record", str(out_wav), "--seconds", "0.02", "--port", fake.port]) == 0
    t.join(timeout=1.0)
    assert AudioClip.from_wav(out_wav).pcm == pcm

    in_wav = tmp_path / "in.wav"
    AudioClip(b"\x03\x04" * 160, sample_rate=16000, channels=1).save(in_wav)
    assert main(["audio", "play", str(in_wav), "--port", fake.port]) == 0
    assert fake.tx_audio == b"\x03\x04" * 160


def test_cli_lists_each_board_with_the_firmware_it_runs(plugged, bundle, monkeypatch, capsys):
    assert main(["list"]) == 1
    assert "No ESP32 board" in capsys.readouterr().err
    monkeypatch.setattr(_update, "shipped_firmware", bundle("0.2.1").read_bytes)
    current = plugged(serial_number="A", firmware="airhand 0.2.1")
    old = plugged(serial_number="B", firmware="airhand 0.2.0", mode="touch")
    blank = plugged(serial_number="C", silent_after=-1)
    held = plugged(serial_number="D")
    with Dongle(port=held.port):
        assert main(["list"]) == 0
    assert (old.mode, old.commands) == ("touch", [])
    out = capsys.readouterr().out
    rows = {
        fake.serial_number: next(row for row in out.splitlines() if row.startswith(fake.port))
        for fake in (current, old, blank, held)
    }
    assert rows["A"].endswith("CP210x  airhand 0.2.1 id=A")
    assert rows["B"].endswith(f"airhand 0.2.0 id=B; run airhand setup --port {old.port} for 0.2.1")
    assert rows["C"].endswith(f"no airhand firmware; run airhand setup --port {blank.port}")
    assert rows["D"].endswith(f"Could not open the dongle on {held.port}: another program holds it")


def test_cli_setup_flashes_then_says_how_to_pair(plugged, monkeypatch, capsys):
    fake = plugged(hosts=[], mode="touch")
    monkeypatch.setattr("airhand._cli.update", lambda *_a, **_kw: "airhand 0.2.0 id=FAKE0001")
    assert main(["setup"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("airhand 0.2.0 id=FAKE0001\n")
    assert 'select "airhand HID", then "airhand audio"' in out
    assert (fake.mode, fake.commands) == ("touch", [("hosts",)])
    fake.unplug()
    plugged(hosts=[("AA:BB:CC:DD:EE:01", "iPhone")])
    assert main(["update"]) == 0
    assert "select" not in capsys.readouterr().out

    assert main(["hosts", "--serial", "NOSUCH"]) == 1
    assert "not plugged in" in capsys.readouterr().err
