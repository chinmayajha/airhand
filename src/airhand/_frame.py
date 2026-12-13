"""UTF-8-disjoint binary audio framing and PCM/WAV helpers for airhand."""

from __future__ import annotations

import array
import io
import re
import struct
import sys
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

SYNC0 = 0xFF
SYNC1 = 0xFE
MAX_PAYLOAD = 1024
LINE_MAX = 256

CHAN_A2DP_RX = 4  # SBC frames as the phone sent them; 1 was decoded PCM up to firmware 0.2.1
CHAN_HFP_RX = 2
CHAN_HFP_TX = 3
VALID_CHANS = frozenset({CHAN_A2DP_RX, CHAN_HFP_RX, CHAN_HFP_TX})
PCM_CHANS = frozenset({CHAN_HFP_RX, CHAN_HFP_TX})

RATES = (8000, 16000, 22050, 24000, 32000, 44100, 48000)
_RATE_TO_CODE = {hz: i for i, hz in enumerate(RATES)}
_STEREO_BIT = 0x10
_META_BITS = 0x0F | _STEREO_BIT
_UTF8_LEADS = {
    **dict.fromkeys(range(0xC2, 0xE0), (1, 0x80, 0xBF)),
    0xE0: (2, 0xA0, 0xBF),
    **dict.fromkeys(range(0xE1, 0xED), (2, 0x80, 0xBF)),
    0xED: (2, 0x80, 0x9F),
    **dict.fromkeys(range(0xEE, 0xF0), (2, 0x80, 0xBF)),
    0xF0: (3, 0x90, 0xBF),
    **dict.fromkeys(range(0xF1, 0xF4), (3, 0x80, 0xBF)),
    0xF4: (3, 0x80, 0x8F),
}
_UTF8_LEAD_TABLE = tuple(_UTF8_LEADS.get(i) for i in range(256))
_RESYNC_LINE_RE = re.compile(rb"(?:evt [a-z]|(?<![0-9])[0-9]{1,10} [a-z]+(?: |$)).*")
_CRC_TABLE = tuple(
    (lambda v: [v := ((v << 1) ^ 0x07) & 0xFF if (v & 0x80) else (v << 1) & 0xFF for _ in range(8)][-1])(i)
    for i in range(256)
)


def crc8(data: bytes | bytearray | memoryview) -> int:
    """CRC-8/SMBUS (polynomial 0x07, init 0x00)."""
    crc = 0
    for b in data:
        crc = _CRC_TABLE[crc ^ b]
    return crc


def meta_byte(sample_rate: int, channels: int) -> int:
    """Encodes sample rate and channel count (1 or 2) into the 1-byte frame metadata."""
    if sample_rate not in _RATE_TO_CODE:
        raise ValueError(f"Unsupported sample rate {sample_rate}; expected one of {RATES}")
    if channels not in (1, 2):
        raise ValueError(f"Unsupported channel count {channels}; expected 1 or 2")
    return _RATE_TO_CODE[sample_rate] | (_STEREO_BIT if channels == 2 else 0)


def decode_meta(meta: int) -> tuple[int, int]:
    """Decodes the 1-byte frame metadata into ``(sample_rate, channels)``."""
    code = meta & 0x0F
    if code >= len(RATES):
        return 0, 0
    return RATES[code], 2 if (meta & _STEREO_BIT) else 1


def encode_frame(chan: int, sample_rate: int, channels: int, payload: bytes) -> bytes:
    """Encodes a binary audio frame: ``0xFF 0xFE chan meta len_lo len_hi payload crc8``."""
    if chan not in VALID_CHANS:
        raise ValueError(f"Unknown audio channel {chan}")
    if len(payload) > MAX_PAYLOAD:
        raise ValueError(f"Audio payload {len(payload)} exceeds {MAX_PAYLOAD} bytes")
    body = struct.pack("<BBH", chan, meta_byte(sample_rate, channels), len(payload)) + payload
    return bytes((SYNC0, SYNC1)) + body + bytes((crc8(body),))


class StreamDemux:
    """Splits one serial byte stream into UTF-8 control lines and ``0xFF 0xFE`` binary audio frames.

    Only frames on ``channels`` with a valid header reach ``on_frame``; PCM frames hold whole samples.
    """

    def __init__(
        self,
        on_line: Callable[[str], None],
        on_frame: Callable[[int, int, int, bytes], None],
        channels: frozenset[int] = VALID_CHANS,
    ) -> None:
        self._on_line = on_line
        self._on_frame = on_frame
        self._channels = channels
        self._state = 0  # 0=text, 1=sync1, 2=header, 3=payload
        self._line = bytearray()
        self._resync = False
        self._utf8_need = 0
        self._utf8_lo = 0x80
        self._utf8_hi = 0xBF
        self._frame = bytearray()
        self._want = 0

    def feed(self, data: bytes) -> None:
        for b in data:
            if self._step(b, replaying=False):
                self._replay_pending()

    def flush(self) -> None:
        while self._state in (2, 3):
            self._replay_pending()
        if self._state == 1:
            self._state = 0
            self._enter_resync()

    def _enter_resync(self) -> None:
        self._resync = True
        self._line.clear()
        self._utf8_need = 0

    def _replay_pending(self) -> None:
        pending = bytes(self._frame)
        pos = 0
        self._state = 0
        self._enter_resync()
        while pos < len(pending):
            b = pending[pos]
            pos += 1
            if self._step(b, replaying=pos < len(pending)):
                # _frame started after 0xFF 0xFE, so len(_frame) <= pos - 2 and pending strictly shrinks.
                pending = bytes(self._frame) + pending[pos:]
                pos = 0
                self._state = 0
                self._enter_resync()

    def _step(self, b: int, *, replaying: bool) -> bool:
        if self._state == 0:
            self._step_text(b, replaying=replaying)
            return False
        if self._state == 1:
            self._step_sync1(b, replaying=replaying)
            return False
        if self._state == 2:
            return self._step_header(b)
        return self._step_payload(b)

    def _step_text(self, b: int, *, replaying: bool) -> None:
        if self._utf8_need:
            if self._step_continuation(b):
                return
            self._enter_resync()
        if b == SYNC0:
            self._line.clear()
            self._utf8_need = 0
            self._state = 1
        elif b == 0x0A:
            self._emit_line(replaying=replaying)
        elif b != 0x0D:
            self._step_lead(b)

    def _step_continuation(self, b: int) -> bool:
        if not (self._utf8_lo <= b <= self._utf8_hi):
            return False
        self._append_line(b)
        self._utf8_need -= 1
        if self._utf8_need:
            self._utf8_lo, self._utf8_hi = 0x80, 0xBF
        return True

    def _step_lead(self, b: int) -> None:
        if 0x20 <= b <= 0x7E:
            self._append_line(b)
            return
        spec = _UTF8_LEAD_TABLE[b]
        if spec is None:
            self._enter_resync()
            return
        self._utf8_need, self._utf8_lo, self._utf8_hi = spec
        self._append_line(b)

    def _append_line(self, b: int) -> None:
        if len(self._line) == LINE_MAX:
            if not self._resync:
                return
            drop = 1
            while drop < len(self._line) and (self._line[drop] & 0xC0) == 0x80:
                drop += 1
            del self._line[:drop]
        self._line.append(b)

    def _emit_line(self, *, replaying: bool) -> None:
        raw = bytes(self._line)
        self._line.clear()
        if self._resync:
            match = _RESYNC_LINE_RE.search(raw)
            if match is None:
                return
            raw = match.group(0)
            if not replaying:
                self._resync = False
        self._on_line(raw.decode("utf-8", errors="replace").strip())

    def _step_sync1(self, b: int, *, replaying: bool) -> None:
        if b == SYNC1:
            self._frame.clear()
            self._state = 2
        elif b != SYNC0:
            self._state = 0
            self._enter_resync()
            self._step_text(b, replaying=replaying)

    def _step_header(self, b: int) -> bool:
        self._frame.append(b)
        if len(self._frame) < 4:
            return False
        chan, meta, length = struct.unpack("<BBH", self._frame)
        if not self._valid_header(chan, meta, length):
            return True
        self._want = 4 + length
        self._state = 3
        return False

    def _valid_header(self, chan: int, meta: int, length: int) -> bool:
        rate, channels = decode_meta(meta)
        if chan not in self._channels or meta & ~_META_BITS or not rate or length > MAX_PAYLOAD:
            return False
        return chan not in PCM_CHANS or length % (2 * channels) == 0

    def _step_payload(self, b: int) -> bool:
        self._frame.append(b)
        if len(self._frame) <= self._want:
            return False
        if crc8(memoryview(self._frame)[:-1]) == b:
            rate, channels = decode_meta(self._frame[1])
            self._state = 0
            self._resync = False
            self._on_frame(self._frame[0], rate, channels, bytes(self._frame[4:-1]))
            return False
        return True


@dataclass(frozen=True)
class LinkEvent:
    """A change of the host's ``media`` or ``call`` sound link, at a ``time.monotonic`` moment."""

    link: str
    state: str
    at: float


@dataclass(frozen=True)
class AudioClip:
    """Signed 16-bit little-endian PCM audio captured from or ready to send to the phone."""

    pcm: bytes
    sample_rate: int
    channels: int = 1
    dropped: int = 0
    channel: str = ""
    at: float = 0.0

    def __post_init__(self) -> None:
        if self.sample_rate <= 0:
            raise ValueError(f"sample_rate must be positive, got {self.sample_rate}")
        if self.channels not in (1, 2):
            raise ValueError(f"channels must be 1 or 2, got {self.channels}")
        frame_bytes = self.channels * 2
        if len(self.pcm) % frame_bytes != 0:
            raise ValueError(f"PCM byte length {len(self.pcm)} is not a multiple of {frame_bytes}")

    @property
    def duration_s(self) -> float:
        return len(self.pcm) / (self.sample_rate * self.channels * 2)

    def to_wav(self) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav:
            wav.setnchannels(self.channels)
            wav.setsampwidth(2)
            wav.setframerate(self.sample_rate)
            wav.writeframes(self.pcm)
        return buf.getvalue()

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.write_bytes(self.to_wav())
        return target

    @classmethod
    def from_wav(cls, source: bytes | str | Path) -> AudioClip:
        raw = source if isinstance(source, bytes) else Path(source).read_bytes()
        with wave.open(io.BytesIO(raw), "rb") as wav:
            if wav.getsampwidth() != 2:
                raise ValueError(f"Only 16-bit PCM WAV is supported (got {wav.getsampwidth() * 8}-bit)")
            return cls(wav.readframes(wav.getnframes()), wav.getframerate(), wav.getnchannels())

    def resampled(self, sample_rate: int, channels: int = 1) -> AudioClip:
        """Converts channel layout and linearly resamples to ``sample_rate`` Hz."""
        if channels not in (1, 2):
            raise ValueError(f"channels must be 1 or 2, got {channels}")
        if sample_rate == self.sample_rate and channels == self.channels:
            return self
        samples = _unpack_samples(self.pcm)
        if channels == self.channels:
            tracks = [samples[i::channels] for i in range(channels)]
        else:
            tracks = [_to_mono(samples, self.channels)] * channels
        tracks = [_resample_mono(track, self.sample_rate, sample_rate) for track in tracks]
        out = array.array("h", (sample for frame in zip(*tracks, strict=True) for sample in frame))
        return AudioClip(_pack_samples(out), sample_rate, channels)


def _unpack_samples(pcm: bytes) -> array.array:
    samples = array.array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def _pack_samples(samples: array.array) -> bytes:
    if sys.byteorder != "little":
        samples = array.array("h", samples)
        samples.byteswap()
    return samples.tobytes()


def _to_mono(samples: array.array, channels: int) -> array.array:
    if channels == 1:
        return samples
    return array.array("h", ((samples[i] + samples[i + 1]) // 2 for i in range(0, len(samples), 2)))


def _resample_mono(samples: array.array, src_rate: int, dst_rate: int) -> array.array:
    if not samples or src_rate == dst_rate:
        return samples
    out_len = max(1, round(len(samples) * dst_rate / src_rate))
    ratio = src_rate / dst_rate
    last = len(samples) - 1
    out = array.array("h")
    for i in range(out_len):
        pos = i * ratio
        idx = int(pos)
        if idx >= last:
            out.append(samples[last])
        else:
            frac = pos - idx
            out.append(int(samples[idx] + (samples[idx + 1] - samples[idx]) * frac))
    return out
