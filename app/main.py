"""Choir practice accompaniment service.

Flow
----
1. The sound engineer uploads the song: up to 8 mono 16-bit PCM WAV files
   sharing one sample rate (``POST /tracks``).  Every recording starts at
   the beginning of the song; shorter tracks are treated as padded with
   silence and the accompaniment length is the longest track.
2. A choir member asks for an accompaniment id (``POST /mixes``).  The id
   is pinned to the track versions current at that moment.
3. The member downloads a standalone WAV segment
   (``GET /mixes/{id}/segment?mute=<part>&start=<n>&count=<n>``): all other
   parts are summed sample by sample and clipped only after summation.
4. The engineer may replace one track at any time (``PUT /tracks/{part}``).
   A failed replacement keeps the original; ids already issued keep serving
   the old recordings (even after a restart); ids issued afterwards contain
   the new recording.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import List, Union

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse

from .store import MAX_PARTS, ChoirStore, StoreError
from .wavutil import WavError, inspect_wav, iter_segment_wav

PART_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")


def create_app(data_dir: Union[str, Path]) -> FastAPI:
    store = ChoirStore(data_dir)
    app = FastAPI(
        title="Choir Practice Accompaniment",
        version="1.0.0",
        description=(
            "Upload up to 8 same-rate mono 16-bit PCM WAV tracks, issue "
            "accompaniment ids, and download solo-practice segments with one "
            "part muted. Track replacement never disturbs already-issued ids."
        ),
    )

    @app.exception_handler(StoreError)
    async def _store_error_handler(_request, exc: StoreError):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    def _save_upload(upload: UploadFile) -> Path:
        """Stream an upload to a staging file (constant memory)."""
        fd, name = tempfile.mkstemp(dir=store.tmp_dir, suffix=".wav")
        with os.fdopen(fd, "wb") as f:
            shutil.copyfileobj(upload.file, f, 256 * 1024)
        return Path(name)

    # ---------------- meta ----------------

    @app.get("/", include_in_schema=False)
    def index():
        return RedirectResponse("/docs")

    @app.get("/health", include_in_schema=False)
    def health():
        return {"status": "ok"}

    # ---------------- tracks ----------------

    @app.post("/tracks", status_code=201)
    def upload_song(files: List[UploadFile] = File(...)):
        """Upload the whole song: 1-8 mono 16-bit PCM WAVs, one sample rate.

        The filename stem becomes the part name (e.g. `soprano.wav` ->
        `soprano`).  Replaces the current song; previously issued
        accompaniment ids are unaffected.
        """
        if not 1 <= len(files) <= MAX_PARTS:
            raise HTTPException(400, f"need 1..{MAX_PARTS} files, got {len(files)}")
        temps: List[Path] = []
        try:
            items = []
            for uf in files:
                part = Path(uf.filename or "").stem.strip()
                if not PART_RE.fullmatch(part):
                    raise HTTPException(
                        400, f"filename {uf.filename!r} does not give a valid part name"
                    )
                if any(p == part for p, _, _ in items):
                    raise HTTPException(400, f"duplicate part {part!r}")
                tmp = _save_upload(uf)
                temps.append(tmp)
                try:
                    info = inspect_wav(tmp)
                except WavError as exc:
                    raise HTTPException(400, f"{uf.filename}: {exc}")
                items.append((part, tmp, info))
            rates = {info.framerate for _, _, info in items}
            if len(rates) != 1:
                raise HTTPException(400, f"sample rates differ: {sorted(rates)}")
            return store.replace_song(items)
        finally:
            for t in temps:  # already-moved files are silently skipped
                t.unlink(missing_ok=True)

    @app.get("/tracks")
    def list_tracks():
        """Current song: sample rate and per-part version/length."""
        return store.song()

    @app.put("/tracks/{part}")
    def replace_track(part: str, file: UploadFile = File(...)):
        """Replace one track (换轨).  If the file is invalid the original
        track stays in use.  Ids issued afterwards contain the new
        recording; ids issued before keep the old one."""
        if not PART_RE.fullmatch(part):
            raise HTTPException(400, f"bad part name {part!r}")
        tmp = _save_upload(file)
        try:
            try:
                info = inspect_wav(tmp)
            except WavError as exc:
                raise HTTPException(400, f"replacement rejected, original kept: {exc}")
            return store.replace_track(part, tmp, info)
        finally:
            tmp.unlink(missing_ok=True)

    # ---------------- mixes / segments ----------------

    @app.post("/mixes", status_code=201)
    def create_mix():
        """领伴奏编号: issue an accompaniment id pinned to the current tracks."""
        return store.create_mix()

    @app.get("/mixes/{mix_id}")
    def get_mix(mix_id: str):
        mix = store.get_mix(mix_id)
        if mix is None:
            raise HTTPException(404, f"unknown mix {mix_id!r}")
        return mix

    @app.get("/mixes/{mix_id}/segment")
    def download_segment(
        mix_id: str,
        mute: str = Query(..., description="part to leave out of the accompaniment"),
        start: int = Query(..., ge=0, description="index of the first sample"),
        count: int = Query(..., ge=1, description="number of samples"),
    ):
        """Download a standalone WAV: every part except `mute`, summed and
        clipped, for samples [start, start+count).  `count` is clamped to
        the accompaniment length (the longest track)."""
        paths, rate, max_frames = store.mix_track_paths(mix_id, mute)
        if start >= max_frames:
            raise HTTPException(
                416, f"start {start} is beyond the accompaniment length {max_frames}"
            )
        count = min(count, max_frames - start)
        filename = f"accompaniment-{mix_id[:8]}-mute-{mute}-{start}+{count}.wav"
        return StreamingResponse(
            iter_segment_wav(paths, start, count, rate),
            media_type="audio/wav",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(44 + 2 * count),
            },
        )

    return app
