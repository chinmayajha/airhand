import threading

from airhand import AudioClip, _update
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


def test_cli_update_and_error_exit(plugged, monkeypatch, capsys, tmp_path):
    fake = plugged(firmware="airhand 0.2.0")
    monkeypatch.setattr(_update, "update", lambda *_a, **_kw: "airhand 0.2.0 id=FAKE0001")
    monkeypatch.setattr("airhand._cli.update", lambda *_a, **_kw: "airhand 0.2.0 id=FAKE0001")
    assert main(["update", "--port", fake.port]) == 0
    assert "airhand 0.2.0 id=FAKE0001" in capsys.readouterr().out

    assert main(["hosts", "--serial", "NOSUCH"]) == 1
    assert "not plugged in" in capsys.readouterr().err
