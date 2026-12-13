import os
import shutil
import struct
import subprocess
import threading
import time
from pathlib import Path

import pytest
from serial import Serial

from airhand import BUTTONS, KEYS, MEDIA, MODIFIERS, Dongle, Host, HostUnavailable, Refused, Unsupported
from airhand._frame import CHAN_HFP_RX, CHAN_HFP_TX, StreamDemux, encode_frame

FIRMWARE = Path(__file__).resolve().parent.parent / "firmware"
VERSION = ".".join(
    line.split("=")[1].strip()
    for line in (FIRMWARE / "VERSION").read_text().splitlines()
    if line.split("=")[0].strip() in ("VERSION_MAJOR", "VERSION_MINOR", "PATCHLEVEL")
)
KEYS_REPORT, MOUSE, CONSUMER, POINTER, TOUCH = range(5)
RELEASE = (KEYS_REPORT, 0, 0, 0, 0, 0, 0, 0, 0)


@pytest.fixture(scope="session")
def radio(tmp_path_factory) -> Path:
    compiler = shutil.which("cc")
    if compiler is None:
        pytest.skip("needs a C compiler to build the protocol core for this computer")
    binary = tmp_path_factory.mktemp("radio") / "fake_radio"
    subprocess.run(
        [
            compiler,
            "-std=c11",
            "-D_DEFAULT_SOURCE",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-pthread",
            f'-DPROTO_VERSION="{VERSION}"',
            "-o",
            str(binary),
            str(FIRMWARE / "tests" / "fake_radio.c"),
            str(FIRMWARE / "main" / "proto.c"),
            str(FIRMWARE / "main" / "frame.c"),
        ],
        check=True,
    )
    return binary


class Radio:
    def __init__(self, binary: Path, log: Path, host: bool, sleep: bool = False) -> None:
        self.log = log
        log.write_text("")
        env = {**os.environ, "FAKE_RADIO_SLEEP": "1"} if sleep else None
        self.proc = subprocess.Popen(
            [str(binary), str(log), "1" if host else "0"], stdout=subprocess.PIPE, text=True, env=env
        )
        self.port = self.proc.stdout.readline().strip()

    def reports(self) -> list[tuple]:
        return [tuple(map(int, line.split())) for line in self.log.read_text().splitlines()]

    def clear(self) -> None:
        self.log.write_text("")


@pytest.fixture
def serve(radio, tmp_path):
    started: list[Radio] = []

    def start(host: bool = True, sleep: bool = False) -> Radio:
        started.append(Radio(radio, tmp_path / f"reports{len(started)}.log", host, sleep=sleep))
        return started[-1]

    yield start
    for running in started:
        running.proc.kill()


def key(mod: int, code: int) -> list[tuple]:
    return [(KEYS_REPORT, mod, 0, code, 0, 0, 0, 0, 0), RELEASE]


def test_pointer_commands_become_reports(serve):
    radio = serve()
    dongle = Dongle(port=radio.port)
    assert dongle.identity == f"airhand {VERSION} id=HOST"

    dongle.tap(0.5, 0.25)
    assert radio.reports() == [(POINTER, b, 0, 64, 0, 32) for b in (0, 1, 0)]

    radio.clear()
    dongle.tap(0.5, 0.25, button="right", count=2)
    assert [r[1] for r in radio.reports()] == [0, 2, 0, 2, 0]

    radio.clear()
    dongle.hold(0.5, 0.25, 30)
    dongle.move(0.0, 1.0)
    assert [r[1] for r in radio.reports()] == [0, 1, 0, 0]
    assert radio.reports()[-1] == (POINTER, 0, 0, 0, 255, 127)

    radio.clear()
    dongle.swipe((0.0, 0.0), (1.0, 1.0), 30, hold_ms=20)
    swipe = radio.reports()
    assert [r[1] for r in swipe] == [0, 1, 1, 1, 0]
    assert swipe[-1] == (POINTER, 0, 255, 127, 255, 127)

    radio.clear()
    dongle.wheel(-3, 2)
    assert radio.reports() == [(MOUSE, 0, 0, 0, 255, 1), (MOUSE, 0, 0, 0, 255, 1), (MOUSE, 0, 0, 0, 255, 0)]


def test_touch_mode_sends_one_finger_instead_of_the_pointer(serve):
    radio = serve()
    dongle = Dongle(port=radio.port, touch=True)

    dongle.tap(0.5, 0.25)
    assert radio.reports() == [(TOUCH, 3, 0, 0, 64, 0, 32, 1), (TOUCH, 0, 0, 0, 64, 0, 32, 1)]

    radio.clear()
    dongle.move(0.1, 0.1)
    dongle.swipe((0.0, 0.0), (1.0, 1.0), 30)
    swipe = radio.reports()
    assert [r[1] for r in swipe] == [3, 3, 3, 0]
    assert swipe[-1] == (TOUCH, 0, 0, 255, 127, 255, 127, 1)

    radio.clear()
    dongle.close()
    assert radio.reports()[-1] == (TOUCH, 0, 0, 255, 127, 255, 127, 1)


def test_keyboard_commands_become_reports(serve):
    radio = serve()
    dongle = Dongle(port=radio.port)

    dongle.type_text('Hi #~"\n')
    assert radio.reports() == key(2, 11) + key(0, 12) + key(0, 44) + key(2, 32) + key(2, 53) + key(2, 52) + key(0, 40)

    radio.clear()
    dongle.key("cmd+space")
    dongle.key("CTRL+a")
    dongle.key("f24")
    dongle.key("meta")
    dongle.media("home")
    assert radio.reports() == key(8, 44) + key(1, 4) + key(0, 115) + key(8, 0) + [
        (CONSUMER, 0x23, 0x02),
        (CONSUMER, 0, 0),
    ]

    radio.clear()
    dongle.close()
    assert radio.reports() == [RELEASE, (MOUSE, 0, 0, 0, 0, 0), (CONSUMER, 0, 0), (POINTER, 0, 0, 0, 0, 0)]


def test_every_published_name_is_accepted(serve):
    dongle = Dongle(port=serve().port)
    for name in KEYS:
        dongle.key(name)
    for modifier in MODIFIERS:
        dongle.key(f"{modifier}+a")
    for name in MEDIA:
        dongle.media(name)
    for button in BUTTONS:
        dongle.tap(0.5, 0.5, button=button)


@pytest.mark.parametrize(
    "send",
    [lambda d: d.type_text("café"), lambda d: d.key("hyper+a"), lambda d: d.key("f25"), lambda d: d.media("power")],
)
def test_names_outside_the_tables_are_unsupported(serve, send):
    with pytest.raises(Unsupported):
        send(Dongle(port=serve().port))


def test_bad_arguments_are_refused(serve):
    dongle = Dongle(port=serve().port)
    with pytest.raises(Refused) as refused:
        dongle.tap(0.5, 0.5, count=9)
    assert refused.value.reason == "bad args"


def test_status_and_unpair_send_no_input(serve):
    radio = serve()
    dongle = Dongle(port=radio.port)
    assert dongle.status() == {"conn": "yes", "sec": "2"}
    dongle.unpair()
    assert radio.reports() == []


def test_choosing_a_host_by_name_or_address(serve):
    radio = serve()
    dongle = Dongle(port=radio.port)
    pixel = Host("AA:BB:CC:DD:EE:01", "Pixel", connected=True, chosen=False)
    ipad = Host("AA:BB:CC:DD:EE:02", "iPad", connected=False, chosen=False)
    assert dongle.hosts() == [pixel, ipad]
    assert dongle.use("ipad").address == ipad.address
    assert [(h.name, h.connected, h.chosen) for h in dongle.hosts()] == [("Pixel", False, False), ("iPad", True, True)]
    assert dongle.use("aa:bb:cc:dd:ee:01").name == "Pixel"
    with pytest.raises(Refused, match="Pixel \\(AA:BB:CC:DD:EE:01\\)"):
        dongle.use("Galaxy")
    dongle.use(None)
    assert not any(h.chosen for h in dongle.hosts())
    assert radio.reports() == []


def test_raw_lines_keep_working(serve):
    radio = serve()
    with Serial(radio.port, timeout=1) as link:

        def ask(line: str) -> str:
            link.write(f"{line}\n".encode())
            return link.readline().decode().strip()

        assert ask("7 key enter") == "7 ok"
        assert ask("8 result 7") == "8 ok"
        assert ask("9 result 6") == "9 err unknown id"
        assert ask("10 text " + '"' + "a" * 300 + '"') == "10 err line too long"
        assert ask("11 bogus") == "11 err unknown verb"
        assert ask("12 tap 1.5 0.5") == "12 err bad args"
        assert ask("14 use 00:00:00:00:00:00") == "14 err unknown host"
        assert ask("15 host 2") == "15 err bad args"
        assert ask('13 text "unterminated') == "13 err bad json"
        radio.clear()
        assert ask("547") == "0 ok"
        assert ask("0 0 4 0 0 0 0 0") == "0 ok"
        assert ask("a 0 100 200") == "0 ok"
        assert radio.reports() == [
            (CONSUMER, 0x23, 0x02),
            (KEYS_REPORT, 0, 0, 4, 0, 0, 0, 0, 0),
            (POINTER, 0, 100, 0, 200, 0),
        ]


def test_without_a_host_nothing_is_sent(serve, fast):
    radio = serve(host=False)
    dongle = Dongle(port=radio.port)
    with pytest.raises(HostUnavailable):
        dongle.tap(0.5, 0.5)
    dongle.close()
    assert radio.reports() == []


def test_c_audio_framing_and_protocol_loopback(serve):
    radio = serve()
    pcm = bytes(range(256)) * 2  # 512 bytes = 256 mono 16-bit samples
    with Dongle(port=radio.port) as dongle:
        st = dongle.audio_status()
        assert st["hfp"] == "connected"
        assert st["peer"] == "AA:BB:CC:DD:EE:01"
        assert st["rx_drop"] == "0"
        assert st["tx_drop"] == "0"
        dongle.sco(True)
        assert dongle.audio_status()["hfp"] == "audio"
        with dongle.stream_audio(source="hfp") as chunks:
            dongle.play(pcm, sample_rate=16000, open_sco=False)
            got = bytearray()
            while len(got) < len(pcm):
                got.extend(next(chunks).pcm)
        assert bytes(got) == pcm
        dongle.sco(False)
        assert dongle.audio_status()["hfp"] == "connected"
        with pytest.raises(Refused):
            dongle._simple("audio", "bogus")


def test_c_audio_frames_flow_concurrently_during_blocking_hold(serve):
    radio = serve(sleep=True)
    pcm = b"\x11\x22" * (16000 // 2)  # 0.5 s @ 16 kHz mono
    with Dongle(port=radio.port) as dongle:
        dongle.sco(True)
        with dongle.stream_audio(source="hfp") as chunks:
            hold_done = threading.Event()
            play_done = threading.Event()
            seen_before_hold_done = 0

            def do_play():
                dongle.play(pcm, sample_rate=16000, open_sco=False)
                play_done.set()

            def do_hold():
                time.sleep(0.05)
                dongle.hold(0.5, 0.5, 250)
                hold_done.set()

            tp = threading.Thread(target=do_play, daemon=True)
            th = threading.Thread(target=do_hold, daemon=True)
            tp.start()
            th.start()
            got = bytearray()
            while len(got) < len(pcm):
                got.extend(next(chunks).pcm)
                if not hold_done.is_set():
                    seen_before_hold_done = len(got)
            tp.join(timeout=2.0)
            th.join(timeout=2.0)
            assert play_done.is_set() and hold_done.is_set()
        assert bytes(got) == pcm
        # More than the initial 90 ms prebuffer must have looped back while hold() was sleeping.
        assert seen_before_hold_done > 16000 * 2 * 0.25


def test_c_call_commands_reach_the_host_and_refuse_a_bad_number(serve):
    radio = serve()
    with Dongle(port=radio.port) as dongle:
        dongle.assistant()
        assert dongle.audio_status()["hfp"] == "audio"
        dongle.assistant(False)
        dongle.dial("+15550100")
        assert dongle.audio_status()["call"] == "outgoing"
        dongle.tones("12#")
        dongle.hang_up()
        assert dongle.audio_status()["call"] == "idle"
        dongle.answer()
        assert dongle.audio_status()["call"] == "active"
        for refused in (lambda: dongle.dial("12 34"), lambda: dongle.dial("x" * 3), lambda: dongle.tones("9" * 33)):
            with pytest.raises(Refused) as bad:
                refused()
            assert bad.value.reason == "bad args"


def _read_until_line(link: Serial, expected_prefix: bytes, timeout_s: float = 1.0) -> tuple[list[str], list[tuple]]:
    lines: list[str] = []
    frames: list[tuple] = []
    demux = StreamDemux(on_line=lines.append, on_frame=lambda ch, rate, chs, data: frames.append((ch, rate, chs, data)))
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        chunk = link.read(link.in_waiting or 1)
        if chunk:
            demux.feed(chunk)
            if any(line.encode().startswith(expected_prefix) for line in lines):
                return lines, frames
    return lines, frames


@pytest.mark.parametrize("drop_at", [0, 1, 2, 3, 4, 5, 6 + 240, 6 + 479, 6 + 480])
def test_c_demux_delivers_command_lines_after_a_broken_frame(serve, drop_at):
    radio = serve()
    frame = encode_frame(CHAN_HFP_TX, 16000, 1, b"\x10\x20" * 240)
    broken = frame[:drop_at] + frame[drop_at + 1 :]
    with Serial(radio.port, timeout=0.05) as link:
        link.write(broken + b"7 status\n8 version\n")
        lines, _ = _read_until_line(link, b"8 ok ")
    assert "7 ok conn=yes sec=2" in lines
    assert f"8 ok airhand {VERSION} id=HOST" in lines


def test_c_demux_recovers_after_long_printable_payload_and_nested_sync(serve):
    radio = serve()
    long_ascii = encode_frame(CHAN_HFP_TX, 16000, 1, b"\xe2\x80\x99" + b"A" * 477)
    nested_payload = b"\x10\x20" * 10 + b"\xff\xfe\x03\x01\x04\x00\xaa\xbb\xcc\xdd\xee" + b"\x10" + b"\x10\x20" * 10
    nested = encode_frame(CHAN_HFP_TX, 16000, 1, nested_payload)
    short_broken = encode_frame(CHAN_HFP_TX, 16000, 1, b"\x01\x02\x03\x04")[:-1]
    good_pcm = b"\x22\x33" * 240
    good = encode_frame(CHAN_HFP_TX, 16000, 1, good_pcm)
    with Serial(radio.port, timeout=0.05) as link:
        link.write(b"1 audio rx hfp\n")
        assert _read_until_line(link, b"1 ok")[0] == ["1 ok"]

        link.write(long_ascii[1:] + b"6 status\n")
        assert "6 ok conn=yes sec=2" in _read_until_line(link, b"6 ok ")[0]

        link.write(nested[:10] + nested[11:] + b"7 status\n" + good + b"8 version\n")
        lines, frames = _read_until_line(link, b"8 ok ")
        link.write(short_broken + b"\xc39 status\n")
        lines_stray, _ = _read_until_line(link, b"9 ok ")
    assert "7 ok conn=yes sec=2" in lines
    assert "9 ok conn=yes sec=2" in lines_stray
    assert frames == [(CHAN_HFP_RX, 16000, 1, good_pcm)]


def test_c_demux_recovers_after_corrupt_ascii_crc_and_inflated_length(serve):
    radio = serve()
    # Flipping CRC 0xAD of b"\x01\x02\x03\x04" gives 0x52 ('R'), which precedes "7 status\n" if replayed.
    bad_crc = bytearray(encode_frame(CHAN_HFP_TX, 16000, 1, b"\x01\x02\x03\x04"))
    bad_crc[-1] ^= 0xFF
    small = encode_frame(CHAN_HFP_TX, 16000, 1, b"\x01\x02\x03\x04")
    # Dropping len_hi (0x00) turns length into 0x0104 (260), longer than the bytes that follow.
    inflated = small[:5] + small[6:]
    with Serial(radio.port, timeout=0.05) as link:
        link.write(bytes(bad_crc) + b"6 status\n")
        lines1, _ = _read_until_line(link, b"6 ok ")
        assert "6 ok conn=yes sec=2" in lines1

        link.write(inflated + b"7 status\n")
        lines2, _ = _read_until_line(link, b"7 ok ")
        assert "7 ok conn=yes sec=2" in lines2


@pytest.mark.parametrize("broken_kind", ["drop_len_hi", "drop_one_payload", "drop_two_payload"])
def test_c_demux_preserves_a_good_frame_and_line_after_a_broken_frame(serve, broken_kind):
    radio = serve()
    good_pcm = b"\x22\x33" * 240
    good = encode_frame(CHAN_HFP_TX, 16000, 1, good_pcm)
    sample = encode_frame(CHAN_HFP_TX, 16000, 1, b"\x10\x20" * 240)
    if broken_kind == "drop_len_hi":
        # Dropping len_hi (0x00) turns len into 0x0104 (260), swallowing the start of the good frame.
        small = encode_frame(CHAN_HFP_TX, 16000, 1, b"\x01\x02\x03\x04")
        broken = small[:5] + small[6:]
    elif broken_kind == "drop_one_payload":
        broken = sample[:10] + sample[11:]
    else:
        broken = sample[:10] + sample[12:]

    with Serial(radio.port, timeout=0.05) as link:
        link.write(b"1 audio rx hfp\n")
        lines_init, _ = _read_until_line(link, b"1 ok")
        assert lines_init == ["1 ok"]

        link.write(broken + good + b"9 status\n")
        lines, frames = _read_until_line(link, b"9 ok ")
    assert "9 ok conn=yes sec=2" in lines
    assert frames == [(CHAN_HFP_RX, 16000, 1, good_pcm)]


@pytest.mark.parametrize(
    "pcm",
    [
        struct.pack("<2h", -10, 0x0A35),  # \xf6\xff5\n
        struct.pack("<3h", -10, 53, 0x0A00),  # \xf6\xff5\x00\x00\n
        struct.pack("<3h", -10, 0x3435, 0x0A37),  # \xf6\xff547\n (Home usage in v1)
    ],
)
@pytest.mark.parametrize("drop_at", [0, 6])
def test_c_demux_does_not_run_binary_payload_as_a_command(serve, pcm, drop_at):
    radio = serve()
    frame = encode_frame(CHAN_HFP_TX, 16000, 1, pcm)
    broken = frame[:drop_at] + frame[drop_at + 1 :]
    with Serial(radio.port, timeout=0.05) as link:
        link.write(broken + b"7 status\n8 status\n")
        lines, _ = _read_until_line(link, b"8 ok ")
    assert radio.reports() == []
    assert "7 ok conn=yes sec=2" in lines
