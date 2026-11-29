"""WAV helpers: validation and memory-bounded segment summing.

All audio is 16-bit little-endian mono PCM.  Segment extraction reads only
the requested sample range from each track file (chunk by chunk), so memory
use is bounded by the chunk size, never by the song length.
"""

from __future__ import annotations

import struct
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence, Union

import numpy as np

# Frames per processing chunk.  Bounds memory to one int32 accumulator
# (256 KiB) plus at most one raw read buffer (128 KiB) per track.
CHUNK_FRAMES = 1 << 16

_INT16_MIN, _INT16_MAX = -32768, 32767


class WavError(ValueError):
    """Raised when a file is not an acceptable mono 16-bit PCM WAV."""


@dataclass(frozen=True)
class WavInfo:
    channels: int
    sampwidth: int
    framerate: int
    nframes: int


def inspect_wav(path: Union[str, Path]) -> WavInfo:
    """Read a WAV header and enforce mono / 16-bit PCM / non-empty."""
    try:
        with wave.open(str(path), "rb") as w:
            info = WavInfo(w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes())
    except (wave.Error, EOFError, OSError) as exc:
        raise WavError(f"not a readable PCM WAV file: {exc}") from exc
    if info.channels != 1:
        raise WavError(f"must be mono, got {info.channels} channel(s)")
    if info.sampwidth != 2:
        raise WavError(f"must be 16-bit PCM, got {info.sampwidth * 8}-bit")
    if info.framerate <= 0:
        raise WavError("invalid sample rate")
    if info.nframes <= 0:
        raise WavError("track contains no samples")
    return info


def wav_header_bytes(nframes: int, rate: int) -> bytes:
    """Canonical 44-byte PCM WAV header for 16-bit mono."""
    data_size = nframes * 2
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + data_size, b"WAVE",
        b"fmt ", 16, 1, 1, rate, rate * 2, 2, 16,
        b"data", data_size,
    )


def iter_segment_wav(
    paths: Sequence[Union[str, Path]],
    start: int,
    count: int,
    rate: int,
    chunk_frames: int = CHUNK_FRAMES,
) -> Iterator[bytes]:
    """Yield a complete WAV file (header + PCM) for one segment.

    Sums the given tracks sample by sample in int32 and clips to int16 only
    after summation.  Tracks shorter than the requested range contribute
    silence.  Only [start, start+count) of each file is ever read, in
    fixed-size chunks, so memory stays constant for any song length.
    """
    handles = []
    try:
        for p in paths:
            h = wave.open(str(p), "rb")
            h.setpos(min(start, h.getnframes()))
            handles.append(h)
        yield wav_header_bytes(count, rate)
        remaining = count
        while remaining > 0:
            n = min(chunk_frames, remaining)
            acc = np.zeros(n, dtype=np.int32)
            for h in handles:
                raw = h.readframes(n)
                if not raw:
                    continue  # this track has ended: silence
                m = len(raw) // 2
                acc[:m] += np.frombuffer(raw, dtype="<i2")
            yield np.clip(acc, _INT16_MIN, _INT16_MAX).astype("<i2").tobytes()
            remaining -= n
    finally:
        for h in handles:
            h.close()
