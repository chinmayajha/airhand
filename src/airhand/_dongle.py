from __future__ import annotations

import errno
import itertools
import json
import logging
import queue
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from serial import Serial
from serial.tools import list_ports

from airhand._frame import CHAN_A2DP_RX, CHAN_HFP_RX, CHAN_HFP_TX, AudioClip, StreamDemux, encode_frame

FIRMWARE = "airhand"
USB_PRODUCT = "airhand"
# Common ESP32 USB-UART bridges and native USB-JTAG VIDs: Silicon Labs CP210x, Espressif, WCH CH34x, FTDI.
ESP32_VIDS = frozenset({0x10C4, 0x303A, 0x1A86, 0x0403})
# A client works with firmware of its own minor series; until 1.0.0 a minor release may change the protocol.
FIRMWARE_SERIES = "0.2"
BAUDRATE = 921600
REPLY_WAIT_S = 2.0
PROBE_WAIT_S = 0.5
TYPE_WAIT_PER_CHAR_S = 0.05
TEXT_CHUNK = 64
WHEEL_STEP_S = 0.015
HOST_WAIT_S = 10.0
PORT_WAIT_S = 10.0
POLL_S = 0.1
AUDIO_QUEUE_MAX = 128
TX_CHUNK_SAMPLES = 240  # 15 ms @ 16 kHz (480 bytes), 30 ms @ 8 kHz
TX_PREBUFFER_S = 0.09
AUDIO_SOURCES = frozenset({"auto", "a2dp", "hfp"})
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


def _open_serial(port: str, *, baudrate: int = BAUDRATE, timeout: float = POLL_S) -> Serial:
    """Opens a serial port without toggling DTR/RTS so an ESP32 board does not auto-reset."""
    link = Serial()
    link.port = port
    link.baudrate = baudrate
    link.timeout = timeout
    link.dtr = False
    link.rts = False
    try:
        link.open()
    except OSError as exc:
        # macOS ptys reject IOSSIOSPEED (ENOTTY) above 230400; fall back to standard B115200 for ptys.
        if exc.errno != errno.ENOTTY or baudrate == 115200:
            raise
        link.baudrate = 115200
        link.open()
    return link


class Dongle:
    """One ESP32 airhand dongle on USB serial: HID control plus Bluetooth A2DP/HFP audio.

    Positions are fractions of the host's screen, 0.0 to 1.0. Give the dongle's ``serial`` (ESP32 chip ID or
    USB serial number) or a fixed ``port``; with neither, the one plugged-in dongle is used.
    With ``touch``, taps and swipes reach the host as a touch screen, as Android needs, instead of a pointer.
    """

    _series: str | None = FIRMWARE_SERIES

    def __init__(self, serial: str | None = None, *, port: str | None = None, touch: bool = False) -> None:
        if serial is not None and port is not None:
            raise ValueError("give serial or port, not both")
        if port is None and serial is None:
            serial = _only_dongle()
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
        self._audio_queue: queue.Queue[AudioClip] | None = None
        self._touch = touch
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
        """Let only ``host`` (an address or a name) connect, and wait until it has; ``None`` lets any paired host in."""
        if host is None:
            with self._lock:
                self._host_request("use", "any")
            return None
        target = find_host(self.hosts(), host)
        with self._lock:
            self._host_request("use", target.address)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            linked = int(self.status().get("sec", "0")) >= 2
            if linked and any(h.connected and h.address == target.address for h in self.hosts()):
                return target
            time.sleep(POLL_S)
        raise HostUnavailable(
            f"{target.name or target.address} did not connect within {wait_s:g} s: "
            "turn on its Bluetooth and keep it in range",
            "not connected",
        )

    def audio_status(self) -> dict[str, str]:
        """Bluetooth audio state: A2DP sink, HFP hands-free, sample rates and RX/TX status."""
        return _fields(self._simple_data("audio", "status"))

    def sco(self, enabled: bool) -> None:
        """Open or close the HFP SCO voice channel (used to inject microphone audio into the phone)."""
        self._simple("audio", "sco", "on" if enabled else "off")

    @contextmanager
    def stream_audio(self, *, source: str = "auto", stereo: bool = False) -> Iterator[Iterator[AudioClip]]:
        """Stream live audio from the phone (A2DP media and/or HFP call audio) as :class:`AudioClip` chunks."""
        _validate_audio_source(source)
        audio_q: queue.Queue[AudioClip] = queue.Queue(maxsize=AUDIO_QUEUE_MAX)
        with self._audio_lock:
            self._audio_queue = audio_q
        self._simple("audio", "rx", source, "stereo" if stereo else "mono")
        try:
            yield _queue_iter(audio_q)
        finally:
            with self._audio_lock:
                self._audio_queue = None
            with suppress(AirhandError, OSError):
                self._simple("audio", "rx", "off")

    def record(
        self,
        seconds: float,
        *,
        source: str = "auto",
        stereo: bool = False,
        wait_for_audio_s: float = 5.0,
    ) -> AudioClip:
        """Capture ``seconds`` of audio from the phone; returns an empty clip if the phone stayed silent."""
        if seconds <= 0:
            raise ValueError("seconds must be positive")
        _validate_audio_source(source)
        audio_q: queue.Queue[AudioClip] = queue.Queue(maxsize=AUDIO_QUEUE_MAX)
        with self._audio_lock:
            self._audio_queue = audio_q
        self._simple("audio", "rx", source, "stereo" if stereo else "mono")
        try:
            return _collect_audio(audio_q, seconds, wait_for_audio_s)
        finally:
            with self._audio_lock:
                self._audio_queue = None
            with suppress(AirhandError, OSError):
                self._simple("audio", "rx", "off")

    def play(
        self,
        audio: AudioClip | bytes | str | Path,
        *,
        sample_rate: int | None = None,
        open_sco: bool = True,
        wait: bool = True,
    ) -> None:
        """Stream audio into the phone's Bluetooth headset microphone over HFP SCO."""
        clip = _coerce_clip(audio, sample_rate)
        rate, opened_sco = self._prepare_hfp_tx(open_sco)
        mono = clip.resampled(rate, channels=1)
        try:
            self._send_audio_frames(mono, wait=wait)
        finally:
            if opened_sco:
                with suppress(AirhandError, OSError):
                    self.sco(False)

    def unpair(self) -> None:
        """Forget every host the dongle has paired with."""
        self._simple("unpair")

    def close(self) -> None:
        with self._lock:
            if self._link is None:
                return
            try:
                self._exchange(("reset",), REPLY_WAIT_S)
            except OSError as exc:
                log.debug("reset on close failed: %s", exc)
            self._drop_link()

    def _prepare_hfp_tx(self, open_sco: bool) -> tuple[int, bool]:
        st = self.audio_status()
        hfp = st.get("hfp", "idle")
        if hfp == "idle":
            raise HostUnavailable(
                "No host is connected for Bluetooth HFP audio: pair and connect the phone as a headset",
                "not connected",
            )
        opened = False
        if hfp != "audio":
            if open_sco:
                self.sco(True)
                opened = True
            st = self._wait_sco_active()
        return int(st.get("hfp_rate", "16000")), opened

    def _wait_sco_active(self) -> dict[str, str]:
        deadline = time.monotonic() + HOST_WAIT_S
        while time.monotonic() < deadline:
            st = self.audio_status()
            if st.get("hfp") == "audio":
                return st
            time.sleep(POLL_S)
        raise HostUnavailable("HFP SCO voice channel did not open in time", "not connected")

    def _send_audio_frames(self, clip: AudioClip, *, wait: bool) -> None:
        chunk_bytes = TX_CHUNK_SAMPLES * 2
        bytes_per_s = clip.sample_rate * 2
        start = time.monotonic()
        sent = 0
        for offset in range(0, len(clip.pcm), chunk_bytes):
            payload = clip.pcm[offset : offset + chunk_bytes]
            frame = encode_frame(CHAN_HFP_TX, clip.sample_rate, 1, payload)
            self._write_raw(frame)
            sent += len(payload)
            if wait:
                ahead = (sent / bytes_per_s) - (time.monotonic() - start)
                if ahead > TX_PREBUFFER_S:
                    time.sleep(ahead - TX_PREBUFFER_S)
        if wait:
            remaining = (sent / bytes_per_s) - (time.monotonic() - start)
            if remaining > 0:
                time.sleep(remaining)

    def _write_raw(self, data: bytes) -> None:
        with self._tx_lock:
            if self._link is None:
                raise DongleLost("The dongle link is closed")
            try:
                self._link.write(data)
                self._link.flush()
            except OSError as exc:
                self._drop_link()
                raise DongleLost(f"The dongle link dropped during audio write: {exc}") from exc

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
        if status == "err" and data == "unknown verb":
            raise Unsupported(
                f"The dongle's firmware cannot choose a host: run 'airhand update' ({self.identity})", data
            )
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
        if self._link is None or self._rx_error is not None:
            self._drop_link()
            self.identity = self._connect(wait_s=PORT_WAIT_S)
        try:
            reply = self._exchange(words, wait_s, recover=True)
        except OSError:
            self._drop_link()
            self.identity = self._connect(wait_s=PORT_WAIT_S)
            with self._lost_during(words[0]):
                reply = self._exchange(words, wait_s, recover=True)
        if reply is None:
            self._drop_link()
            raise DongleLost(f"The dongle stopped answering during '{words[0]}'; it was not resent")
        return reply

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
            raise DongleLost(f"Could not open the dongle on {port}: {exc}") from exc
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
        self._stop_rx.clear()
        self._reader = threading.Thread(target=self._reader_loop, daemon=True)
        self._reader.start()

    def _verify_and_configure(self, reply: tuple[str, str] | None, port: str) -> str:
        try:
            identity = _checked_identity(reply, port, self._series)
            wanted = "touch" if self._touch else "pointer"
            mode = self._exchange(("mode", wanted), REPLY_WAIT_S)
            if mode is None:
                raise OSError(f"no reply to 'mode {wanted}'")
            if mode != ("ok", "") and self._touch:
                raise WrongFirmware(f"The dongle on {port} runs {identity}; touch needs {FIRMWARE} 0.2.0 or later")
        except WrongFirmware:
            self._drop_link()
            raise
        except OSError as exc:
            self._drop_link()
            raise DongleLost(f"Could not open the dongle on {port}: {exc}") from exc
        return identity

    def _exchange(self, words: tuple[str, ...], wait_s: float, *, recover: bool = False) -> tuple[str, str] | None:
        request_id = self._send(words)
        reply = self._wait_reply(request_id, wait_s)
        if reply is None and recover:
            recovery_id = self._send(("result", str(request_id)))
            reply = self._wait_reply(recovery_id, REPLY_WAIT_S)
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
        demux = StreamDemux(on_line=self._on_line, on_frame=self._on_frame)
        while not self._stop_rx.is_set():
            link = self._link
            if link is None:
                return
            try:
                chunk = link.read(link.in_waiting or 1)
            except OSError as exc:
                if not self._stop_rx.is_set():
                    self._rx_error = exc
                    self._wake_all_pending()
                return
            if chunk:
                demux.feed(chunk)

    def _on_line(self, line: str) -> None:
        reply_id, _, rest = line.partition(" ")
        status, _, data = rest.partition(" ")
        if status in ("ok", "err"):
            with self._pending_lock:
                entry = self._pending.get(reply_id)
            if entry is not None:
                entry[1].append((status, data))
                entry[0].set()
                return
        log.debug("skipped a line of %d characters that is not this reply", len(line))

    def _on_frame(self, chan: int, sample_rate: int, channels: int, payload: bytes) -> None:
        if chan not in (CHAN_A2DP_RX, CHAN_HFP_RX) or not payload:
            return
        with self._audio_lock:
            audio_q = self._audio_queue
        if audio_q is None:
            return
        clip = AudioClip(payload, sample_rate=sample_rate, channels=channels)
        if audio_q.full():
            with suppress(queue.Empty):
                audio_q.get_nowait()
        with suppress(queue.Full):
            audio_q.put_nowait(clip)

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


def _queue_iter(audio_q: queue.Queue[AudioClip]) -> Iterator[AudioClip]:
    while True:
        yield audio_q.get()


def _collect_audio(audio_q: queue.Queue[AudioClip], seconds: float, wait_for_audio_s: float) -> AudioClip:
    buf = bytearray()
    rate, channels = 0, 0
    deadline = time.monotonic() + wait_for_audio_s
    started = False
    while (remaining := deadline - time.monotonic()) > 0:
        chunk = _next_audio_chunk(audio_q, remaining)
        if chunk is None:
            continue
        if not started:
            rate, channels, started = chunk.sample_rate, chunk.channels, True
            deadline = time.monotonic() + seconds
        buf.extend(_align_chunk(chunk, rate, channels))
        if len(buf) >= int(seconds * rate * channels * 2):
            break
    return AudioClip(bytes(buf), sample_rate=rate or 16000, channels=channels or 1)


def _next_audio_chunk(audio_q: queue.Queue[AudioClip], remaining: float) -> AudioClip | None:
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


def candidate_ports() -> list:
    """All plugged-in serial ports that could be an airhand ESP32 dongle (flashed or factory)."""
    return [port for port in list_ports.comports() if _is_candidate(port)]


def _is_candidate(port) -> bool:
    if getattr(port, "product", None) == USB_PRODUCT:
        return True
    return getattr(port, "vid", None) in ESP32_VIDS


def probe_chip_id(port_device: str) -> str | None:
    """Probes one serial port with ``version`` (without resetting ESP32) and returns its ``id=`` if it runs airhand."""
    try:
        link = _open_serial(port_device, timeout=PROBE_WAIT_S)
    except OSError:
        return None
    try:
        link.reset_input_buffer()
        link.write(b"1 version\n")
        link.flush()
        deadline = time.monotonic() + PROBE_WAIT_S
        while time.monotonic() < deadline:
            line = link.readline().decode("utf-8", errors="replace").strip()
            if line.startswith("1 ok airhand "):
                return _fields(line.removeprefix("1 ok ")).get("id")
    except OSError:
        return None
    finally:
        with suppress(OSError):
            link.close()
    return None


def _dongle_entries() -> list[tuple[str, str]]:
    """Returns ``(serial_or_chip_id, device_path)`` for every plugged-in airhand dongle."""
    found: list[tuple[str, str]] = []
    for port in candidate_ports():
        if getattr(port, "product", None) == USB_PRODUCT and port.serial_number:
            found.append((port.serial_number, port.device))
            continue
        chip_id = probe_chip_id(port.device)
        if chip_id:
            found.append((chip_id, port.device))
    return found


def port_of(serial_number: str | None) -> str | None:
    """The serial port of the dongle with this chip ID or USB serial number, or None when not plugged in."""
    if serial_number is None:
        return None
    for port in candidate_ports():
        if port.serial_number == serial_number:
            return port.device
    for chip_id, device in _dongle_entries():
        if chip_id == serial_number:
            return device
    return None


def serial_numbers() -> list[str]:
    """The chip IDs (or USB serial numbers) of the plugged-in airhand dongles."""
    return sorted(ident for ident, _ in _dongle_entries())


def _only_dongle() -> str:
    found = serial_numbers()
    if not found:
        raise DongleLost("No airhand dongle is plugged in")
    if len(found) > 1:
        raise ValueError(f"Several airhand dongles are plugged in ({', '.join(found)}); give the serial number of one")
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
    if reason == "not secure":
        return HostUnavailable(
            "The host connected but did not encrypt the link: forget the dongle on the host and pair it again", reason
        )
    if reason.startswith("unsupported"):
        return Unsupported(f"The dongle refused '{command}': {reason}", reason)
    return Refused(f"The dongle refused '{command}': {reason}", reason)


def _checked_identity(reply: tuple[str, str] | None, port: str, series: str | None) -> str:
    words = reply[1].split() if reply and reply[0] == "ok" else []
    running = words[1].rsplit(".", 1)[0] if len(words) > 1 else ""
    if len(words) < 2 or words[0] != FIRMWARE:
        raise WrongFirmware(
            f"The dongle on {port} does not run {FIRMWARE} firmware (it answered {reply!r} to 'version'). "
            f"Flash it: airhand update --port {port}"
        )
    if series not in (None, running):
        raise WrongFirmware(
            f"The dongle on {port} runs {' '.join(words)}; this client needs {FIRMWARE_SERIES}.x. Run 'airhand update'."
        )
    return " ".join(words)
