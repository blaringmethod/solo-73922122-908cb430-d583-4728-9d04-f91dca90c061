"""Generate four demo choir tracks (mono 16-bit PCM WAV, 44.1 kHz).

Each "part" is a distinct audible tone so the accompaniment is easy to
verify by ear; lengths differ to demonstrate silence padding.

Usage: python scripts/make_demo_wavs.py <output_dir>
"""

import sys
import wave
from pathlib import Path

import numpy as np

RATE = 44100

# (part, frequency Hz, length seconds, amplitude)
PARTS = [
    ("soprano", 880.0, 30.0, 9000),
    ("alto", 660.0, 25.0, 9000),   # shorter: tail is padded with silence
    ("tenor", 440.0, 30.0, 9000),
    ("bass", 220.0, 28.0, 9000),
]


def main(out_dir: str) -> None:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for name, freq, seconds, amp in PARTS:
        n = int(RATE * seconds)
        t = np.arange(n) / RATE
        samples = (amp * np.sin(2 * np.pi * freq * t)).astype("<i2")
        path = out / f"{name}.wav"
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(samples.tobytes())
        print(f"wrote {path} ({n} frames)")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "demo_wavs")
