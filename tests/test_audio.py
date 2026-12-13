import io
import math
import struct
import threading
import time
import wave
from pathlib import Path

import pytest

from airhand import AudioClip, Dongle, DongleLost, HostUnavailable, LinkEvent, Refused, WrongFirmware
from airhand._frame import CHAN_A2DP_RX, CHAN_HFP_RX, CHAN_HFP_TX, StreamDemux, encode_frame

DATA = Path(__file__).parent / "data"
MEDIA_SBC = (DATA / "media.sbc").read_bytes()  # ffmpeg -c:a sbc of a voice and a tone, stereo at 44.1 kHz
MEDIA = AudioClip.from_wav(DATA / "media.wav")  # ffmpeg's own decode of media.sbc
JOINT_SBC = (DATA / "media_joint.sbc").read_bytes()  # the same sound at 128 kbit/s, joint stereo
JOINT = AudioClip.from_wav(DATA / "media_joint.wav")


def _samples(pcm: bytes) -> tuple[int, ...]:
    return struct.unpack(f"<{len(pcm) // 2}h", pcm)


def _sine_pcm(freq_hz: float, sample_rate: int, duration_s: float, channels: int = 1) -> bytes:
    n = int(sample_rate * duration_s)
    samples = []
    for i in range(n):
        val = int(12000 * math.sin(2 * math.pi * freq_hz * i / sample_rate))
        samples.extend([val] * channels)
    return struct.pack(f"<{len(samples)}h", *samples)


def test_frame_demux_handles_interleaved_utf8_lines_and_binary_frames():
    lines: list[str] = []
    frames: list[tuple[int, int, int, bytes]] = []
    demux = StreamDemux(on_line=lines.append, on_frame=lambda ch, rate, chs, data: frames.append((ch, rate, chs, data)))

    # Payload intentionally contains sync bytes 0xFF 0xFE and newlines inside PCM.
    payload = b"\xff\xfe\n\r\x01\x02\x03\x04"
    f1 = encode_frame(CHAN_A2DP_RX, 22050, 1, payload)
    # UTF-8 line with curly apostrophe (multi-byte UTF-8) must never false-trigger binary sync.
    utf8_line = "1 ok addr=AA:BB:CC:DD:EE:01 name=Chinmay’s iPhone\n".encode()
    f2 = encode_frame(CHAN_HFP_RX, 16000, 1, b"\x10\x20\x30\x40")

    # Feed byte-by-byte to catch every boundary condition.
    stream = utf8_line + f1 + b"2 ok\n" + f2
    for b in stream:
        demux.feed(bytes([b]))

    assert lines == ["1 ok addr=AA:BB:CC:DD:EE:01 name=Chinmay’s iPhone", "2 ok"]
    assert frames == [
        (CHAN_A2DP_RX, 22050, 1, payload),
        (CHAN_HFP_RX, 16000, 1, b"\x10\x20\x30\x40"),
    ]


def test_frame_demux_drops_corrupt_crc_and_resyncs():
    lines: list[str] = []
    frames: list[tuple[int, int, int, bytes]] = []
    demux = StreamDemux(on_line=lines.append, on_frame=lambda ch, rate, chs, data: frames.append((ch, rate, chs, data)))

    bad = bytearray(encode_frame(CHAN_HFP_TX, 16000, 1, b"\x01\x02\x03\x04"))
    bad[-1] ^= 0xFF
    good = encode_frame(CHAN_HFP_RX, 8000, 1, b"\xaa\xbb")

    demux.feed(bytes(bad) + b"5 ok\n" + good)

    assert lines == ["5 ok"]
    assert frames == [(CHAN_HFP_RX, 8000, 1, b"\xaa\xbb")]


@pytest.mark.parametrize("drop_at", [0, 1, 2, 3, 4, 5, 6 + 10, 6 + 19, 6 + 20, "two_payload"])
def test_stream_demux_recovers_lines_and_frames_after_dropped_byte(drop_at):
    lines: list[str] = []
    frames: list[tuple[int, int, int, bytes]] = []
    demux = StreamDemux(on_line=lines.append, on_frame=lambda ch, rate, chs, data: frames.append((ch, rate, chs, data)))

    sample = encode_frame(CHAN_HFP_RX, 16000, 1, b"\x10\x20" * 10)
    broken = sample[:10] + sample[12:] if drop_at == "two_payload" else sample[:drop_at] + sample[drop_at + 1 :]
    good_pcm = b"\xaa\xbb" * 10
    good = encode_frame(CHAN_HFP_RX, 16000, 1, good_pcm)

    demux.feed(broken + b"5 ok conn=yes\nevt a2dp=streaming\n" + good)

    assert lines == ["5 ok conn=yes", "evt a2dp=streaming"]
    assert frames == [(CHAN_HFP_RX, 16000, 1, good_pcm)]


@pytest.mark.parametrize("drop_count", [1, 2])
def test_stream_demux_recovers_good_frame_adjacent_to_broken_frame(drop_count):
    lines: list[str] = []
    frames: list[tuple[int, int, int, bytes]] = []
    demux = StreamDemux(on_line=lines.append, on_frame=lambda ch, rate, chs, data: frames.append((ch, rate, chs, data)))

    sample = encode_frame(CHAN_HFP_RX, 16000, 1, b"\x10\x20" * 10)
    broken = sample[:10] + sample[10 + drop_count :]
    good_pcm = b"\xcc\xdd" * 10
    good = encode_frame(CHAN_HFP_RX, 16000, 1, good_pcm)

    demux.feed(broken + good)

    assert lines == []
    assert frames == [(CHAN_HFP_RX, 16000, 1, good_pcm)]


def test_stream_demux_handles_nested_sync_ascii_crc_and_inflated_length():
    lines: list[str] = []
    frames: list[tuple[int, int, int, bytes]] = []
    demux = StreamDemux(on_line=lines.append, on_frame=lambda ch, rate, chs, data: frames.append((ch, rate, chs, data)))

    # 1. Corrupt CRC 0x52 ('R') + payload with binary command-like bytes must not emit '5' or corrupt '6 ok'.
    bad_crc = bytearray(encode_frame(CHAN_HFP_RX, 16000, 1, b"\xf6\xff5\n"))
    bad_crc[-1] = ord("R")
    # 2. Nested false sync bytes inside an even-length broken frame, UTF-8 lead in sliding window, and a real line.
    nested = encode_frame(
        CHAN_HFP_RX,
        16000,
        1,
        b"\x10\x20" * 4 + b"\xff\xfe\x02\x01\x04\x00\x01\x02\x03\x04\x99" + b"\xe2\x80\x99" + b"A" * 298,
    )
    good = encode_frame(CHAN_HFP_RX, 8000, 1, b"\x11\x22")
    # 3. Inflated length stalled until flush().
    inflated = bytes((0xFF, 0xFE, CHAN_HFP_RX, 1, 0x00, 0x04)) + b"8 ok name=Chinmay\xe2\x80\x99s\n"
    # 4. Stray UTF-8 lead byte after a broken frame, lone trailing 0xFF flushed on idle, then clean overlong line.
    short_broken = encode_frame(CHAN_HFP_RX, 16000, 1, b"\x01\x02\x03\x04")[:-1]
    overlong = b"11 ok " + b"x" * 300 + b"\n"

    demux.feed(bytes(bad_crc) + b"6 ok\n" + nested[:10] + nested[11:] + b"7 ok\n" + good + inflated)
    demux.flush()
    demux.feed(short_broken + b"\xc39 ok\n\xff")
    demux.flush()
    demux.feed(b"10 ok\n" + overlong)

    assert lines[:-1] == ["6 ok", "7 ok", "8 ok name=Chinmay’s", "9 ok", "10 ok"]
    assert lines[-1].startswith("11 ok ") and len(lines[-1]) == 256
    assert frames == [(CHAN_HFP_RX, 8000, 1, b"\x11\x22")]


def test_dongle_recovers_status_and_audio_after_corrupt_frames_from_board(plugged):
    fake = plugged(hfp_state="audio")
    good_pcm = _sine_pcm(440.0, 16000, 0.02, channels=1)
    broken = encode_frame(CHAN_HFP_RX, 16000, 1, b"\x10\x20" * 20)
    broken = broken[:10] + broken[11:]
    with Dongle(port=fake.port) as dongle, dongle.stream_audio(source="hfp") as chunks:
        fake._write(broken)
        assert dongle.status()["conn"] == "yes"
        fake._write(bytes((0xFF, 0xFE, CHAN_HFP_RX, 1, 0x00, 0x04)))
        assert dongle.status()["conn"] == "yes"
        fake.inject_audio(good_pcm, sample_rate=16000, channels=1, source="hfp")
        got = bytearray()
        while len(got) < len(good_pcm):
            got.extend(next(chunks).pcm)
    assert bytes(got) == good_pcm


def test_audio_clip_wav_roundtrip_and_resample(tmp_path):
    pcm_stereo = _sine_pcm(440.0, 44100, 0.1, channels=2)
    clip = AudioClip(pcm_stereo, sample_rate=44100, channels=2)
    assert clip.duration_s == pytest.approx(0.1, abs=1e-3)

    wav_path = tmp_path / "tone.wav"
    clip.save(wav_path)
    loaded = AudioClip.from_wav(wav_path)
    assert loaded == clip

    # Also verify standard wave module reads to_wav() cleanly.
    with wave.open(io.BytesIO(clip.to_wav()), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (2, 2, 44100)

    down = clip.resampled(16000, channels=1)
    assert down.sample_rate == 16000
    assert down.channels == 1
    assert down.duration_s == pytest.approx(0.1, abs=1e-2)
    assert len(down.pcm) % 2 == 0

    tone = _samples(_sine_pcm(440.0, 44100, 0.1))
    left_only = struct.pack(f"<{2 * len(tone)}h", *(s for sample in tone for s in (sample, 0)))
    stereo = AudioClip(left_only, sample_rate=44100, channels=2).resampled(22050, channels=2)
    assert (stereo.channels, stereo.duration_s) == (2, pytest.approx(0.1, abs=1e-3))
    assert max(map(abs, _samples(stereo.pcm)[0::2])) > 10000
    assert set(_samples(stereo.pcm)[1::2]) == {0}


@pytest.mark.parametrize(("stream", "decoded"), [(MEDIA_SBC, MEDIA), (JOINT_SBC, JOINT)], ids=["stereo", "joint"])
def test_audio_status_and_record_from_phone(plugged, stream, decoded):
    fake = plugged(a2dp_state="streaming", a2dp_rate=44100, hfp_state="connected", hfp_rate=16000)
    with Dongle(port=fake.port) as dongle:
        st = dongle.audio_status()
        assert st["a2dp"] == "streaming"
        assert st["hfp"] == "connected"

        def feeder():
            fake.wait_rx_enabled(timeout=1.0)
            fake.inject_audio(stream, sample_rate=44100, channels=2, source="a2dp")

        t = threading.Thread(target=feeder, daemon=True)
        t.start()
        clip = dongle.record(decoded.duration_s, source="a2dp")
        t.join(timeout=1.0)

    assert (clip.sample_rate, clip.channels, len(clip.pcm)) == (44100, 2, len(decoded.pcm))
    assert max(abs(a - b) for a, b in zip(_samples(clip.pcm), _samples(decoded.pcm), strict=True)) <= 4
    assert ("audio", "rx", "off") in fake.commands


def test_record_skips_a_false_media_frame_start(plugged):
    fake = plugged(a2dp_state="streaming", a2dp_rate=44100)
    frame_len = len(MEDIA_SBC) // 103
    false_start = MEDIA_SBC[:3] + bytes([MEDIA_SBC[3] ^ 0xFF])
    stream = MEDIA_SBC[: 3 * frame_len] + false_start + MEDIA_SBC[3 * frame_len :]
    with Dongle(port=fake.port) as dongle:

        def feeder():
            fake.wait_rx_enabled(timeout=1.0)
            fake.inject_audio(stream, sample_rate=44100, channels=2, source="a2dp")

        t = threading.Thread(target=feeder, daemon=True)
        t.start()
        clip = dongle.record(MEDIA.duration_s, source="a2dp")
        t.join(timeout=1.0)

    assert len(clip.pcm) == len(MEDIA.pcm)
    assert max(abs(a - b) for a, b in zip(_samples(clip.pcm), _samples(MEDIA.pcm), strict=True)) <= 4


def test_a_call_audio_frame_with_half_a_sample_is_skipped_and_the_link_stays_up(plugged):
    fake = plugged(hfp_state="audio")
    pcm = _sine_pcm(440.0, 16000, 0.02, channels=1)
    with Dongle(port=fake.port) as dongle, dongle.stream_audio(source="hfp") as chunks:
        fake.inject_audio(b"\x01\x02\x03", sample_rate=16000, channels=1, source="hfp")
        fake.inject_audio(pcm, sample_rate=16000, channels=1, source="hfp")
        got = bytearray()
        while len(got) < len(pcm):
            got.extend(next(chunks).pcm)
        assert dongle.status()["conn"] == "yes"
    assert bytes(got) == pcm


def test_record_returns_empty_clip_when_phone_is_silent(plugged):
    fake = plugged(a2dp_state="connected", hfp_state="connected")
    with Dongle(port=fake.port) as dongle:
        clip = dongle.record(0.05, wait_for_audio_s=0.05)
    assert clip.pcm == b""


def test_hid_commands_work_concurrently_during_audio_stream(plugged):
    fake = plugged(a2dp_state="streaming")
    pcm = _sine_pcm(440.0, 16000, 0.02, channels=1)
    with Dongle(port=fake.port) as dongle, dongle.stream_audio(source="hfp") as chunks:
        fake.inject_audio(pcm, sample_rate=16000, channels=1, source="hfp")
        dongle.tap(0.5, 0.5)
        dongle.key("enter")
        got = bytearray()
        while len(got) < len(pcm):
            got.extend(next(chunks).pcm)

    assert bytes(got) == pcm
    assert ("tap", "0.5000", "0.5000") in fake.commands
    assert ("key", "enter") in fake.commands


def test_play_opens_and_restores_sco_and_resamples_to_hfp_rate(plugged):
    fake = plugged(hfp_state="connected", hfp_rate=16000)
    clip_44k = AudioClip(_sine_pcm(440.0, 44100, 0.04, channels=2), sample_rate=44100, channels=2)
    with Dongle(port=fake.port) as dongle:
        dongle.play(clip_44k)

    assert ("audio", "sco", "on") in fake.commands
    assert ("audio", "sco", "off") in fake.commands
    expected = clip_44k.resampled(16000, channels=1).pcm
    assert fake.tx_audio == expected


def test_play_keeps_sco_open_when_already_active(plugged):
    fake = plugged(hfp_state="audio", hfp_rate=8000)
    clip = AudioClip(_sine_pcm(440.0, 8000, 0.03, channels=1), sample_rate=8000, channels=1)
    with Dongle(port=fake.port) as dongle:
        dongle.play(clip)

    assert ("audio", "sco", "on") not in fake.commands
    assert ("audio", "sco", "off") not in fake.commands
    assert fake.tx_audio == clip.pcm


def test_stream_gives_each_block_its_channel_and_the_link_changes(plugged):
    fake = plugged(a2dp_state="connected", hfp_state="audio")
    chunk = b"\x01\x02" * 160
    with Dongle(port=fake.port) as dongle, dongle.stream_audio(events=True) as items:
        fake.say_event("a2dp=streaming")
        fake.say_event("rx_drop=4")
        fake.inject_audio(chunk, sample_rate=16000, channels=1, source="hfp")
        fake.say_event("hfp=audio rate=8000")
        got = [next(items) for _ in range(5)]

    assert [(e.link, e.state) for e in got if isinstance(e, LinkEvent)] == [
        ("media", "connected"),
        ("call", "audio"),
        ("media", "streaming"),
        ("call", "audio"),
    ]
    block = got[3]
    assert (block.channel, block.pcm, block.dropped) == ("call", chunk, 4)
    assert block.at >= got[2].at


def test_play_names_a_voice_channel_that_the_host_did_not_open(plugged):
    fake = plugged(hfp_state="connected")
    fake.opens_voice_channel = False
    clip = AudioClip(b"\x00\x00" * 160, sample_rate=16000, channels=1)
    with Dongle(port=fake.port) as dongle, pytest.raises(HostUnavailable) as refusal:
        dongle.play(clip, wait_s=0.3)

    assert refusal.value.reason == "no voice channel"
    assert ("audio", "sco", "off") in fake.commands


def test_play_refuses_when_hfp_is_not_connected(plugged):
    fake = plugged(hfp_state="idle")
    clip = AudioClip(b"\x00\x00" * 160, sample_rate=16000, channels=1)
    with Dongle(port=fake.port) as dongle, pytest.raises(HostUnavailable):
        dongle.play(clip)


def test_media_sound_from_a_pre_release_of_this_firmware_is_recorded(plugged):
    fake = plugged(firmware="airhand 0.2.2-rc1", a2dp_state="streaming")
    with Dongle(port=fake.port) as dongle:
        assert dongle.record(0.05, source="a2dp", wait_for_audio_s=0.05).pcm == b""


def test_media_sound_from_older_firmware_is_refused_with_the_fix(plugged):
    fake = plugged(firmware="airhand 0.2.1", a2dp_state="streaming")
    with Dongle(port=fake.port) as dongle, pytest.raises(WrongFirmware, match="airhand setup"):
        dongle.record(0.05, source="a2dp")


def test_bad_audio_source_is_refused(plugged):
    fake = plugged()
    with Dongle(port=fake.port) as dongle, pytest.raises(Refused):
        dongle.record(0.05, source="bluetooth")


def test_stream_audio_raises_dongle_lost_when_unplugged(plugged):
    fake = plugged(a2dp_state="streaming")
    with Dongle(port=fake.port) as dongle, dongle.stream_audio(source="a2dp") as chunks:
        threading.Timer(0.03, fake.unplug).start()
        started = time.monotonic()
        with pytest.raises(DongleLost):
            next(chunks)
        assert time.monotonic() - started < 1.0


def test_record_raises_dongle_lost_when_unplugged(plugged):
    fake = plugged(a2dp_state="streaming")
    with Dongle(port=fake.port) as dongle:
        threading.Timer(0.03, fake.unplug).start()
        started = time.monotonic()
        with pytest.raises(DongleLost):
            dongle.record(5.0, source="a2dp", wait_for_audio_s=5.0)
        assert time.monotonic() - started < 1.0


def test_record_reports_the_drops_the_board_counted(plugged):
    fake = plugged(hfp_state="audio", hfp_rate=16000)
    chunk = b"\x01\x02" * 160

    with Dongle(port=fake.port) as dongle:

        def feeder():
            fake.wait_rx_enabled(timeout=1.0)
            fake.rx_drops += 3
            for _ in range(5):
                fake.inject_audio(chunk, sample_rate=16000, channels=1, source="hfp")

        t = threading.Thread(target=feeder, daemon=True)
        t.start()
        clip = dongle.record(0.04, source="hfp")
        t.join(timeout=1.0)

    assert clip.pcm
    assert clip.dropped == 3


def test_a_second_audio_stream_is_refused_and_the_first_keeps_its_blocks(plugged):
    fake = plugged(hfp_state="audio")
    pcm = _sine_pcm(440.0, 16000, 0.02, channels=1)
    with Dongle(port=fake.port) as dongle, dongle.stream_audio(source="hfp") as chunks:
        with pytest.raises(Refused, match="An audio stream is open"):
            dongle.record(0.05, source="hfp")
        fake.inject_audio(pcm, sample_rate=16000, channels=1, source="hfp")
        got = bytearray()
        while len(got) < len(pcm):
            got.extend(next(chunks).pcm)
    assert bytes(got) == pcm


def _read_in_thread(chunks) -> tuple[threading.Thread, list]:
    got: list = []
    reader = threading.Thread(target=lambda: got.extend(chunks), daemon=True)
    reader.start()
    return reader, got


def test_a_stream_closed_from_another_thread_ends_and_stops_the_board_audio(plugged):
    fake = plugged(hfp_state="audio")
    pcm = _sine_pcm(440.0, 16000, 0.02, channels=1)
    with Dongle(port=fake.port) as dongle:
        with dongle.stream_audio(source="hfp") as chunks:
            reader, got = _read_in_thread(chunks)
            fake.inject_audio(pcm, sample_rate=16000, channels=1, source="hfp")
            while sum(len(clip.pcm) for clip in got) < len(pcm):
                time.sleep(0.01)
            started = time.monotonic()
            chunks.close()
            reader.join(timeout=1.0)
            assert not reader.is_alive()
            assert time.monotonic() - started < 0.5
        assert fake.commands[-1] == ("audio", "rx", "off")
        assert dongle.status()["conn"] == "yes"
    assert b"".join(clip.pcm for clip in got) == pcm


def test_closing_the_dongle_ends_its_stream_and_frees_the_port(plugged):
    fake = plugged(a2dp_state="streaming")
    dongle = Dongle(port=fake.port)

    def stream() -> None:
        with dongle.stream_audio(source="a2dp") as chunks:
            list(chunks)

    reader = threading.Thread(target=stream, daemon=True)
    reader.start()
    assert fake.wait_rx_enabled()
    dongle.close()
    reader.join(timeout=1.0)
    assert not reader.is_alive()
    with Dongle(port=fake.port) as again:
        assert again.status()["conn"] == "yes"
