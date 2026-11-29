"""Persistent track/mix bookkeeping.

Layout under the data directory::

    state.json                  atomic snapshot of everything below
    tracks/<part>/<version>.wav immutable, versioned track files
    tmp/                        staging area for uploads

A *mix* (伴奏编号) snapshots the part -> versioned-file mapping at issuance
time.  Mixes and old track versions are never mutated or deleted, so an
issued mix keeps serving the exact same audio, even across restarts.

All state mutations are serialized through one lock and persisted with an
atomic replace, so concurrent valid track replacements (e.g. two different
parts at the same moment) both take effect, and any mix issued afterwards
contains the new recordings.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Tuple, Union

from .wavutil import WavInfo

MAX_PARTS = 8


class StoreError(Exception):
    """Domain error carrying an HTTP status code and a client message."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class ChoirStore:
    def __init__(self, data_dir: Union[str, Path]):
        self.data_dir = Path(data_dir)
        self.tracks_dir = self.data_dir / "tracks"
        self.tmp_dir = self.data_dir / "tmp"
        self.state_path = self.data_dir / "state.json"
        self._lock = threading.Lock()
        self.tracks_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._state = {"sample_rate": None, "parts": {}, "part_versions": {}, "mixes": {}}
        if self.state_path.exists():
            with self.state_path.open("r", encoding="utf-8") as f:
                loaded = json.load(f)
            for key in self._state:
                self._state[key] = loaded.get(key, self._state[key])

    # ---------------- persistence ----------------

    def _save_locked(self) -> None:
        """Atomically persist state.  Caller must hold the lock."""
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(self._state, f, indent=1)
        os.replace(tmp, self.state_path)

    # ---------------- tracks ----------------

    def _install_track_locked(self, part: str, tmp_path: Path, info: WavInfo) -> dict:
        """Move a validated upload into its immutable versioned location."""
        version = self._state["part_versions"].get(part, 0) + 1
        self._state["part_versions"][part] = version
        dest = self.tracks_dir / part / f"{version}.wav"
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp_path, dest)
        return {
            "version": version,
            "frames": info.nframes,
            "path": dest.relative_to(self.data_dir).as_posix(),
        }

    def replace_song(self, items: List[Tuple[str, Path, WavInfo]]) -> dict:
        """Install a whole new song.  items: (part, staged tmp file, info),
        all validated beforehand; on any earlier failure nothing changes."""
        with self._lock:
            parts = {}
            for part, tmp_path, info in items:
                parts[part] = self._install_track_locked(part, tmp_path, info)
            self._state["parts"] = parts
            self._state["sample_rate"] = items[0][2].framerate
            self._save_locked()
            return self._song_locked()

    def replace_track(self, part: str, tmp_path: Path, info: WavInfo) -> dict:
        """Swap in a replacement track.  Raises StoreError (original track
        untouched) when the replacement is not usable."""
        with self._lock:
            rate = self._state["sample_rate"]
            if rate is None:
                raise StoreError(409, "no song uploaded yet")
            if part not in self._state["parts"]:
                raise StoreError(404, f"unknown part {part!r}")
            if info.framerate != rate:
                raise StoreError(
                    400, f"sample rate {info.framerate} does not match song rate {rate}"
                )
            self._state["parts"][part] = self._install_track_locked(part, tmp_path, info)
            self._save_locked()
            return {"part": part, "sample_rate": rate, **self._state["parts"][part]}

    def _song_locked(self) -> dict:
        return {
            "sample_rate": self._state["sample_rate"],
            "parts": {name: dict(p) for name, p in self._state["parts"].items()},
        }

    def song(self) -> dict:
        with self._lock:
            return self._song_locked()

    # ---------------- mixes (accompaniment ids) ----------------

    @staticmethod
    def _public_mix(mix: dict) -> dict:
        return {
            "created_at": mix["created_at"],
            "sample_rate": mix["sample_rate"],
            "max_frames": mix["max_frames"],
            "parts": sorted(mix["parts"]),
        }

    def create_mix(self) -> dict:
        """Issue a new accompaniment id pinned to the current track versions."""
        with self._lock:
            if not self._state["parts"]:
                raise StoreError(409, "no tracks uploaded yet")
            mix_id = uuid.uuid4().hex
            parts = {
                name: {"path": p["path"], "frames": p["frames"]}
                for name, p in self._state["parts"].items()
            }
            mix = {
                "created_at": datetime.now(timezone.utc).isoformat(),
                "sample_rate": self._state["sample_rate"],
                "max_frames": max(p["frames"] for p in parts.values()),
                "parts": parts,
            }
            self._state["mixes"][mix_id] = mix
            self._save_locked()
            return {"mix_id": mix_id, **self._public_mix(mix)}

    def get_mix(self, mix_id: str):
        with self._lock:
            mix = self._state["mixes"].get(mix_id)
            if mix is None:
                return None
            return {"mix_id": mix_id, **self._public_mix(mix)}

    def mix_track_paths(self, mix_id: str, mute: str):
        """(absolute paths of unmuted tracks, sample rate, max_frames) for a mix."""
        with self._lock:
            mix = self._state["mixes"].get(mix_id)
            if mix is None:
                raise StoreError(404, f"unknown mix {mix_id!r}")
            if mute not in mix["parts"]:
                raise StoreError(
                    400, f"mix has no part {mute!r}; parts: {sorted(mix['parts'])}"
                )
            paths = [
                self.data_dir / p["path"]
                for name, p in mix["parts"].items()
                if name != mute
            ]
            return paths, mix["sample_rate"], mix["max_frames"]
