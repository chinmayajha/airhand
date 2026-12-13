"""A fake dongle on a pseudo-terminal, for testing code that uses :class:`airhand.Dongle` without hardware.

POSIX only. Pass ``port=fake.port`` to ``Dongle``, or look the fake up by ``fake.serial_number``.
"""

from __future__ import annotations

import json
import os
import select
import threading
import time
from collections.abc import Callable, Iterable

from airhand._dongle import FIRMWARE, KEYS, MEDIA, MODIFIERS
from airhand._frame import CHAN_A2DP_RX, CHAN_HFP_RX, CHAN_HFP_TX, StreamDemux, encode_frame

REPORT_VERBS = frozenset({"tap", "hold", "move", "swipe", "wheel", "text", "key", "media", "pointer"})
TYPABLE = frozenset({chr(c) for c in range(32, 127)} | {"\n", "\t"})


class FakeDongle:
    """Answers the serial protocol (ASCII lines + binary audio frames) and records commands and TX audio."""

    def __init__(
        self,
        *,
        serial_number: str = "FAKE0001",
        host_connected: bool = True,
        unencrypted_replies: int = 0,
        swallow: Iterable[str] = (),
        lose: Iterable[str] = (),
        silent_after: int | None = None,
        echo: bool = False,
        firmware: str = f"{FIRMWARE} 0.2.5",
        mode: str = "pointer",
        hosts: Iterable[tuple[str, str]] = (),
        a2dp_state: str = "connected",
        a2dp_rate: int = 44100,
        hfp_state: str = "connected",
        hfp_rate: int = 16000,
        drop_sticks: bool = False,
        guard_restarts: bool = True,
        reconnects: bool = True,
        restart_s: float = 0.2,
        guard_after_s: float = 0.05,
        boot_noise: bool = False,
        bt_start_s: float = 0.5,
    ) -> None:
        self.serial_number = serial_number
        self.host_connected = host_connected
        self.unencrypted_replies = unencrypted_replies
        self.swallow = set(swallow)
        self.lose = set(lose)
        self.silent_after = silent_after
        self.echo = echo
        self.firmware = firmware
        self.mode = mode
        self.hosts = list(hosts)
        self.chosen: str | None = None
        self.a2dp_state = a2dp_state
        self.a2dp_rate = a2dp_rate
        self.hfp_state = hfp_state
        self.hfp_rate = hfp_rate
        self.rx_source = "off"
        self.rx_drops = 0
        self.tx_drops = 0
        self.call_state = "idle"
        self.opens_voice_channel = True
        self.drop_sticks = drop_sticks
        self.guard_restarts = guard_restarts
        self.reconnects = reconnects
        self.restart_s = restart_s
        self.guard_after_s = guard_after_s
        self.boot_noise = boot_noise
        self.bt_start_s = bt_start_s
        self.boot = "power"
        self.bt = "on"
        self._started = time.monotonic()
        self._stuck_on: str | None = None
        self._gave_up = False
        self._down = threading.Event()
        self.tx_audio = bytearray()
        self.commands: list[tuple[str, ...]] = []
        self._replies: dict[str, str] = {}
        self._rx_enabled = threading.Event()
        self._write_lock = threading.Lock()
        self._timers: list[threading.Timer] = []
        # The slave stays open so that the master can read while no client holds the port.
        self._master, self._slave = os.openpty()
        self.port = os.ttyname(self._slave)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def plugged(self) -> bool:
        return not self._stop.is_set()

    def typed(self) -> str:
        return "".join(json.loads(words[1]) for words in self.commands if words[0] == "text")

    def wait_rx_enabled(self, timeout: float = 2.0) -> bool:
        return self._rx_enabled.wait(timeout)

    def inject_audio(self, pcm: bytes, *, sample_rate: int = 16000, channels: int = 1, source: str = "hfp") -> None:
        """Sends audio frames to the client as if from the phone: PCM for ``hfp``, an SBC stream for ``a2dp``."""
        chan = CHAN_A2DP_RX if source == "a2dp" else CHAN_HFP_RX
        for offset in range(0, len(pcm), 512):
            frame = encode_frame(chan, sample_rate, channels, pcm[offset : offset + 512])
            self._write(frame)

    def say_event(self, event: str) -> None:
        """Sends an event line, as the board does for a sound link change or lost audio (``a2dp=streaming``)."""
        self._write(f"evt {event}\n".encode())

    def unplug(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        for timer in self._timers:
            timer.cancel()
        self._thread.join()
        with self._write_lock:
            os.close(self._master)
        os.close(self._slave)

    def __enter__(self) -> FakeDongle:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.unplug()

    def _write(self, data: bytes) -> None:
        with self._write_lock:
            if not self._stop.is_set():
                os.write(self._master, data)

    def _serve(self) -> None:
        demux = StreamDemux(on_line=self._answer, on_frame=self._on_frame, channels=frozenset({CHAN_HFP_TX}))
        idle_reads = 0
        while not self._stop.is_set():
            if select.select([self._master], [], [], 0.02)[0]:
                idle_reads = 0
                chunk = os.read(self._master, 4096)
                if chunk:
                    demux.feed(chunk)
                continue
            idle_reads += 1
            # As the firmware: a frame that stops in the middle is dropped after five reads of 20 ms with no byte.
            if idle_reads >= 5:
                idle_reads = 0
                demux.flush()

    def _on_frame(self, _chan: int, _sample_rate: int, _channels: int, payload: bytes) -> None:
        self.tx_audio.extend(payload)

    def _answer(self, line: str) -> None:
        if self.echo:
            self._write((line + "\n").encode("utf-8"))
        parts = line.split(" ", 2)
        if len(parts) < 2:
            return
        request_id, command, *rest = parts
        if self._down.is_set():
            return
        if command in self.lose:
            self.lose.discard(command)
            return
        words = _parse_words(command, rest)
        if command not in {"version", "result", "mode"}:
            self.commands.append(words)
        if self.silent_after is not None and len(self.commands) > self.silent_after:
            return
        reply = self._replies.get(words[1], "err unknown id") if command == "result" else self._reply(words)
        self._replies[request_id] = reply
        if command in self.swallow:
            self.swallow.discard(command)
            return
        self._write(f"{request_id} {reply}\n".encode())

    def _reply(self, words: tuple[str, ...]) -> str:
        command = words[0]
        handlers = {
            "version": lambda w: f"ok {self.firmware} id={self.serial_number}",
            "mode": self._mode_reply,
            "status": lambda w: self._status_reply(),
            "hosts": self._host_reply,
            "host": self._host_reply,
            "use": self._host_reply,
            "audio": lambda w: self._audio_reply(w[1:]),
            "call": lambda w: self._call_reply(w[1:]),
            "reset": lambda w: self._reset_reply(),
        }
        handler = handlers.get(command)
        if handler is not None:
            return handler(words)
        return self._report_reply(words) if command in REPORT_VERBS else "ok"

    def _call_reply(self, args: tuple[str, ...]) -> str:
        if self.hfp_state == "idle":
            return "err not connected"
        after = {"dial": "outgoing", "answer": "active", "end": "idle"}
        self.call_state = after.get(args[0], self.call_state)
        return "ok"

    def _status_reply(self) -> str:
        sec = 2 if self.host_connected and not self.unencrypted_replies else 0
        uptime = int(time.monotonic() - self._started)
        conn = "yes" if self.host_connected else "no"
        return f"ok conn={conn} sec={sec} uptime_s={uptime} boot={self.boot} bt={self.bt}"

    def _reset_reply(self) -> str:
        self.rx_source = "off"
        self._rx_enabled.clear()
        return "ok"

    def _mode_reply(self, words: tuple[str, ...]) -> str:
        if len(words) == 2 and words[1] in ("touch", "pointer"):
            self.mode = words[1]
            return "ok"
        return f"ok {self.mode}" if len(words) == 1 else "err bad args"

    def _report_reply(self, words: tuple[str, ...]) -> str:
        if not self.host_connected:
            return "err not connected"
        if self.unencrypted_replies > 0:
            self.unencrypted_replies -= 1
            return "err not secure"
        command = words[0]
        if command == "text" and not set(json.loads(words[1])) <= TYPABLE:
            return "err unsupported char"
        if command == "key" and not _known_combo(words[1]):
            return "err unsupported key"
        if command == "media" and words[1] not in MEDIA:
            return "err unsupported media"
        return "ok"

    def _audio_reply(self, args: tuple[str, ...]) -> str:
        if not args:
            return "err bad args"
        sub, rest = args[0], args[1:]
        if sub == "status" and not rest:
            peer = self.chosen or (self.hosts[0][0] if self.hosts else "none")
            if self.a2dp_state == "idle" and self.hfp_state == "idle":
                peer = "none"
            return (
                f"ok a2dp={self.a2dp_state} a2dp_rate={self.a2dp_rate} a2dp_ch=2 "
                f"hfp={self.hfp_state} hfp_rate={self.hfp_rate} rx={self.rx_source} "
                f"tx_ms=0 rx_drop={self.rx_drops} tx_drop={self.tx_drops} peer={peer} call={self.call_state}"
            )
        routes = {"rx": self._audio_rx_reply, "sco": self._audio_sco_reply, "tx": self._audio_tx_reply}
        handler = routes.get(sub)
        return handler(rest) if handler is not None else "err bad args"

    def _audio_tx_reply(self, args: tuple[str, ...]) -> str:
        if args != ("clear",):
            return "err bad args"
        self.tx_audio.clear()
        return "ok"

    def _audio_rx_reply(self, args: tuple[str, ...]) -> str:
        if len(args) != 1 or args[0] not in ("off", "auto", "a2dp", "hfp"):
            return "err bad args"
        self.rx_source = args[0]
        if self.rx_source == "off":
            self._rx_enabled.clear()
        else:
            self._rx_enabled.set()
        return "ok"

    def _audio_sco_reply(self, args: tuple[str, ...]) -> str:
        if len(args) != 1 or args[0] not in ("on", "off"):
            return "err bad args"
        if self.hfp_state == "idle":
            return "err not connected"
        if self.opens_voice_channel:
            self.hfp_state = "audio" if args[0] == "on" else "connected"
        return "ok"

    def _host_reply(self, words: tuple[str, ...]) -> str:
        addresses = [address for address, _ in self.hosts]
        if words[0] == "use":
            return self._use_reply(words[1], addresses)
        if words[0] == "host":
            address, name = self.hosts[int(words[1])]
            return f"ok addr={address} name={name}"
        connected = self._connected_host(addresses)
        count = len(self.hosts) if self.bt == "on" else 0
        return f"ok count={count} use={self.chosen or 'any'} conn={connected or 'none'}"

    def _connected_host(self, addresses: list[str]) -> str | None:
        if not self.host_connected:
            return None
        return self._stuck_on or self.chosen or (addresses[0] if addresses else None)

    def _use_reply(self, arg: str, addresses: list[str]) -> str:
        if arg not in ("any", "new") and arg.upper() not in addresses:
            return "err unknown host"
        if self._gave_up and arg != "any":
            return "err stuck"
        leaving = self._connected_host(addresses)
        self.chosen = None if arg in ("any", "new") else arg.upper()
        # "use any" keeps the connected host; "use new" drops it as a switch does.
        if self.drop_sticks and arg != "any" and leaving not in (None, self.chosen):
            self._stuck_on = leaving
            self._later(self.guard_after_s, self._guard)
        return "ok"

    def _guard(self) -> None:
        self.say_event(f"stuck restart={'yes' if self.guard_restarts else 'no'}")
        if not self.guard_restarts:
            self._gave_up = True
            return
        self._down.set()
        if self.boot_noise:
            # Boot ROM bytes at the wrong baud rate that look like the header of a 1024-byte call audio frame.
            self._write(bytes((0xFF, 0xFE, 2, 1, 0x00, 0x04)))
        self._later(self.restart_s, self._start_after_guard)

    def _later(self, delay_s: float, action: Callable[[], None]) -> None:
        timer = threading.Timer(delay_s, action)
        self._timers.append(timer)
        timer.start()

    def _start_after_guard(self) -> None:
        self.boot = "guard"
        self.bt = "starting"
        self._started = time.monotonic()
        self._stuck_on = None
        self.host_connected = False
        self.mode = "pointer"
        self._reset_reply()
        self._down.clear()
        self._later(self.bt_start_s, self._bluetooth_up)

    def _bluetooth_up(self) -> None:
        self.bt = "on"
        self.host_connected = self.reconnects


def _parse_words(command: str, rest: list[str]) -> tuple[str, ...]:
    if not rest:
        return (command,)
    return (command, rest[0]) if command == "text" else (command, *rest[0].split())


def _known_combo(combo: str) -> bool:
    *modifiers, key = combo.lower().split("+")
    return set(modifiers) <= MODIFIERS and (key in KEYS | MODIFIERS or (len(key) == 1 and key in TYPABLE))
