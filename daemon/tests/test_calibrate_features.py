"""D-580 tests: calibration setup - detect_song_features(return_metrics=True), the
SongAccumulator metrics collection, the calibrate_features harness (synthetic smoke
test with _feat_zaag from test_analysis.py), the manifest schema validator/label
conversion and the WAV format checker.

Synthetic PCM only - no audio device, no calibration archive, no real Spotify API (S-03).
"""

from __future__ import annotations

import json
import sys
import wave
from pathlib import Path

import numpy as np
import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent / "tools"
for p in (str(TOOLS_DIR),):
    if p not in sys.path:
        sys.path.insert(0, p)

from test_analysis import SR, _feat_zaag  # noqa: E402

import calibrate_features  # noqa: E402
import check_wav_format  # noqa: E402
import validate_manifest  # noqa: E402
from daemon.analysis import (  # noqa: E402
    FEATURE_FLAG_ZAAG,
    SongAccumulator,
    detect_song_features,
)

METRIC_KEYS = {
    "bpm", "pulse", "z_flat", "z_stat", "z_am", "z_wob", "z_sustain", "z_peak", "z_am_fast",
    # PLG-ANF-013: microwave metrics of the extracted feature-detector-microwave plugin
    "mw_wob", "mw_sustain", "mw_stat", "mw_peak", "mw_am_fast",
    "triplet_ac1", "triplet_ac3", "triplet_ratio", "triplet_scan_bpm",
    "bass_share", "offbeat_ratio", "wall_share", "wall_flat",
    "rb_bac_l", "rb_bac_half", "rb_x0", "rb_xhalf", "rb_xl", "rb_z0", "rb_zhalf",  # D-588
}


def _window_of(sig, offset_blocks=30):
    """One full RING_SEC window + its true onset envelope, as the accumulator builds it."""
    import librosa

    from daemon.analysis import HOP_LENGTH, RING_SEC

    start = offset_blocks * (SR // 10)
    ring = sig[start : start + int(RING_SEC * SR)]
    env = librosa.onset.onset_strength(y=ring, sr=SR, hop_length=HOP_LENGTH)
    return ring, np.asarray(env, dtype=np.float64)


# --- detect_song_features: default behavior unchanged, return_metrics adds the raw values ---


def test_d580_default_return_is_still_a_flag_list():
    ring, env = _window_of(_feat_zaag())
    res = detect_song_features(ring, env, SR)
    assert isinstance(res, list)
    assert FEATURE_FLAG_ZAAG in res


def test_d580_return_metrics_returns_flags_and_metric_dict():
    ring, env = _window_of(_feat_zaag())
    flags, metrics = detect_song_features(ring, env, SR, return_metrics=True)
    assert isinstance(flags, list) and FEATURE_FLAG_ZAAG in flags
    assert set(metrics.keys()) == METRIC_KEYS
    # all metric values must be JSON-serializable floats/None
    json.dumps(metrics)
    assert metrics["z_flat"] is not None and metrics["pulse"] is not None
    assert metrics["triplet_scan_bpm"] is None or 120.0 <= metrics["triplet_scan_bpm"] <= 190.0


# --- SongAccumulator: opt-in metrics collection, production default unchanged ---


def test_d580_accumulator_collects_metrics_only_when_opted_in():
    sig = _feat_zaag(dur=12.0)
    block = SR // 10
    acc = SongAccumulator(SR, collect_feature_metrics=True)
    for i, start in enumerate(range(0, sig.size, block)):
        acc.feed(sig[start : start + block], block_idx=i)
        metrics = acc.take_feature_metrics()
        for center, m in metrics.items():
            assert set(m.keys()) == METRIC_KEYS
            json.dumps(m)
    assert acc.take_feature_metrics() == {}  # drained
    # default accumulator: no metrics collected, take_feature_metrics stays empty
    acc2 = SongAccumulator(SR)
    for i, start in enumerate(range(0, sig.size, block)):
        acc2.feed(sig[start : start + block], block_idx=i)
        acc2.take_feature_flags()
    assert acc2.take_feature_metrics() == {}


# --- harness smoke test: synthetic zaag song through analyze_song ---


def _write_wav(path: Path, mono: np.ndarray, rate: int = SR, channels: int = 2, sampwidth: int = 2):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(sampwidth)
        w.setframerate(rate)
        stereo = np.repeat(mono, channels)
        w.writeframes((np.clip(stereo, -1.0, 1.0) * 32767).astype("<i2").tobytes())


def test_d580_harness_smoke_on_synthetic_zaag(tmp_path):
    sig = _feat_zaag(dur=12.0)
    wav = tmp_path / "synthetic_zaag.wav"
    _write_wav(wav, sig)
    result = calibrate_features.analyze_song(wav)
    assert result["file"] == "synthetic_zaag.wav"
    assert result["blocks"] == 120
    assert result["windows"], "no detection windows produced"
    for w in result["windows"]:
        assert isinstance(w["center_block"], int)
        assert isinstance(w["flags"], list)
        assert set(w["metrics"].keys()) == METRIC_KEYS
    json.dumps(result)  # whole per-song dump must be JSON-serializable
    mid = [w for w in result["windows"] if 20 <= w["center_block"] <= 60]
    assert mid and any(FEATURE_FLAG_ZAAG in w["flags"] for w in mid)


def test_d580_fetch_archive_uses_urlretrieve(tmp_path, monkeypatch):
    """The archive download must go through urllib.request.urlretrieve into workdir."""
    import tarfile

    src = tmp_path / "src"
    (src / "songs").mkdir(parents=True)
    (src / "feature_manifest.json").write_text('{"schema_version": 1, "loudness_normalization": "loud", "songs": []}', encoding="utf-8")
    tgz = tmp_path / "calibration.tar.gz"
    with tarfile.open(tgz, "w:gz") as tf:
        tf.add(src, arcname="pkg")
    calls = []

    def fake_urlretrieve(url, dest):
        calls.append(url)
        Path(dest).write_bytes(tgz.read_bytes())
        return dest, None

    monkeypatch.setattr(calibrate_features.urllib.request, "urlretrieve", fake_urlretrieve)
    out = calibrate_features.fetch_archive("https://example.test/calibration.tar.gz", tmp_path / "work")
    assert calls == ["https://example.test/calibration.tar.gz"]
    assert (out / "feature_manifest.json").is_file()


# --- manifest schema validation + label conversion ---


def _mini_manifest() -> dict:
    return {
        "schema_version": 1,
        "loudness_normalization": "loud",
        "songs": [
            {
                "file": "A - B.wav",
                "artist": "A",
                "title": "B",
                "spotify_track_id": "x",
                "source_url": "y",
                "archive_path": "songs/A - B.wav",
                "expected_key_camelot": "9A",
                "expected_key_index": 9,
                "expected_mode": 0,
                "spotify_bpm": 150,
                "bpm_tendency": "fitting",
                "flag_ground_truth": [{"flag": "zaag", "block_ranges": [[745, 844]]}],
            }
        ],
    }


def test_d580_manifest_schema_accepts_valid_and_rejects_invalid():
    assert validate_manifest.validate_manifest(_mini_manifest()) == []
    bad = _mini_manifest()
    bad["songs"][0]["expected_key_camelot"] = "13A"
    errors = validate_manifest.validate_manifest(bad)
    assert any("expected_key_camelot" in e for e in errors)
    bad2 = _mini_manifest()
    bad2["songs"][0]["bpm_tendency"] = "maybe"
    assert any("bpm_tendency" in e for e in validate_manifest.validate_manifest(bad2))
    bad3 = _mini_manifest()
    del bad3["songs"][0]["file"]
    assert any("file" in e for e in validate_manifest.validate_manifest(bad3))


def test_d580_labels_seconds_to_block_ranges(tmp_path):
    labels = tmp_path / "labels.txt"
    labels.write_text(
        "## A - B.wav\n"
        "74.502412\t84.428942\tzaag\n"
        "38.742253\t48.344790\tzaag_microwave\n"
        "10.000000\t12.500000\ttriplet_kick (single)\n",
        encoding="utf-8",
    )
    parsed = validate_manifest.parse_labels(labels)
    assert set(parsed.keys()) == {"A - B.wav"}
    by_flag = {fg["flag"]: fg["block_ranges"] for fg in parsed["A - B.wav"]}
    # floor(74.502412/0.1)=745, ceil(84.428942/0.1)-1=844; PLG-ANF-013: microwave is its own flag
    assert [745, 844] in by_flag["zaag"]
    assert [387, 483] in by_flag["microwave"]
    assert by_flag["triplet_kick"] == [[100, 124]]  # floor(10/0.1), ceil(12.5/0.1)-1


def test_d580_merge_labels_into_manifest_sets_archive_path():
    manifest = _mini_manifest()
    del manifest["songs"][0]["archive_path"]
    labels = {"A - B.wav": [{"flag": "zaag", "block_ranges": [[0, 10]]}]}
    enriched, n = validate_manifest.merge_labels_into_manifest(manifest, labels)
    assert n == 1
    assert enriched["songs"][0]["flag_ground_truth"] == [{"flag": "zaag", "block_ranges": [[0, 10]]}]
    assert enriched["songs"][0]["archive_path"] == "songs/A - B.wav"
    assert manifest["songs"][0]["flag_ground_truth"][0]["block_ranges"] == [[745, 844]]  # original untouched


# --- WAV format checker ---


def test_d580_format_checker_accepts_44100_16bit_stereo(tmp_path):
    wav = tmp_path / "ok.wav"
    _write_wav(wav, np.zeros(SR // 10), rate=44100, channels=2, sampwidth=2)
    assert check_wav_format.check_wav(wav) is None


def test_d580_format_checker_rejects_wrong_format(tmp_path):
    bad_rate = tmp_path / "bad_rate.wav"
    _write_wav(bad_rate, np.zeros(SR // 10), rate=48000, channels=2, sampwidth=2)
    assert "sample rate" in (check_wav_format.check_wav(bad_rate) or "")
    bad_ch = tmp_path / "bad_ch.wav"
    _write_wav(bad_ch, np.zeros(SR // 10), rate=44100, channels=1, sampwidth=2)
    assert "channels" in (check_wav_format.check_wav(bad_ch) or "")
    bad_bits = tmp_path / "bad_bits.wav"
    _write_wav(bad_bits, np.zeros(SR // 10), rate=44100, channels=2, sampwidth=4)
    reason = check_wav_format.check_wav(bad_bits) or ""
    assert "PCM" in reason or "bit" in reason
