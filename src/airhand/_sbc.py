"""Decodes the SBC frames of a Bluetooth media stream (A2DP) to 16-bit PCM."""

from __future__ import annotations

import math

import numpy as np

from airhand._frame import AudioClip

SYNC = 0x9C
SUBBANDS = 8
RATES = (16000, 32000, 44100, 48000)
MONO, DUAL, STEREO, JOINT = range(4)
HEADER_LEN = 4
MAX_BITS = 16
HISTORY = 9

_LOUDNESS_OFFSET = (
    (-2, 0, 0, 0, 0, 0, 0, 1),
    (-3, 0, 0, 0, 0, 0, 1, 2),
    (-4, 0, 0, 0, 0, 0, 1, 2),
    (-4, 0, 0, 0, 0, 0, 1, 2),
)
_HALF_WINDOW = (
    0.0, 1.56575398e-04, 3.43256425e-04, 5.54620202e-04, 8.23919506e-04, 1.13992507e-03, 1.47640169e-03,
    1.78371725e-03, 2.01182542e-03, 2.10371989e-03, 1.99454554e-03, 1.61656283e-03, 9.02154502e-04,
    -1.78805361e-04, -1.64973098e-03, -3.49717454e-03, 5.65949473e-03, 8.02941163e-03, 1.04584443e-02,
    1.27472335e-02, 1.46525263e-02, 1.59045603e-02, 1.62208471e-02, 1.53184106e-02, 1.29371806e-02,
    8.85757540e-03, 2.92408442e-03, -4.91578024e-03, -1.46404076e-02, -2.61098752e-02, -3.90751381e-02,
    -5.31873032e-02, 6.79989431e-02, 8.29847578e-02, 9.75753918e-02, 1.11196689e-01, 1.23264548e-01,
    1.33264415e-01, 1.40753505e-01, 1.45389847e-01, 1.46955068e-01,
)  # fmt: skip


def _window() -> np.ndarray:
    full = list(_HALF_WINDOW)
    for i in range(41, 80):
        mirrored = _HALF_WINDOW[80 - i]
        full.append(-mirrored if i % 16 == 0 else mirrored)
    return np.array(full).reshape(5, 16) * -SUBBANDS


_WINDOW = _window()
_MATRIX = np.array(
    [[math.cos((i + 0.5) * (k + SUBBANDS / 2) * math.pi / SUBBANDS) for i in range(SUBBANDS)] for k in range(16)]
)
_NIBBLE = np.array([8, 4, 2, 1])
_CRC_START = 0x0F
_CRC_TABLE = tuple(
    (lambda v: [v := ((v << 1) ^ 0x1D) & 0xFF if v & 0x80 else (v << 1) & 0xFF for _ in range(8)][-1])(i)
    for i in range(256)
)


def _crc_ok(frame: bytes, mode: int, channels: int) -> bool:
    """The frame's checksum covers its settings, its join flags and its scale factors: whole bytes at 8 subbands."""
    covered = SUBBANDS * channels // 2 + (1 if mode == JOINT else 0)
    crc = _CRC_START
    for byte in frame[1:3] + frame[HEADER_LEN : HEADER_LEN + covered]:
        crc = _CRC_TABLE[crc ^ byte]
    return crc == frame[3]


def _bitneed(scale: list[int], rate_code: int, snr: bool) -> list[int]:
    if snr:
        return list(scale)
    need = []
    for sb, factor in enumerate(scale):
        loudness = factor - _LOUDNESS_OFFSET[rate_code][sb]
        need.append(-5 if factor == 0 else loudness // 2 if loudness > 0 else loudness)
    return need


def _bitslice(need: list[int], bitpool: int) -> tuple[int, int]:
    """The lowest level at which every subband above it gets bits, and how many bits that uses."""
    bitslice = max(need) + 1
    count = sliced = 0
    while count + sliced < bitpool:
        bitslice -= 1
        count += sliced
        sliced = sum(2 if n == bitslice + 1 else 1 if bitslice + 1 < n < bitslice + 16 else 0 for n in need)
    if count + sliced == bitpool:
        return bitslice - 1, count + sliced
    return bitslice, count


def _allocate(need: list[int], bitpool: int, order: list[int]) -> list[int]:
    """The bit allocation of the SBC specification; ``order`` is the sequence in which spare bits are handed out."""
    bitslice, count = _bitslice(need, bitpool)
    bits = [0 if n < bitslice + 2 else min(n - bitslice, MAX_BITS) for n in need]
    for i in order:
        if count >= bitpool:
            break
        if 2 <= bits[i] < MAX_BITS:
            bits[i] += 1
            count += 1
        elif need[i] == bitslice + 1 and bitpool > count + 1:
            bits[i] = 2
            count += 2
    for i in [i for i in order if bits[i] < MAX_BITS][: max(bitpool - count, 0)]:
        bits[i] += 1
    return bits


def _bits(mode: int, rate_code: int, snr: bool, bitpool: int, scale: np.ndarray) -> list[list[int]]:
    needs = [_bitneed(row, rate_code, snr) for row in scale.tolist()]
    if mode in (MONO, DUAL):
        return [_allocate(need, bitpool, list(range(SUBBANDS))) for need in needs]
    flat = _allocate(needs[0] + needs[1], bitpool, [ch * SUBBANDS + sb for sb in range(SUBBANDS) for ch in (0, 1)])
    return [flat[:SUBBANDS], flat[SUBBANDS:]]


def _frame_length(mode: int, blocks: int, channels: int, bitpool: int) -> int:
    scale_bits = 4 * SUBBANDS * channels
    if mode in (MONO, DUAL):
        audio_bits = blocks * channels * bitpool
    else:
        audio_bits = blocks * bitpool + (SUBBANDS if mode == JOINT else 0)
    return HEADER_LEN + (scale_bits + audio_bits + 7) // 8


def _subband_samples(frame: bytes, mode: int, blocks: int, channels: int, rate_code: int, snr: bool) -> np.ndarray:
    stream = np.unpackbits(np.frombuffer(frame, dtype=np.uint8, offset=HEADER_LEN))
    at = 0
    joined = []
    if mode == JOINT:
        joined = [sb for sb in range(SUBBANDS - 1) if stream[sb]]
        at = SUBBANDS
    scale = stream[at : at + 4 * channels * SUBBANDS].reshape(channels, SUBBANDS, 4) @ _NIBBLE
    at += 4 * channels * SUBBANDS
    bits = _bits(mode, rate_code, snr, frame[2], scale)
    width = sum(map(sum, bits))
    audio = stream[at : at + blocks * width].reshape(blocks, width).astype(np.int64)
    samples = np.zeros((blocks, channels, SUBBANDS))
    column = 0
    for ch in range(channels):
        for sb in range(SUBBANDS):
            n = bits[ch][sb]
            if not n:
                continue
            raw = audio[:, column : column + n] @ (1 << np.arange(n - 1, -1, -1))
            column += n
            full = float(1 << (int(scale[ch][sb]) + 1))
            samples[:, ch, sb] = (raw * 2 + 1) * full / ((1 << n) - 1) - full
    for sb in joined:
        left, right = samples[:, 0, sb].copy(), samples[:, 1, sb].copy()
        samples[:, 0, sb], samples[:, 1, sb] = left + right, left - right
    return samples


class SbcDecoder:
    """Takes the bytes of an SBC stream in any split and returns the PCM of each complete frame."""

    def __init__(self) -> None:
        self._pending = bytearray()
        self._history: dict[int, np.ndarray] = {}
        self._shape: tuple[int, int] | None = None

    def feed(self, data: bytes) -> list[AudioClip]:
        """Decodes what ``data`` completes; a change of rate or channel count starts a new clip."""
        self._pending.extend(data)
        clips: list[AudioClip] = []
        run: list[np.ndarray] = []
        at = 0
        while (header := self._header(at)) is not None:
            if header is False:
                at += 1
                continue
            length, rate, mode, blocks, channels, rate_code, snr = header
            if at + length > len(self._pending):
                break
            frame = bytes(self._pending[at : at + length])
            if not _crc_ok(frame, mode, channels):
                at += 1
                continue
            if self._shape not in (None, (rate, channels)):
                # The filter history of the old stream must not start the new one, also across calls.
                if run:
                    clips.append(self._synthesize(run, *self._shape))
                    run = []
                self._history.clear()
            self._shape = (rate, channels)
            run.append(_subband_samples(frame, mode, blocks, channels, rate_code, snr))
            at += length
        del self._pending[:at]
        if run and self._shape:
            clips.append(self._synthesize(run, *self._shape))
        return clips

    def _header(self, at: int) -> tuple[int, int, int, int, int, int, bool] | bool | None:
        """The frame header at ``at``; False for a byte that starts no frame, None when more bytes are needed."""
        if at + HEADER_LEN > len(self._pending):
            return None
        sync, config, bitpool = self._pending[at], self._pending[at + 1], self._pending[at + 2]
        if sync != SYNC or not config & 1 or bitpool < 2:
            return False
        mode = (config >> 2) & 3
        blocks = ((config >> 4) & 3) * 4 + 4
        channels = 1 if mode == MONO else 2
        if mode in (MONO, DUAL) and bitpool > MAX_BITS * SUBBANDS:
            return False
        length = _frame_length(mode, blocks, channels, bitpool)
        return length, RATES[config >> 6], mode, blocks, channels, config >> 6, bool(config & 2)

    def _synthesize(self, run: list[np.ndarray], rate: int, channels: int) -> AudioClip:
        samples = np.concatenate(run)
        count = len(samples)
        out = np.empty((count * SUBBANDS, channels))
        for ch in range(channels):
            matrixed = samples[:, ch, :] @ _MATRIX.T
            rows = np.concatenate([self._history.get(ch, np.zeros((HISTORY, 16))), matrixed])
            pcm = np.zeros((count, SUBBANDS))
            for i in range(5):
                newer = HISTORY - 2 * i
                pcm += rows[newer : newer + count, :SUBBANDS] * _WINDOW[i, :SUBBANDS]
                pcm += rows[newer - 1 : newer - 1 + count, SUBBANDS:] * _WINDOW[i, SUBBANDS:]
            self._history[ch] = rows[-HISTORY:]
            out[:, ch] = pcm.reshape(-1)
        pcm16 = np.clip(np.rint(out), -32768, 32767).astype("<i2")
        return AudioClip(pcm16.tobytes(), sample_rate=rate, channels=channels)
