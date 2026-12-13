import threading

import pytest

from airhand import (
    AudioClip,
    BoardRestarted,
    Dongle,
    DongleLost,
    HostUnavailable,
    Refused,
    Unsupported,
    WrongFirmware,
    _dongle,
    serial_numbers,
)
from airhand._dongle import boards

HOSTS = [("AA:BB:CC:DD:EE:01", "Phone"), ("AA:BB:CC:DD:EE:02", "Tablet")]


def test_commands_reach_the_dongle_as_fractions(plugged):
    fake = plugged()
    with Dongle(port=fake.port) as dongle:
        dongle.tap(0.5, 0.25)
        dongle.swipe((0.5, 0.8), (0.5, 0.2), 400)
        dongle.key("cmd+space")
        dongle.media("home")
    assert fake.commands == [
        ("tap", "0.5000", "0.2500"),
        ("swipe", "0.5000", "0.8000", "0.5000", "0.2000", "400"),
        ("key", "cmd+space"),
        ("media", "home"),
        ("reset",),
    ]


def test_a_long_string_lands_intact(plugged):
    fake = plugged()
    text = ('pass "quoted" \\ back\nslash ' * 10)[:200]
    Dongle(port=fake.port).type_text(text)
    assert fake.typed() == text


@pytest.mark.parametrize(
    "send", [lambda d: d.type_text("price €5"), lambda d: d.key("hyper+a"), lambda d: d.tap(1.5, 0.5)]
)
def test_input_the_dongle_cannot_send_is_refused(plugged, send):
    fake = plugged()
    with pytest.raises(Unsupported):
        send(Dongle(port=fake.port))


@pytest.mark.parametrize("behaviour", [{"firmware": "other-firmware 0.1.0"}, {"silent_after": -1}])
def test_a_board_without_airhand_firmware_says_how_to_set_it_up(plugged, behaviour):
    fake = plugged(**behaviour)
    with pytest.raises(WrongFirmware, match=f"{fake.port}.*airhand setup"):
        Dongle()


@pytest.mark.parametrize(
    ("behaviour", "reason"),
    [({"host_connected": False}, "not connected"), ({"unencrypted_replies": 10**6}, "not secure")],
)
def test_a_host_that_stays_unavailable_is_reported(plugged, behaviour, reason):
    fake = plugged(**behaviour)
    with pytest.raises(HostUnavailable) as unavailable:
        Dongle(port=fake.port).tap(0.1, 0.1)
    assert unavailable.value.reason == reason


def test_a_tap_waits_while_a_reconnected_host_encrypts_the_link(plugged):
    fake = plugged(unencrypted_replies=2)
    Dongle(port=fake.port).tap(0.1, 0.1)
    assert [words[0] for words in fake.commands] == ["tap", "tap", "tap"]


def test_an_echoed_command_is_not_taken_as_its_reply(plugged):
    fake = plugged(echo=True)
    dongle = Dongle(port=fake.port)
    dongle.type_text("hello")
    dongle.tap(0.5, 0.5)
    assert fake.typed() == "hello"


def test_a_lost_reply_is_recovered_without_tapping_twice(plugged):
    fake = plugged(swallow={"tap"})
    Dongle(port=fake.port).tap(0.5, 0.5)
    assert fake.commands == [("tap", "0.5000", "0.5000")]


def test_a_read_that_the_board_never_got_is_sent_again(plugged):
    fake = plugged(lose={"status"})
    assert Dongle(port=fake.port).status()["conn"] == "yes"


def test_an_action_that_the_board_may_have_run_is_not_sent_again(plugged):
    fake = plugged(lose={"tap"})
    with pytest.raises(Refused, match="unknown id"):
        Dongle(port=fake.port).tap(0.5, 0.5)
    assert fake.commands == []


def test_a_silent_dongle_is_reported_lost(plugged):
    fake = plugged(silent_after=0)
    with pytest.raises(DongleLost):
        Dongle(port=fake.port).tap(0.5, 0.5)


def test_a_replugged_dongle_is_found_again_by_its_serial(plugged):
    first = plugged()
    dongle = Dongle(first.serial_number)
    first.unplug()
    second = plugged()
    dongle.tap(0.5, 0.5)
    assert second.commands == [("tap", "0.5000", "0.5000")]


def test_a_missing_dongle_is_reported_lost(plugged):
    with pytest.raises(DongleLost, match="not plugged in"):
        Dongle("NOSUCH")


def test_other_refusals_keep_their_reason(plugged):
    fake = plugged()
    fake._reply = lambda words: "err partial 1/2 failed -5" if words[0] == "tap" else "ok airhand 0.2.0 id=X"
    with pytest.raises(Refused) as refused:
        Dongle(port=fake.port).tap(0.5, 0.5)
    assert refused.value.reason == "partial 1/2 failed -5"


def test_the_only_plugged_in_dongle_is_found_without_a_serial(plugged):
    with pytest.raises(DongleLost, match="No ESP32 board"):
        Dongle()
    fake = plugged(serial_number="ONLY")
    Dongle().tap(0.5, 0.5)
    assert fake.commands == [("tap", "0.5000", "0.5000")]
    plugged(serial_number="OTHER")
    with pytest.raises(ValueError, match=r"(?=.*ONLY)(?=.*OTHER)"):
        Dongle()


@pytest.mark.parametrize(("left_in", "touch", "expected"), [("pointer", True, "touch"), ("touch", False, "pointer")])
def test_opening_sets_the_mode_whatever_the_last_client_left(plugged, left_in, touch, expected):
    fake = plugged(mode=left_in)
    Dongle(port=fake.port, touch=touch).close()
    assert fake.mode == expected


def test_old_series_firmware_is_refused(plugged):
    fake = plugged(firmware="airhand 0.1.7")
    with pytest.raises(WrongFirmware, match="0.2.x"):
        Dongle(port=fake.port)


def _port(device, vid=None, pid=None, serial_number=None, location=None):
    return type(
        "Port", (), {"device": device, "vid": vid, "pid": pid, "serial_number": serial_number, "location": location}
    )


def test_listing_boards_opens_no_port_and_keeps_only_esp32_bridges(monkeypatch):
    comports = [
        _port("/dev/cu.Bluetooth-Incoming-Port"),
        _port("/dev/cu.printer", 0x9999, 1, "P1", "1-2"),
        _port("/dev/cu.usbserial-1130", 0x10C4, 0xEA60, "CP1", "1-1.3"),
        _port("/dev/cu.wchusbserial1440", 0x1A86, 0x7523, None, "1-4"),
        _port("/dev/cu.usbserial-1440", 0x1A86, 0x7523, None, "1-4"),
    ]
    monkeypatch.setattr(_dongle.list_ports, "comports", lambda: comports)
    monkeypatch.setattr(_dongle, "_open_serial", lambda *_a, **_kw: pytest.fail("listing must never open ports"))
    assert [(b.port, b.serial, b.bridge) for b in boards()] == [
        ("/dev/cu.usbserial-1130", "CP1", "CP210x"),
        ("/dev/cu.usbserial-1440", None, "CH340"),
    ]
    assert serial_numbers() == ["CP1"]
    assert _dongle.port_of("CP1") == "/dev/cu.usbserial-1130"
    assert _dongle.port_of("P1") is None
    with pytest.raises(ValueError, match="usbserial-1130.*usbserial-1440.*airhand list"):
        Dongle()


def test_the_only_board_without_a_usb_serial_is_opened_by_its_port(plugged, monkeypatch):
    fake = plugged()
    monkeypatch.setattr(_dongle.list_ports, "comports", lambda: [_port(fake.port, 0x1A86, 0x7523)])
    Dongle().tap(0.5, 0.5)
    assert fake.commands == [("tap", "0.5000", "0.5000")]


def test_call_commands_reach_the_dongle_and_the_call_state_follows(plugged):
    fake = plugged()
    with Dongle(port=fake.port) as dongle:
        dongle.assistant()
        dongle.dial("+15550100")
        assert dongle.audio_status()["call"] == "outgoing"
        dongle.tones("12#")
        dongle.hang_up()
        assert dongle.audio_status()["call"] == "idle"
    assert [words[1:] for words in fake.commands if words[0] == "call"] == [
        ("assistant", "on"),
        ("dial", "+15550100"),
        ("tones", "12#"),
        ("end",),
    ]


@pytest.mark.parametrize("behaviour", [{}, {"guard_after_s": 0.6}, {"boot_noise": True}])
def test_a_switch_from_a_host_that_does_not_leave_waits_through_the_board_restart(plugged, behaviour):
    fake = plugged(hosts=HOSTS, drop_sticks=True, **behaviour)
    with Dongle(port=fake.port, touch=True) as dongle:
        assert dongle.use("Tablet", wait_s=0.2).name == "Tablet"
        dongle.tap(0.5, 0.5)
        assert (dongle.restarts, dongle.status()["boot"], fake.mode) == (1, "guard", "touch")
    assert ("tap", "0.5000", "0.5000") in fake.commands


@pytest.mark.parametrize(
    ("behaviour", "reason", "restarts"),
    [({"reconnects": False}, "restarted", 1), ({"guard_restarts": False}, "stuck", 0)],
)
def test_a_switch_that_the_guard_cannot_finish_says_why(plugged, behaviour, reason, restarts):
    fake = plugged(hosts=HOSTS, drop_sticks=True, **behaviour)
    dongle = Dongle(port=fake.port)
    with pytest.raises(HostUnavailable) as unavailable:
        dongle.use("Tablet", wait_s=1)
    assert (unavailable.value.reason, dongle.restarts) == (reason, restarts)


def test_a_pairing_that_the_board_cannot_start_says_why_and_so_does_each_switch_after_it(plugged):
    fake = plugged(hosts=HOSTS, drop_sticks=True, guard_restarts=False)
    dongle = Dongle(port=fake.port)
    with pytest.raises(HostUnavailable) as pairing:
        dongle.pair(wait_s=5)
    with pytest.raises(HostUnavailable) as switch:
        dongle.use("Tablet", wait_s=5)
    assert (pairing.value.reason, switch.value.reason) == ("stuck", "stuck")


def test_a_board_that_does_not_come_back_from_its_restart_is_reported_lost(plugged):
    fake = plugged(hosts=HOSTS, drop_sticks=True, restart_s=60)
    with pytest.raises(DongleLost, match="did not answer after it restarted"):
        Dongle(port=fake.port).use("Tablet", wait_s=1)


def test_a_board_restart_ends_an_open_audio_stream_with_its_own_error(plugged):
    fake = plugged(hosts=HOSTS, drop_sticks=True, a2dp_state="streaming")
    switched = []
    with Dongle(port=fake.port) as dongle, dongle.stream_audio(source="a2dp") as chunks:
        switch = threading.Thread(target=lambda: switched.append(dongle.use("Tablet", wait_s=3)))
        switch.start()
        with pytest.raises(BoardRestarted):
            next(chunks)
        assert len(dongle.hosts()) == len(HOSTS)
        switch.join()
    assert [host.name for host in switched] == ["Tablet"]


def test_a_board_restart_during_play_is_raised_not_counted_as_no_loss(plugged):
    fake = plugged(hosts=HOSTS, drop_sticks=True, hfp_state="audio")
    speech = AudioClip(b"\x01\x00" * 16000, sample_rate=16000)
    with Dongle(port=fake.port) as dongle:
        switch = threading.Timer(0.1, lambda: dongle.use("Tablet", wait_s=3))
        switch.start()
        with pytest.raises(BoardRestarted):
            dongle.play(speech)
        switch.join()
