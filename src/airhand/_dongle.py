from __future__ import annotations

import errno
import itertools
import json
import logging
import queue
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path

from serial import Serial
from serial.tools import list_ports

from airhand._frame import CHAN_A2DP_RX, CHAN_HFP_RX, CHAN_HFP_TX, AudioClip, LinkEvent, StreamDemux, encode_frame
from airhand._sbc import SbcDecoder

FIRMWARE = "airhand"
# The USB-UART bridges of ESP32 boards, by USB vendor and product ID.
BRIDGES = {
    (0x10C4, 0xEA60): "CP210x",
    (0x1A86, 0x7523): "CH340",
    (0x1A86, 0x55D4): "CH9102",
    (0x1A86, 0x55D3): "CH343",
}
# A client works with firmware of its own minor series; until 1.0.0 a minor release may change the protocol.
FIRMWARE_SERIES = "0.2"
MEDIA_FRAMES_SINCE = (0, 2, 2)  # older firmware sent decoded media sound on another frame channel
BAUDRATE = 921600
REPLY_WAIT_S = 2.0
TYPE_WAIT_PER_CHAR_S = 0.05
TEXT_CHUNK = 64
WHEEL_STEP_S = 0.015
HOST_WAIT_S = 10.0
PORT_WAIT_S = 10.0
RESTART_WAIT_S = 10.0
GUARD_WAIT_S = 40.0
GUARD_QUIET_S = 60
POLL_S = 0.1
AUDIO_QUEUE_MAX = 512
TX_CHUNK_SAMPLES = 240  # 15 ms @ 16 kHz (480 bytes), 30 ms @ 8 kHz
TX_PREBUFFER_S = 0.09
AUDIO_SOURCES = frozenset({"auto", "a2dp", "hfp"})
_STREAM_EOF = object()
SOUND_LINKS = {"a2dp": "media", "hfp": "call"}
RX_CHANS = frozenset({CHAN_A2DP_RX, CHAN_HFP_RX})
# A host that reconnects encrypts the link a moment later.
HOST_COMING_UP = frozenset({"not connected", "not secure"})

KEYS = frozenset(
    {
        "enter",
        "return",
        "escape",
        "esc",
        "backspace",
        "tab",
        "space",
        "insert",
        "home",
        "pageup",
        "delete",
        "end",
        "pagedown",
        "right",
        "left",
        "down",
        "up",
        "printscreen",
        "scrolllock",
        "pause",
        "numlock",
        "numpaddivide",
        "numpadmultiply",
        "numpadminus",
        "numpadplus",
        "numpadenter",
        "numpaddecimal",
        "numpadperiod",
        "capslock",
        "menu",
        "application",
    }
    | {f"f{n}" for n in range(1, 25)}
    | {f"numpad{n}" for n in range(10)}
)
MODIFIERS = frozenset({"ctrl", "control", "shift", "alt", "option", "cmd", "command", "gui", "meta", "win"})
MEDIA = frozenset(
    {
        "home",
        "back",
        "search",
        "volup",
        "voldown",
        "mute",
        "playpause",
        "next",
        "previous",
        "stop",
        "brightnessup",
        "brightnessdown",
    }
)
BUTTONS = frozenset({"left", "right", "middle"})

log = logging.getLogger("airhand")


class AirhandError(Exception):
    """Base of every error the client raises."""


class DongleLost(AirhandError):
    """The dongle is not plugged in, cannot be opened, or stopped answering; a command may or may not have run."""


class BoardRestarted(AirhandError):
    """The board restarted itself because a host did not leave; the command in progress or the audio stream ended."""


class HostUnavailable(AirhandError):
    """No host took the command within the wait: it is not connected, or never encrypted the link."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class WrongFirmware(AirhandError):
    """The serial port answers, but not with airhand firmware of this protocol version."""


class Refused(AirhandError):
    """The dongle refused the command and sent nothing for it."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class Unsupported(Refused):
    """The input cannot be sent at all: a character, key or position outside what the dongle supports."""


@dataclass(frozen=True)
class Host:
    """A device paired with the dongle; ``name`` is empty until the dongle has read it from the host."""

    address: str
    name: str
    connected: bool
    chosen: bool


def find_host(hosts: list[Host], host: str) -> Host:
    """The one host whose address, else whose name, is ``host``, ignoring case; raises :class:`Refused` otherwise."""
    wanted = host.strip().casefold()
    for match in (lambda h: h.address.casefold() == wanted, lambda h: h.name.casefold() == wanted):
        found = [h for h in hosts if match(h)]
        if len(found) == 1:
            return found[0]
        if found:
            raise Refused(f"Several paired hosts are named '{host}': use the address", "ambiguous host")
    known = ", ".join(f"{h.name or '?'} ({h.address})" for h in hosts) or "none"
    raise Refused(f"No paired host is '{host}'. Paired: {known}", "unknown host")


def _fields(data: str) -> dict[str, str]:
    return dict(word.split("=", 1) for word in data.split() if "=" in word)


def _host_entry(data: str) -> tuple[str, str]:
    address, _, name = data.partition(" name=")
    return address.removeprefix("addr="), name


@dataclass
class _Receiver:
    queue: queue.Queue[AudioClip | LinkEvent | object]
    dropped: int = 0
    board_dropped: int = 0
    board_base: int = 0
    events: bool = False
    media: SbcDecoder = field(default_factory=SbcDecoder)
    stopped: threading.Event = field(default_factory=threading.Event)


class AudioStream(Iterator[AudioClip | LinkEvent]):
    """The blocks of an open :meth:`Dongle.stream_audio`; ``close()`` from any thread ends the iteration."""

    def __init__(self, receiver: _Receiver) -> None:
        self._receiver = receiver

    def __next__(self) -> AudioClip | LinkEvent:
        stopped = self._receiver.stopped
        while not stopped.is_set():
            try:
                item = self._receiver.queue.get(timeout=POLL_S)
            except queue.Empty:
                continue
            if stopped.is_set():
                break
            if item is _STREAM_EOF:
                raise DongleLost("The dongle link dropped while streaming audio")
            if isinstance(item, AirhandError):
                raise item
            return item  # type: ignore[return-value]
        raise StopIteration

    def close(self) -> None:
        """Ends the iteration within ``POLL_S``; the stream's ``with`` block then stops the board's audio."""
        self._receiver.stopped.set()


def _open_serial(port: str, *, baudrate: int = BAUDRATE, timeout: float = POLL_S) -> Serial:
    """Opens a serial port without changing DTR/RTS (clearing DTR before RTS resets ESP32-DevKitC)."""
    try:
        return Serial(port, baudrate=baudrate, timeout=timeout, exclusive=True)
    except OSError as exc:
        # macOS pseudo-terminals (/dev/ttys*) reject IOSSIOSPEED (ENOTTY) above 230400.
        if exc.errno != errno.ENOTTY or not port.startswith("/dev/ttys") or baudrate == 115200:
            raise
        return Serial(port, baudrate=115200, timeout=timeout, exclusive=True)


class Dongle:
    """One ESP32 airhand dongle on USB serial: HID control plus Bluetooth A2DP/HFP audio.

    Positions are fractions of the host's screen, 0.0 to 1.0. Give the board's USB ``serial`` number or its
    ``port``; with neither, the one plugged-in ESP32 board is used.
    With ``touch``, taps and swipes reach the host as a touch screen, as Android needs, instead of a pointer.
    """

    _series: str | None = FIRMWARE_SERIES
    _drives_host = True

    def __init__(self, serial: str | None = None, *, port: str | None = None, touch: bool = False) -> None:
        if serial is not None and port is not None:
            raise ValueError("give serial or port, not both")
        if port is None and serial is None:
            board = only_board()
            serial, port = (board.serial, None) if board.serial else (None, board.port)
        self._find_port: Callable[[], str | None] = (lambda: port) if port else (lambda: port_of(serial))
        self._lock = threading.Lock()
        self._tx_lock = threading.Lock()
        self._ids = itertools.count(1)
        self._link: Serial | None = None
        self._reader: threading.Thread | None = None
        self._stop_rx = threading.Event()
        self._rx_error: OSError | None = None
        self._pending: dict[str, tuple[threading.Event, list[tuple[str, str]]]] = {}
        self._pending_lock = threading.Lock()
        self._audio_lock = threading.Lock()
        self._audio_stream: _Receiver | None = None
        self._touch = touch
        self._restarting = threading.Event()
        self._stuck = threading.Event()
        self._closed = False
        self.restarts = 0
        self.identity = self._connect(wait_s=0)

    def __enter__(self) -> Dongle:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def tap(self, x: float, y: float, button: str = "left", count: int = 1) -> None:
        """Click at a position; ``count=2`` is a double click."""
        words = [_fraction(x), _fraction(y)]
        if (button, count) != ("left", 1):
            words += [_button(button), str(count)]
        self._call("tap", *words)

    def hold(self, x: float, y: float, ms: int, button: str = "left") -> None:
        """Press at a position for ``ms`` milliseconds: a long press, or a right-button hold."""
        self._call(
            "hold",
            _fraction(x),
            _fraction(y),
            str(ms),
            *([_button(button)] if button != "left" else []),
            extra_wait_s=ms / 1000,
        )

    def move(self, x: float, y: float) -> None:
        """Move the pointer without pressing: a hover."""
        self._call("move", _fraction(x), _fraction(y))

    def swipe(self, start: tuple[float, float], end: tuple[float, float], ms: int, hold_ms: int = 0) -> None:
        """Press at ``start``, wait ``hold_ms``, move to ``end`` over ``ms`` and release: a swipe, or a drag."""
        words = [*map(_fraction, (*start, *end)), str(ms)] + ([str(hold_ms)] if hold_ms else [])
        self._call("swipe", *words, extra_wait_s=(ms + hold_ms) / 1000)

    def wheel(self, lines: int, pan: int = 0) -> None:
        """Turn the wheel by ``lines`` detents; positive is up, away from the user, and positive ``pan`` is right."""
        steps = max(abs(lines), abs(pan))
        self._call("wheel", str(lines), *([str(pan)] if pan else []), extra_wait_s=steps * WHEEL_STEP_S)

    def type_text(self, text: str) -> None:
        for start in range(0, len(text), TEXT_CHUNK):
            chunk = text[start : start + TEXT_CHUNK]
            self._call("text", json.dumps(chunk, ensure_ascii=False), extra_wait_s=len(chunk) * TYPE_WAIT_PER_CHAR_S)

    def key(self, combo: str) -> None:
        """Press and release a key such as ``enter``, ``a`` or ``cmd+space``."""
        self._call("key", combo)

    def media(self, name: str) -> None:
        """Press and release a consumer key: ``home``, ``back``, ``volup`` or ``voldown``."""
        self._call("media", name)

    def status(self) -> dict[str, str]:
        """The dongle's link state, such as ``{"conn": "yes", "sec": "2", "interval_ms": "15"}``."""
        return _fields(self._simple_data("status"))

    def hosts(self) -> list[Host]:
        """The paired hosts."""
        with self._lock:
            summary = _fields(self._host_request("hosts"))
            listed = [_host_entry(self._host_request("host", str(index))) for index in range(int(summary["count"]))]
        return [
            Host(
                address=address,
                name=name,
                connected=address == summary["conn"],
                chosen=address == summary["use"],
            )
            for address, name in listed
        ]

    def use(self, host: str | None, wait_s: float = 20.0) -> Host | None:
        """Let only ``host`` (an address or a name) connect, and wait until it has; ``None`` lets any paired host in.

        When another host is connected, the wait is at least ``GUARD_WAIT_S``: if that host does not leave, the
        board restarts itself after up to 35 s. ``use`` waits through the restart, gives the host ``wait_s`` more
        after it, and ``restarts`` counts it.
        """
        if host is None:
            with self._lock:
                self._host_request("use", "any")
            return None
        hosts = self.hosts()
        target = find_host(hosts, host)
        leaving = any(h.connected and h.address != target.address for h in hosts)
        restarts = self.restarts
        self._stuck.clear()
        with self._lock:
            self._host_request("use", target.address)
        if self._wait_for_host(target, max(wait_s, GUARD_WAIT_S) if leaving else wait_s, wait_s):
            return target
        name = target.name or target.address
        if self.restarts != restarts:
            raise HostUnavailable(
                f"{name} did not connect within {wait_s:g} s after the board restarted, because the old host did not "
                "leave: turn on its Bluetooth and keep it in range",
                "restarted",
            )
        raise HostUnavailable(
            f"{name} did not connect within {wait_s:g} s: turn on its Bluetooth and keep it in range",
            "not connected",
        )

    def _wait_for_host(self, target: Host, wait_s: float, after_restart_s: float) -> bool:
        deadline = time.monotonic() + wait_s
        restarts = self.restarts
        while time.monotonic() < deadline:
            self._raise_if_stuck(f"{target.name or target.address} cannot connect")
            with suppress(BoardRestarted):
                linked = int(self.status().get("sec", "0")) >= 2
                if linked and any(h.connected and h.address == target.address for h in self.hosts()):
                    return True
            if self.restarts != restarts:
                restarts = self.restarts
                deadline = max(deadline, time.monotonic() + after_restart_s)
            time.sleep(POLL_S)
        return False

    def _raise_if_stuck(self, effect: str) -> None:
        if self._stuck.is_set():
            raise HostUnavailable(
                f"The board could not drop the old host, so {effect}: unplug the board and plug it in", "stuck"
            )

    def pair(self, wait_s: float = 120.0) -> Host:
        """Turn away every paired host until a new one pairs, and let only that one connect."""
        known = {h.address for h in self.hosts()}
        self._stuck.clear()
        with self._lock:
            self._host_request("use", "new")
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            self._raise_if_stuck("no new host can pair")
            with suppress(BoardRestarted):
                new = next((h for h in self.hosts() if h.connected and h.address not in known), None)
                if new and int(self.status().get("sec", "0")) >= 2:
                    return new
            time.sleep(POLL_S)
        raise HostUnavailable(
            f"No new host paired within {wait_s:g} s: select airhand HID in its Bluetooth settings",
            "not connected",
        )

    def audio_status(self) -> dict[str, str]:
        """Bluetooth audio state: A2DP sink, HFP hands-free, sample rates, RX/TX status and the call state."""
        return _fields(self._simple_data("audio", "status"))

    def sco(self, enabled: bool) -> None:
        """Open or close the HFP SCO voice channel (used to inject microphone audio into the phone)."""
        self._simple("audio", "sco", "on" if enabled else "off")

    def assistant(self, on: bool = True) -> None:
        """Start or stop the host's voice assistant, as a headset's button does; the host opens the voice channel."""
        self._simple("call", "assistant", "on" if on else "off")

    def dial(self, number: str) -> None:
        """Ask the host to call ``number``; ``audio_status()["call"]`` shows how far the call got."""
        self._simple("call", "dial", number)

    def answer(self) -> None:
        """Answer the incoming call."""
        self._simple("call", "answer")

    def hang_up(self) -> None:
        """End the active call, or reject the incoming one."""
        self._simple("call", "end")

    def tones(self, digits: str) -> None:
        """Send keypad tones (0-9, *, #, A-D) into the active call."""
        self._simple("call", "tones", digits)

    @contextmanager
    def _rx_stream(self, source: str, events: bool = False) -> Iterator[tuple[_Receiver, int]]:
        _validate_audio_source(source)
        running = self.identity.split()[1]
        if source != "hfp" and _version(running) < MEDIA_FRAMES_SINCE:
            raise WrongFirmware(f"Firmware {running} sends media sound in an older form. Run: airhand setup")
        status = self.audio_status()
        start_drops = _rx_drop_count(status)
        stream = _Receiver(queue.Queue(maxsize=AUDIO_QUEUE_MAX), board_base=start_drops, events=events)
        if events:
            for key, link in SOUND_LINKS.items():
                stream.queue.put_nowait(LinkEvent(link, status.get(key, "idle"), time.monotonic()))
        with self._audio_lock:
            if self._audio_stream is not None:
                raise Refused("An audio stream is open: read its blocks instead of opening a second stream", "busy")
            self._audio_stream = stream
        try:
            self._simple("audio", "rx", source)
            yield stream, start_drops
        finally:
            with self._audio_lock:
                self._audio_stream = None
            self._stop_board_rx()

    def _stop_board_rx(self) -> None:
        """Turns off the board's audio, on the open link only: a closed or lost link never opens again for it."""
        with self._lock:
            if self._link is None or self._rx_error is not None or self._restarting.is_set():
                return
            with suppress(OSError):
                self._exchange(("audio", "rx", "off"), REPLY_WAIT_S)

    @contextmanager
    def stream_audio(self, *, source: str = "auto", events: bool = False) -> Iterator[AudioStream]:
        """Stream live audio from the phone (A2DP media, HFP call audio) as :class:`AudioClip` chunks.

        Each chunk has its ``channel`` (``media`` or ``call``), its arrival time ``at`` and the count of blocks
        ``dropped`` since the stream started. With ``events``, a :class:`LinkEvent` gives the state of each sound
        link at the start and at each change, so that silence and a lost link are not the same.
        ``AudioStream.close()`` or :meth:`close` ends the iteration from another thread.
        """
        with self._rx_stream(source, events) as (stream, _start_drops):
            yield AudioStream(stream)

    def record(
        self,
        seconds: float,
        *,
        source: str = "auto",
        wait_for_audio_s: float = 5.0,
    ) -> AudioClip:
        """Capture ``seconds`` of audio from the phone; returns an empty clip if the phone stayed silent."""
        if seconds <= 0:
            raise ValueError("seconds must be positive")
        with self._rx_stream(source) as (stream, start_drops):
            clip = _collect_audio(stream.queue, seconds, wait_for_audio_s)
        fw_drops = max(0, self._fw_rx_drops() - start_drops)
        return replace(clip, dropped=stream.dropped + fw_drops)

    def play(
        self,
        audio: AudioClip | bytes | str | Path,
        *,
        sample_rate: int | None = None,
        open_sco: bool = True,
        wait_s: float = HOST_WAIT_S,
        keep_open: bool = False,
    ) -> int:
        """Stream audio in real time into the phone's Bluetooth headset microphone over HFP SCO.

        Waits ``wait_s`` for the voice channel; ``keep_open`` leaves a channel that this call opened.
        Returns the count of audio frames that the board had no room for; 0 does not prove that the phone got them.
        """
        clip = _coerce_clip(audio, sample_rate)
        restarts = self.restarts
        status = self._hfp_status()
        opened_sco = open_sco and status.get("hfp") != "audio"
        if opened_sco:
            self.sco(True)
        try:
            if status.get("hfp") != "audio":
                status = self._wait_sco_active(wait_s)
            mono = clip.resampled(int(status.get("hfp_rate", "16000")), channels=1)
            self._send_audio_frames(mono, restarts)
            after = self.audio_status()
            self._raise_if_restarted(restarts)
            return max(0, _drop_count(after, "tx_drop") - _drop_count(status, "tx_drop"))
        finally:
            # A restart closed the voice channel and reset the board's counts.
            if opened_sco and not keep_open and not self._restarted_since(restarts):
                with suppress(AirhandError, OSError):
                    self.sco(False)

    def forget(self, host: str) -> Host:
        """Forget one paired host (an address or a name); the others stay paired."""
        target = find_host(self.hosts(), host)
        with self._lock:
            self._host_request("forget", target.address)
        return target

    def unpair(self) -> None:
        """Forget every host the dongle has paired with."""
        self._simple("unpair")

    def close(self) -> None:
        """Releases the port and ends an open audio stream; a closed dongle never opens the port again."""
        with self._lock:
            self._closed = True
            with self._audio_lock:
                if self._audio_stream is not None:
                    self._audio_stream.stopped.set()
            if self._link is None:
                return
            if self._drives_host:
                try:
                    self._exchange(("reset",), REPLY_WAIT_S)
                except OSError as exc:
                    log.debug("reset on close failed: %s", exc)
            self._drop_link()

    def _hfp_status(self) -> dict[str, str]:
        st = self.audio_status()
        if st.get("hfp", "idle") == "idle":
            raise HostUnavailable(
                "No host is connected for Bluetooth HFP audio: pair and connect the phone as a headset",
                "not connected",
            )
        return st

    def _restarted_since(self, restarts: int) -> bool:
        return self._restarting.is_set() or self.restarts != restarts

    def _raise_if_restarted(self, restarts: int) -> None:
        if self._restarted_since(restarts):
            raise BoardRestarted("The board restarted during 'play'; the rest of the sound was not sent")

    def _wait_sco_active(self, wait_s: float) -> dict[str, str]:
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            st = self.audio_status()
            if st.get("hfp") == "audio":
                return st
            time.sleep(POLL_S)
        raise HostUnavailable(f"The host did not open the voice channel in {wait_s:g} s", "no voice channel")

    def _fw_rx_drops(self) -> int:
        try:
            return _rx_drop_count(self.audio_status())
        except (AirhandError, OSError):
            return 0

    def _send_audio_frames(self, clip: AudioClip, restarts: int) -> None:
        chunk_bytes = TX_CHUNK_SAMPLES * 2
        bytes_per_s = clip.sample_rate * 2
        start = time.monotonic()
        sent = 0
        for offset in range(0, len(clip.pcm), chunk_bytes):
            self._raise_if_restarted(restarts)
            payload = clip.pcm[offset : offset + chunk_bytes]
            frame = encode_frame(CHAN_HFP_TX, clip.sample_rate, 1, payload)
            self._write_raw(frame)
            sent += len(payload)
            ahead = (sent / bytes_per_s) - (time.monotonic() - start)
            if ahead > TX_PREBUFFER_S:
                time.sleep(ahead - TX_PREBUFFER_S)
        remaining = (sent / bytes_per_s) - (time.monotonic() - start)
        if remaining > 0:
            time.sleep(remaining)

    def _write_raw(self, data: bytes) -> None:
        with self._tx_lock:
            link = self._link
            if link is None:
                raise DongleLost("The dongle link is closed")
            try:
                link.write(data)
                link.flush()
                return
            except OSError as exc:
                error = exc
        # _lock comes before _tx_lock everywhere, and a request in progress may use the link.
        with self._lock:
            if self._link is link:
                self._drop_link()
        raise DongleLost(f"The dongle link dropped during audio write: {error}") from error

    def _simple_data(self, *words: str) -> str:
        with self._lock:
            status, data = self._request(words, REPLY_WAIT_S)
        if status != "ok":
            raise _refusal(words[0], data)
        return data

    def _simple(self, *words: str) -> None:
        self._simple_data(*words)

    def _host_request(self, *words: str) -> str:
        status, data = self._request(words, REPLY_WAIT_S)
        if status != "ok":
            raise _refusal(words[0], data)
        return data

    def _call(self, *words: str, extra_wait_s: float = 0.0) -> str:
        wait_s = REPLY_WAIT_S + extra_wait_s
        deadline = time.monotonic() + HOST_WAIT_S
        with self._lock:
            status, data = self._request(words, wait_s)
            while status == "err" and data in HOST_COMING_UP and time.monotonic() < deadline:
                time.sleep(POLL_S)
                status, data = self._request(words, wait_s)
        if status == "ok":
            return data
        raise _refusal(words[0], data)

    def _request(self, words: tuple[str, ...], wait_s: float) -> tuple[str, str]:
        self._ensure_link(words[0])
        if self._restarting.is_set():
            self._recover_restart()
        try:
            reply = self._exchange(words, wait_s, recover=True)
        except OSError:
            self._drop_link()
            self.identity = self._connect(wait_s=PORT_WAIT_S)
            with self._lost_during(words[0]):
                reply = self._exchange(words, wait_s, recover=True)
        if reply is None and self._restarting.is_set():
            self._recover_restart()
            raise BoardRestarted(f"The board restarted during '{words[0]}'; it was not resent")
        if reply is None:
            self._drop_link()
            raise DongleLost(f"The dongle stopped answering during '{words[0]}'; it was not resent")
        return reply

    def _ensure_link(self, command: str) -> None:
        if self._closed:
            raise DongleLost(f"The dongle is closed; '{command}' was not sent")
        if self._link is None or self._rx_error is not None:
            self._drop_link()
            self.identity = self._connect(wait_s=PORT_WAIT_S)

    def _recover_restart(self) -> None:
        deadline = time.monotonic() + RESTART_WAIT_S
        with self._lost_during("restart"):
            while not self._back_from_restart():
                if time.monotonic() > deadline:
                    break
                time.sleep(POLL_S)
            else:
                self._restarting.clear()
                if self._drives_host:
                    self._set_mode(self.identity, self._link.port)
                self._count_restart()
                return
        # The boot ROM talks at another baud rate, and its bytes can look like the start of an audio frame.
        self._drop_link()
        try:
            self.identity = self._connect(wait_s=PORT_WAIT_S)
        except WrongFirmware as exc:
            raise DongleLost("The board did not answer after it restarted: unplug it and plug it in") from exc
        self._count_restart()

    def _count_restart(self) -> None:
        self.restarts += 1
        log.warning("The board restarted, because a host did not leave; the mode is set again")

    def _back_from_restart(self) -> bool:
        reply = self._exchange(("status",), REPLY_WAIT_S)
        if reply is None:
            return False
        # The old start can still answer before it restarts; it is never a guard start younger than the quiet time.
        # The board answers before its Bluetooth is up, and until then it lists no hosts.
        fields = _fields(reply[1])
        young = int(fields.get("uptime_s", GUARD_QUIET_S)) < GUARD_QUIET_S
        return fields.get("boot") == "guard" and young and fields.get("bt", "on") != "starting"

    @contextmanager
    def _lost_during(self, command: str) -> Iterator[None]:
        try:
            yield
        except OSError as exc:
            self._drop_link()
            raise DongleLost(f"The dongle link dropped during '{command}': {exc}") from exc

    def _connect(self, wait_s: float) -> str:
        port = self._wait_port(wait_s)
        try:
            self._open_link(port)
            reply = self._exchange(("version",), REPLY_WAIT_S)
        except OSError as exc:
            self._drop_link()
            reason = "another program holds it" if exc.errno == errno.EAGAIN else exc
            raise DongleLost(f"Could not open the dongle on {port}: {reason}") from exc
        return self._verify_and_configure(reply, port)

    def _wait_port(self, wait_s: float) -> str:
        port = self._find_port()
        deadline = time.monotonic() + wait_s
        while port is None and time.monotonic() < deadline:
            time.sleep(POLL_S)
            port = self._find_port()
        if port is None:
            raise DongleLost("The dongle is not plugged in")
        return port

    def _open_link(self, port: str) -> None:
        self._link = _open_serial(port)
        self._link.reset_input_buffer()
        self._rx_error = None
        self._restarting.clear()
        self._stop_rx.clear()
        self._reader = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader.start()

    def _verify_and_configure(self, reply: tuple[str, str] | None, port: str) -> str:
        try:
            identity = _checked_identity(reply, port, self._series)
            if self._drives_host:
                self._set_mode(identity, port)
        except WrongFirmware:
            self._drop_link()
            raise
        except OSError as exc:
            self._drop_link()
            raise DongleLost(f"Could not open the dongle on {port}: {exc}") from exc
        return identity

    def _set_mode(self, identity: str, port: str) -> None:
        wanted = "touch" if self._touch else "pointer"
        mode = self._exchange(("mode", wanted), REPLY_WAIT_S)
        if mode is None:
            raise OSError(f"no reply to 'mode {wanted}'")
        if mode != ("ok", "") and self._touch:
            raise WrongFirmware(f"The dongle on {port} runs {identity}; touch needs {FIRMWARE} 0.2.0 or later")

    def _exchange(self, words: tuple[str, ...], wait_s: float, *, recover: bool = False) -> tuple[str, str] | None:
        request_id = self._send(words)
        reply = self._wait_reply(request_id, wait_s)
        if reply is None and recover and not self._restarting.is_set():
            recovery_id = self._send(("result", str(request_id)))
            reply = self._wait_reply(recovery_id, REPLY_WAIT_S)
            if reply == ("err", "unknown id") and _repeatable(words):
                # No result for the id. A line with a damaged id can still run, so an action does not go again.
                reply = self._wait_reply(self._send(words), wait_s)
        return reply

    def _send(self, words: tuple[str, ...]) -> int:
        request_id = next(self._ids)
        event = threading.Event()
        with self._pending_lock:
            self._pending[str(request_id)] = (event, [])
        line = (" ".join((str(request_id), *words)) + "\n").encode("utf-8")
        with self._tx_lock:
            if self._link is None:
                self._pop_pending(str(request_id))
                raise OSError("The dongle link is closed")
            try:
                self._link.write(line)
                self._link.flush()
            except OSError:
                self._pop_pending(str(request_id))
                raise
        return request_id

    def _wait_reply(self, request_id: int, wait_s: float) -> tuple[str, str] | None:
        key = str(request_id)
        with self._pending_lock:
            entry = self._pending.get(key)
        if entry is None:
            return None
        event, box = entry
        deadline = time.monotonic() + wait_s
        while not event.is_set() and time.monotonic() < deadline:
            if self._rx_error is not None:
                self._pop_pending(key)
                raise self._rx_error
            event.wait(min(POLL_S, max(0.0, deadline - time.monotonic())))
        self._pop_pending(key)
        return box[0] if box else None

    def _pop_pending(self, key: str) -> None:
        with self._pending_lock:
            self._pending.pop(key, None)

    def _reader_loop(self) -> None:
        demux = StreamDemux(on_line=self._on_line, on_frame=self._on_frame, channels=RX_CHANS)
        try:
            while not self._stop_rx.is_set():
                link = self._link
                if link is None:
                    return
                try:
                    chunk = link.read(link.in_waiting or 1)
                    if chunk:
                        demux.feed(chunk)
                    else:
                        demux.flush()
                except OSError as exc:
                    self._fail_reader(exc)
                    return
                except Exception as exc:
                    # A dead reader would leave each request to wait out its timeout.
                    log.exception("The reader stopped on bytes from the dongle")
                    self._fail_reader(OSError(f"bad bytes from the dongle: {exc}"))
                    return
        finally:
            self._end_audio_stream()

    def _fail_reader(self, exc: OSError) -> None:
        if not self._stop_rx.is_set():
            self._rx_error = exc
            self._wake_all_pending()

    def _on_line(self, line: str) -> None:
        reply_id, _, rest = line.partition(" ")
        if reply_id == "evt":
            self._on_event(rest)
            return
        status, _, data = rest.partition(" ")
        if status in ("ok", "err"):
            with self._pending_lock:
                entry = self._pending.get(reply_id)
            if entry is not None:
                entry[1].append((status, data))
                entry[0].set()
                return
        log.debug("skipped a line of %d characters that is not this reply", len(line))

    def _on_event(self, event: str) -> None:
        name, _, data = event.partition(" ")
        if name == "stuck":
            self._on_stuck(restart=_fields(data).get("restart") == "yes")
            return
        key, _, value = event.partition("=")
        state = value.split(" ")[0]
        with self._audio_lock:
            stream = self._audio_stream
            if stream is None:
                return
            if key == "rx_drop" and state.isdigit():
                stream.board_dropped = max(0, int(state) - stream.board_base)
            elif key in SOUND_LINKS and stream.events:
                _push_audio_chunk(stream, LinkEvent(SOUND_LINKS[key], state, time.monotonic()))

    def _on_stuck(self, *, restart: bool) -> None:
        if not restart:
            log.warning("The board could not drop a host and did not restart: unplug it and plug it in")
            self._stuck.set()
            return
        self._restarting.set()
        self._wake_all_pending()
        self._end_audio_stream(BoardRestarted("The board restarted, because a host did not leave"))

    def _on_frame(self, chan: int, sample_rate: int, channels: int, payload: bytes) -> None:
        if not payload:
            return
        at = time.monotonic()
        with self._audio_lock:
            stream = self._audio_stream
            if stream is None:
                return
            media = chan == CHAN_A2DP_RX
            clips = stream.media.feed(payload) if media else [AudioClip(payload, sample_rate, channels)]
            for clip in clips:
                dropped = stream.dropped + stream.board_dropped
                _push_audio_chunk(stream, replace(clip, channel="media" if media else "call", at=at, dropped=dropped))

    def _end_audio_stream(self, end: object = _STREAM_EOF) -> None:
        with self._audio_lock:
            stream = self._audio_stream
            if stream is None:
                return
            if stream.queue.full():
                with suppress(queue.Empty):
                    stream.queue.get_nowait()
            with suppress(queue.Full):
                stream.queue.put_nowait(end)

    def _wake_all_pending(self) -> None:
        with self._pending_lock:
            for event, _ in self._pending.values():
                event.set()

    def _drop_link(self) -> None:
        self._stop_rx.set()
        link = self._link
        if link is not None:
            with suppress(OSError, AttributeError):
                link.cancel_read()
        reader, self._reader = self._reader, None
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=1.0)
        self._link = None
        if link is not None:
            with suppress(OSError):
                link.close()
        self._wake_all_pending()
        self._end_audio_stream()


def _push_audio_chunk(stream: _Receiver, clip: AudioClip | LinkEvent) -> None:
    if stream.queue.full():
        with suppress(queue.Empty):
            stream.queue.get_nowait()
        stream.dropped += 1
        if stream.dropped == 1:
            log.warning("audio receive queue full; dropping oldest chunk")
    with suppress(queue.Full):
        stream.queue.put_nowait(clip)


def _repeatable(words: tuple[str, ...]) -> bool:
    return words[0] in {"status", "hosts", "host"} or words[:2] in {("audio", "status"), ("audio", "rx")}


def _drop_count(status: dict[str, str], key: str) -> int:
    try:
        return int(status.get(key, "0"))
    except ValueError:
        return 0


def _rx_drop_count(status: dict[str, str]) -> int:
    return _drop_count(status, "rx_drop")


def _collect_audio(audio_q: queue.Queue[AudioClip | object], seconds: float, wait_for_audio_s: float) -> AudioClip:
    buf = bytearray()
    rate, channels = 0, 0
    deadline = time.monotonic() + wait_for_audio_s
    started = False
    while (remaining := deadline - time.monotonic()) > 0:
        chunk = _next_audio_chunk(audio_q, remaining)
        if chunk is None:
            continue
        if chunk is _STREAM_EOF:
            raise DongleLost("The dongle link dropped while recording audio")
        if isinstance(chunk, AirhandError):
            raise chunk
        assert isinstance(chunk, AudioClip)
        if not started:
            rate, channels, started = chunk.sample_rate, chunk.channels, True
            deadline = time.monotonic() + seconds
        buf.extend(_align_chunk(chunk, rate, channels))
        if len(buf) >= int(seconds * rate * channels * 2):
            break
    return AudioClip(bytes(buf), sample_rate=rate or 16000, channels=channels or 1)


def _next_audio_chunk(audio_q: queue.Queue[AudioClip | object], remaining: float) -> AudioClip | object | None:
    try:
        return audio_q.get(timeout=min(POLL_S, remaining))
    except queue.Empty:
        return None


def _align_chunk(chunk: AudioClip, rate: int, channels: int) -> bytes:
    if (chunk.sample_rate, chunk.channels) != (rate, channels):
        return chunk.resampled(rate, channels=channels).pcm
    return chunk.pcm


def _coerce_clip(audio: AudioClip | bytes | str | Path, sample_rate: int | None) -> AudioClip:
    if isinstance(audio, AudioClip):
        return audio
    if isinstance(audio, (str, Path)):
        return AudioClip.from_wav(audio)
    if audio[:4] == b"RIFF":
        return AudioClip.from_wav(audio)
    if sample_rate is None:
        raise ValueError("sample_rate is required when passing raw PCM bytes")
    return AudioClip(audio, sample_rate=sample_rate, channels=1)


def _validate_audio_source(source: str) -> None:
    if source not in AUDIO_SOURCES:
        allowed = ", ".join(sorted(AUDIO_SOURCES))
        raise Refused(f"Unknown audio source '{source}'; expected one of {allowed}", "bad args")


@dataclass(frozen=True)
class Board:
    port: str
    serial: str | None
    bridge: str


def boards(serial: str | None = None) -> list[Board]:
    """The plugged-in ESP32 boards, found by their USB-UART bridge; no port is opened."""
    found: dict[tuple, Board] = {}
    for port in sorted(list_ports.comports(), key=lambda p: p.device):
        bridge = BRIDGES.get((port.vid, port.pid))
        if bridge is None or serial not in (None, port.serial_number):
            continue
        # A vendor driver adds a second node for the same board.
        same_board = (port.vid, port.pid, port.serial_number, port.location or port.device)
        found.setdefault(same_board, Board(port.device, port.serial_number or None, bridge))
    return list(found.values())


def port_of(serial_number: str | None) -> str | None:
    """The port of the ESP32 board with this USB serial number, or None when it is not plugged in."""
    if serial_number is None:
        return None
    found = boards(serial_number)
    if len(found) > 1:
        ports = ", ".join(board.port for board in found)
        raise ValueError(f"Several ESP32 boards have the USB serial {serial_number} ({ports}): give the port of one")
    return found[0].port if found else None


def serial_numbers() -> list[str]:
    """The USB serial numbers of the plugged-in ESP32 boards; no port is opened."""
    return sorted(board.serial for board in boards() if board.serial)


def no_board() -> DongleLost:
    bridges = ", ".join(sorted(set(BRIDGES.values())))
    return DongleLost(f"No ESP32 board is plugged in (for a USB bridge other than {bridges}, give its port)")


def only_board() -> Board:
    found = boards()
    if not found:
        raise no_board()
    if len(found) > 1:
        listed = ", ".join(f"{board.port} ({board.serial})" if board.serial else board.port for board in found)
        raise ValueError(
            f"Several ESP32 boards are plugged in: {listed}. Give the serial or port of one; airhand list shows them"
        )
    return found[0]


def _fraction(value: float) -> str:
    if not 0.0 <= value <= 1.0:
        raise Unsupported(f"Position {value:.4f} is outside the screen", "position")
    return f"{value:.4f}"


def _button(name: str) -> str:
    if name not in BUTTONS:
        raise Unsupported(f"Button '{name}' is not one of {', '.join(sorted(BUTTONS))}", "button")
    return name


def _refusal(command: str, reason: str) -> AirhandError:
    if reason == "not connected":
        return HostUnavailable("No host is connected to the dongle: pair it, or turn on the host's Bluetooth", reason)
    if reason == "stuck":
        return HostUnavailable(
            "The board could not drop a host, so no host can connect: unplug the board and plug it in", reason
        )
    if reason == "not secure":
        return HostUnavailable(
            "The host connected but did not encrypt the link: forget the dongle on the host and pair it again", reason
        )
    if reason.startswith("unsupported"):
        return Unsupported(f"The dongle refused '{command}': {reason}", reason)
    return Refused(f"The dongle refused '{command}': {reason}", reason)


def _version(text: str) -> tuple[int, ...]:
    """The numbers of a version such as ``0.2.2``, ``0.2.2-rc1`` or ``0.2.2-3-gabc1234``."""
    match = re.match(r"\d+(?:\.\d+)*", text)
    return tuple(map(int, match.group().split("."))) if match else ()


def _checked_identity(reply: tuple[str, str] | None, port: str, series: str | None) -> str:
    words = reply[1].split() if reply and reply[0] == "ok" else []
    running = words[1].rsplit(".", 1)[0] if len(words) > 1 else ""
    if len(words) < 2 or words[0] != FIRMWARE:
        raise WrongFirmware(
            f"The ESP32 on {port} does not run {FIRMWARE} firmware; set it up: airhand setup --port {port}"
        )
    if series not in (None, running):
        raise WrongFirmware(
            f"The ESP32 on {port} runs {' '.join(words)}; this client needs {FIRMWARE_SERIES}.x. Run: airhand setup"
        )
    return " ".join(words)
