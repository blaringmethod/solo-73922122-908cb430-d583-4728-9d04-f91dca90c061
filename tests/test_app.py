"""End-to-end tests for the choir accompaniment service."""

from __future__ import annotations

import io
import socket
import threading
import time
import wave

import httpx
import numpy as np
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.main import create_app

RATE = 8000


# ---------------- helpers ----------------

def wav_bytes(samples, rate=RATE) -> bytes:
    """Mono 16-bit PCM WAV."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.asarray(samples, dtype="<i2").tobytes())
    return buf.getvalue()


def stereo_wav_bytes(samples, rate=RATE) -> bytes:
    buf = io.BytesIO()
    arr = np.asarray(samples, dtype="<i2")
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.repeat(arr, 2).tobytes())
    return buf.getvalue()


def u8_wav_bytes(samples, rate=RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(1)
        w.setframerate(rate)
        w.writeframes(bytes((int(s) + 128) & 0xFF for s in samples))
    return buf.getvalue()


def read_wav(data: bytes):
    """Return (framerate, int16 samples) parsed from a WAV byte string."""
    with wave.open(io.BytesIO(data), "rb") as w:
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        rate = w.getframerate()
        frames = w.getnframes()
        raw = w.readframes(frames)
    samples = np.frombuffer(raw, dtype="<i2").astype(np.int32)
    return rate, frames, samples


def upload_song(client, tracks: dict) -> httpx.Response:
    files = [("files", (f"{name}.wav", data, "audio/wav")) for name, data in tracks.items()]
    return client.post("/tracks", files=files)


def make_mix(client) -> str:
    r = client.post("/mixes")
    assert r.status_code == 201, r.text
    return r.json()["mix_id"]


def get_segment(client, mix_id, mute, start, count) -> httpx.Response:
    return client.get(
        f"/mixes/{mix_id}/segment",
        params={"mute": mute, "start": start, "count": count},
    )


@pytest.fixture()
def client(tmp_path):
    return TestClient(create_app(tmp_path / "data"))


@pytest.fixture()
def song_client(client):
    tracks = {
        "soprano": wav_bytes([1000] * 100),
        "alto": wav_bytes([2000] * 60),      # shorter -> tail padded with silence
        "bass": wav_bytes([-500] * 100),
    }
    r = upload_song(client, tracks)
    assert r.status_code == 201, r.text
    return client


# ---------------- basic upload & segment download ----------------

def test_upload_and_list(song_client):
    info = song_client.get("/tracks").json()
    assert info["sample_rate"] == RATE
    assert info["parts"]["soprano"]["frames"] == 100
    assert info["parts"]["alto"]["frames"] == 60
    assert info["parts"]["alto"]["version"] == 1


def test_segment_sum_and_silence_padding(song_client):
    mix = make_mix(song_client)
    r = get_segment(song_client, mix, "soprano", 0, 100)
    assert r.status_code == 200
    assert r.headers["Content-Type"] == "audio/wav"
    assert int(r.headers["Content-Length"]) == 44 + 2 * 100
    assert "attachment" in r.headers["Content-Disposition"]
    rate, frames, samples = read_wav(r.content)
    assert rate == RATE and frames == 100
    # alto+bass for the first 60 samples, then bass alone (alto ran out)
    assert samples[:60].tolist() == [2000 - 500] * 60
    assert samples[60:].tolist() == [-500] * 40


def test_segment_middle_and_mute_other_part(song_client):
    mix = make_mix(song_client)
    r = get_segment(song_client, mix, "alto", 40, 40)
    _, frames, samples = read_wav(r.content)
    assert frames == 40
    assert samples.tolist() == [1000 - 500] * 40  # soprano + bass


def test_clipping_happens_after_summation(client):
    # positive overflow: 30000 + 10000 = 40000 -> clipped to int16 max
    upload_song(client, {
        "a": wav_bytes([30000] * 10),
        "b": wav_bytes([10000] * 10),
        "c": wav_bytes([5] * 10),
    })
    mix = make_mix(client)
    _, _, pos = read_wav(get_segment(client, mix, "c", 0, 10).content)
    assert pos.tolist() == [32767] * 10
    _, _, in_range = read_wav(get_segment(client, mix, "b", 0, 10).content)
    assert in_range.tolist() == [30005] * 10

    # negative overflow: -30000 + -10000 = -40000 -> clipped to int16 min
    upload_song(client, {
        "a": wav_bytes([-30000] * 10),
        "b": wav_bytes([-10000] * 10),
        "c": wav_bytes([5] * 10),
    })
    mix = make_mix(client)
    _, _, neg = read_wav(get_segment(client, mix, "c", 0, 10).content)
    assert neg.tolist() == [-32768] * 10


def test_count_clamped_to_longest_track(song_client):
    mix = make_mix(song_client)
    r = get_segment(song_client, mix, "soprano", 90, 9999)
    _, frames, _ = read_wav(r.content)
    assert frames == 10  # clamped to max_frames - start


def test_long_track_middle_segment(client):
    """Seeking into the middle of a long song returns exactly those samples."""
    n = 3_000_001
    long_track = (np.arange(n) % 4000 - 2000).astype(np.int16)
    upload_song(client, {
        "long": wav_bytes(long_track),
        "short": wav_bytes([7] * 10),
    })
    mix = make_mix(client)
    start, count = 2_999_000, 1001
    r = get_segment(client, mix, "short", start, count)
    _, frames, samples = read_wav(r.content)
    assert frames == count
    np.testing.assert_array_equal(samples, long_track[start:start + count].astype(np.int32))


# ---------------- validation ----------------

def test_reject_bad_uploads(client):
    assert upload_song(client, {f"p{i}": wav_bytes([1] * 10) for i in range(9)}).status_code == 400  # too many
    assert upload_song(client, {"a": wav_bytes([1] * 10), "b": wav_bytes([1] * 10, rate=11025)}).status_code == 400  # rate mismatch
    assert upload_song(client, {"a": stereo_wav_bytes([1] * 10)}).status_code == 400   # stereo
    assert upload_song(client, {"a": u8_wav_bytes([1] * 10)}).status_code == 400       # 8-bit
    assert upload_song(client, {"a": b"not a wav at all"}).status_code == 400          # garbage
    dup = [("files", ("a.wav", wav_bytes([1] * 10), "audio/wav")),
           ("files", ("a.wav", wav_bytes([2] * 10), "audio/wav"))]
    assert client.post("/tracks", files=dup).status_code == 400                        # duplicate part
    assert client.get("/tracks").json()["parts"] == {}  # nothing committed


def test_segment_param_errors(song_client):
    mix = make_mix(song_client)
    assert get_segment(song_client, mix, "nosuch", 0, 10).status_code == 400
    assert get_segment(song_client, mix, "soprano", 100, 10).status_code == 416
    assert get_segment(song_client, mix, "soprano", -1, 10).status_code == 422
    assert get_segment(song_client, mix, "soprano", 0, 0).status_code == 422
    assert get_segment(song_client, "0" * 32, "soprano", 0, 10).status_code == 404


def test_mix_before_song(client):
    assert client.post("/mixes").status_code == 409
    assert client.put("/tracks/a", files={"file": ("a.wav", wav_bytes([1] * 10), "audio/wav")}).status_code == 409


def test_docs_available(song_client):
    assert song_client.get("/").status_code == 200  # redirect followed to /docs
    assert song_client.get("/docs").status_code == 200
    assert song_client.get("/openapi.json").status_code == 200


# ---------------- track replacement ----------------

def test_replacement_flow(song_client):
    mix_old = make_mix(song_client)

    # valid replacement takes effect for new mixes
    new_alto = wav_bytes([555] * 80)
    r = song_client.put("/tracks/alto", files={"file": ("alto.wav", new_alto, "audio/wav")})
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 2
    assert song_client.get("/tracks").json()["parts"]["alto"]["frames"] == 80

    mix_new = make_mix(song_client)

    # old mix keeps the old recording
    _, _, old = read_wav(get_segment(song_client, mix_old, "soprano", 0, 60).content)
    assert old.tolist() == [2000 - 500] * 60
    # new mix uses the replacement (and its own, longer length)
    _, _, new = read_wav(get_segment(song_client, mix_new, "soprano", 0, 80).content)
    assert new.tolist() == [555 - 500] * 80


def test_failed_replacement_keeps_original(song_client):
    bad_uploads = [
        stereo_wav_bytes([1] * 10),          # stereo
        u8_wav_bytes([1] * 10),              # 8-bit
        wav_bytes([1] * 10, rate=44100),     # wrong sample rate
        b"garbage",                          # not a wav
    ]
    for bad in bad_uploads:
        r = song_client.put("/tracks/alto", files={"file": ("alto.wav", bad, "audio/wav")})
        assert r.status_code == 400, r.text
    assert song_client.put("/tracks/nosuch", files={"file": ("x.wav", wav_bytes([1] * 10), "audio/wav")}).status_code == 404

    # original track still in use
    assert song_client.get("/tracks").json()["parts"]["alto"]["version"] == 1
    mix = make_mix(song_client)
    _, _, samples = read_wav(get_segment(song_client, mix, "soprano", 0, 60).content)
    assert samples.tolist() == [2000 - 500] * 60


def test_restart_keeps_issued_mixes(tmp_path):
    data = tmp_path / "data"
    c1 = TestClient(create_app(data))
    upload_song(c1, {"soprano": wav_bytes([1000] * 100), "alto": wav_bytes([2000] * 100)})
    mix1 = make_mix(c1)
    c1.put("/tracks/alto", files={"file": ("alto.wav", wav_bytes([9] * 100), "audio/wav")})
    mix2 = make_mix(c1)
    seg1 = get_segment(c1, mix1, "soprano", 10, 50).content
    seg2 = get_segment(c1, mix2, "soprano", 10, 50).content
    assert seg1 != seg2

    # "restart": brand-new app instance on the same data directory
    c2 = TestClient(create_app(data))
    assert get_segment(c2, mix1, "soprano", 10, 50).content == seg1
    assert get_segment(c2, mix2, "soprano", 10, 50).content == seg2
    assert c2.get("/tracks").json()["parts"]["alto"]["version"] == 2
    # new mixes after restart keep working and version counter continues
    c2.put("/tracks/alto", files={"file": ("alto.wav", wav_bytes([3] * 100), "audio/wav")})
    assert c2.get("/tracks").json()["parts"]["alto"]["version"] == 3


# ---------------- concurrency over a real HTTP server ----------------

class _Server(uvicorn.Server):
    def install_signal_handlers(self):
        pass


@pytest.fixture()
def live_server(tmp_path):
    app = create_app(tmp_path / "data")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = _Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
        yield client
    server.should_exit = True
    thread.join(timeout=10)


def test_concurrent_replacements_both_take_effect(live_server):
    c = live_server
    upload_song(c, {
        "p1": wav_bytes([100] * 5000),
        "p2": wav_bytes([200] * 5000),
        "p3": wav_bytes([300] * 5000),
        "p4": wav_bytes([400] * 5000),
    })
    mix0 = make_mix(c)
    expected_mix0 = [100 + 200 + 400] * 500  # mute p3

    rounds = 5
    errors = []

    def replace(part, base):
        try:
            for i in range(1, rounds + 1):
                r = c.put(f"/tracks/{part}",
                          files={"file": (f"{part}.wav", wav_bytes([base + i] * 5000), "audio/wav")})
                assert r.status_code == 200, r.text
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    # members keep downloading segments while the engineer replaces tracks
    downloads_ok = []

    def download():
        try:
            for _ in range(rounds * 2):
                r = get_segment(c, mix0, "p3", 100, 500)
                assert r.status_code == 200
                _, _, samples = read_wav(r.content)
                assert samples.tolist() == expected_mix0  # pinned to issuance
                downloads_ok.append(True)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=replace, args=("p1", 1000)),
        threading.Thread(target=replace, args=("p2", 2000)),
        threading.Thread(target=download),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert not errors, errors
    assert len(downloads_ok) == rounds * 2

    parts = c.get("/tracks").json()["parts"]
    assert parts["p1"]["version"] == 1 + rounds
    assert parts["p2"]["version"] == 1 + rounds
    assert parts["p3"]["version"] == 1

    # a mix issued afterwards contains both new recordings
    mix1 = make_mix(c)
    _, _, samples = read_wav(get_segment(c, mix1, "p3", 0, 500).content)
    assert samples.tolist() == [(1000 + rounds) + (2000 + rounds) + 400] * 500
