#!/usr/bin/env python3
"""Long-Term LUFS Vocal Rider DSP (ITU-R BS.1770-4 / EBU R128).

Emulates Waves Vocal Rider Slow / Long-Term LUFS leveling offline on exported stems:
1. Leaves beats/instrumentals and silent tracks untouched.
2. Applies true ITU-R BS.1770-4 K-weighting to analyze active vocal energy (400 ms momentary
   & 3.0 s active-gated long-term LUFS windows).
3. Computes a two-stage gain curve: macro track trim (±12 dB to center active takes near
   target LUFS) + smooth slow ride (±5 dB, 350 ms attack / 900 ms release) with an idle gate
   returning to 0 dB ride during silence (zero noise/breath pumping).
4. Saves 24-bit PCM WAVs at original sample rate & channel count + LUFS_REPORT.txt.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pyloudnorm as pyln
from scipy.signal import lfilter

BEAT_KEYWORDS = ("beat", "prod", "type_beat", "instrumental", "минус")
HOP_SEC = 0.050          # 50 ms analysis hop
MOMENTARY_HOPS = 8       # 400 ms window
LONGTERM_HOPS = 60       # 3.0 s window
TARGET_LUFS_DEFAULT = -18.0
TRIM_LIMIT_DB = 12.0
RIDE_LIMIT_DB = 5.0
IDLE_ABS_LUFS = -42.0
IDLE_REL_MEDIAN_DB = 18.0
ATTACK_SEC = 0.350
RELEASE_SEC = 0.900
PEAK_CEIL_DB = -1.0


@dataclass
class TrackMetrics:
    name: str
    role: str
    sr: int
    channels: int
    duration_s: float
    before_lufs: float
    after_lufs: float
    before_spread_db: float
    after_spread_db: float
    trim_db: float
    ride_min_db: float
    ride_max_db: float
    peak_before_dbfs: float
    peak_after_dbfs: float
    limiter_engaged: bool


def ffprobe_info(path: Path) -> tuple[int, int, float]:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=sample_rate,channels,duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        text=True,
    ).strip().splitlines()
    sr = int(out[0])
    ch = int(out[1])
    dur = float(out[2]) if len(out) > 2 and out[2] != "N/A" else 0.0
    return sr, ch, dur


def read_wav_float32(path: Path) -> tuple[np.ndarray, int, int]:
    sr, ch, _ = ffprobe_info(path)
    raw = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "f32le", "-acodec", "pcm_f32le", "pipe:1"]
    )
    arr = np.frombuffer(raw, dtype=np.float32)
    frames = len(arr) // ch
    arr = arr[: frames * ch].reshape(frames, ch).copy()
    return arr, sr, ch


def write_wav_24bit(path: Path, audio: np.ndarray, sr: int, ch: int) -> None:
    pcm = np.clip(audio, -1.0, 1.0).astype(np.float32, copy=False)
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "f32le", "-ar", str(sr), "-ac", str(ch), "-i", "pipe:0",
        "-c:a", "pcm_s24le",
        str(path),
    ]
    subprocess.run(cmd, input=pcm.tobytes(), check=True)


def k_weight_mono(audio: np.ndarray, sr: int) -> np.ndarray:
    mono = audio.mean(axis=1, dtype=np.float64) if audio.shape[1] > 1 else audio[:, 0].astype(np.float64)
    meter = pyln.Meter(sr)
    x = mono
    for flt in meter._filters.values():
        x = lfilter(flt.b, flt.a, x)
    return x


def hop_mean_squares(sig: np.ndarray, sr: int) -> tuple[np.ndarray, int]:
    hop = max(1, int(round(HOP_SEC * sr)))
    n_hops = int(np.ceil(len(sig) / hop))
    padded = np.zeros(n_hops * hop, dtype=np.float64)
    padded[: len(sig)] = sig
    blocks = padded.reshape(n_hops, hop)
    ms = np.mean(blocks * blocks, axis=1)
    return ms, hop


def rolling_mean(arr: np.ndarray, win: int) -> np.ndarray:
    if len(arr) == 0:
        return arr.copy()
    cs = np.concatenate(([0.0], np.cumsum(arr, dtype=np.float64)))
    idx = np.arange(len(arr))
    starts = np.maximum(0, idx - win + 1)
    counts = (idx - starts + 1).astype(np.float64)
    return (cs[idx + 1] - cs[starts]) / counts


def ms_to_lufs(ms: np.ndarray | float) -> np.ndarray | float:
    return -0.691 + 10.0 * np.log10(np.maximum(ms, 1e-12))


def measure_active_stats(kw_mono: np.ndarray, sr: int) -> tuple[float, float, np.ndarray, np.ndarray, int]:
    ms, hop = hop_mean_squares(kw_mono, sr)
    mom_ms = rolling_mean(ms, MOMENTARY_HOPS)
    mom_lufs = ms_to_lufs(mom_ms)

    rough_active = mom_lufs > IDLE_ABS_LUFS
    if not np.any(rough_active):
        return -120.0, 0.0, mom_lufs, np.zeros_like(mom_lufs, dtype=bool), hop

    med = float(np.median(mom_lufs[rough_active]))
    active = mom_lufs > max(IDLE_ABS_LUFS, med - IDLE_REL_MEDIAN_DB)
    if not np.any(active):
        active = rough_active

    active_lufs = float(ms_to_lufs(float(np.mean(ms[active]))))

    # Gated 3.0s active-only rolling loudness for macro phrase spread & riding
    act_ms = np.where(active, ms, 0.0)
    act_cnt = active.astype(np.float64)
    cs_ms = np.concatenate(([0.0], np.cumsum(act_ms)))
    cs_cnt = np.concatenate(([0.0], np.cumsum(act_cnt)))
    idx = np.arange(len(ms))
    half = LONGTERM_HOPS // 2
    lo = np.maximum(0, idx - half)
    hi = np.minimum(len(ms) - 1, idx + half)
    win_cnt = cs_cnt[hi + 1] - cs_cnt[lo]
    win_ms = np.where(win_cnt >= 4.0, (cs_ms[hi + 1] - cs_ms[lo]) / np.maximum(win_cnt, 1.0), mom_ms)
    lt_lufs = ms_to_lufs(win_ms)

    active_lt = lt_lufs[active]
    spread = float(np.percentile(active_lt, 90) - np.percentile(active_lt, 10)) if len(active_lt) >= 4 else 0.0
    return active_lufs, spread, lt_lufs, active, hop


def smooth_asymmetric(target_db: np.ndarray, hop_sec: float, attack_s: float, release_s: float) -> np.ndarray:
    alpha_att = 1.0 - np.exp(-hop_sec / attack_s)
    alpha_rel = 1.0 - np.exp(-hop_sec / release_s)
    out = np.empty_like(target_db)
    cur = float(target_db[0]) if len(target_db) else 0.0
    for i, tgt in enumerate(target_db):
        # Negative delta (gain reduction) uses faster attack; positive boost uses slower release
        alpha = alpha_att if tgt < cur else alpha_rel
        cur += alpha * (tgt - cur)
        out[i] = cur
    return out


def apply_soft_peak_ceiling(audio: np.ndarray, sr: int, ceil_db: float) -> tuple[np.ndarray, bool]:
    ceil_lin = 10.0 ** (ceil_db / 20.0)
    peak = float(np.max(np.abs(audio)))
    if peak <= ceil_lin:
        return audio, False

    # Lookahead peak envelope limiter so transients stay clean without harsh clipping
    abs_env = np.max(np.abs(audio), axis=1).astype(np.float64)
    req_gain = np.minimum(1.0, ceil_lin / np.maximum(abs_env, 1e-12))
    rel_coef = np.exp(-1.0 / (0.080 * sr))
    env_gain = np.ones_like(req_gain)
    cur = 1.0
    for i in range(len(req_gain)):
        g = req_gain[i]
        cur = g if g < cur else (cur * rel_coef + g * (1.0 - rel_coef))
        env_gain[i] = cur
    limited = audio * env_gain[:, None].astype(np.float32)
    # Final hard safeguard for numerical precision
    max_after = float(np.max(np.abs(limited)))
    if max_after > ceil_lin:
        limited *= float(ceil_lin / max_after)
    return limited, True


def is_beat_track(name: str, kw_mono: np.ndarray, audio: np.ndarray, sr: int, active_lufs: float) -> bool:
    low = name.lower()
    if any(k in low for k in BEAT_KEYWORDS):
        return True
    # Acoustic sub-bass check for FL generic names like "Track 1.wav" (beat has heavy <110Hz kick/808 & dense energy)
    if len(kw_mono) < sr:
        return False
    mono = audio.mean(axis=1, dtype=np.float64) if audio.shape[1] > 1 else audio[:, 0].astype(np.float64)
    total_energy = float(np.mean(mono * mono))
    if total_energy < 1e-8:
        return False
    # Simple 1-pole lowpass at ~110 Hz
    rc = 1.0 / (2.0 * np.pi * 110.0)
    dt = 1.0 / sr
    alpha = dt / (rc + dt)
    lp = lfilter([alpha], [1.0, -(1.0 - alpha)], mono)
    sub_ratio = float(np.mean(lp * lp)) / total_energy
    return sub_ratio > 0.25 and active_lufs > -20.0


def process_track(src: Path, dst: Path, target_lufs: float, beat_override: str | None) -> TrackMetrics:
    audio, sr, ch = read_wav_float32(src)
    n_samples = audio.shape[0]
    dur_s = n_samples / sr if sr > 0 else 0.0
    peak_before = float(np.max(np.abs(audio))) if n_samples else 0.0
    peak_before_db = 20.0 * np.log10(max(peak_before, 1e-12))

    if n_samples == 0 or peak_before_db < -65.0:
        shutil.copy2(src, dst)
        return TrackMetrics(
            name=src.name, role="SILENT (untouched)", sr=sr, channels=ch, duration_s=dur_s,
            before_lufs=-120.0, after_lufs=-120.0, before_spread_db=0.0, after_spread_db=0.0,
            trim_db=0.0, ride_min_db=0.0, ride_max_db=0.0,
            peak_before_dbfs=peak_before_db, peak_after_dbfs=peak_before_db, limiter_engaged=False,
        )

    kw = k_weight_mono(audio, sr)
    before_lufs, before_spread, lt_lufs, active, hop = measure_active_stats(kw, sr)

    if before_lufs < -60.0:
        shutil.copy2(src, dst)
        return TrackMetrics(
            name=src.name, role="SILENT (untouched)", sr=sr, channels=ch, duration_s=dur_s,
            before_lufs=before_lufs, after_lufs=before_lufs, before_spread_db=0.0, after_spread_db=0.0,
            trim_db=0.0, ride_min_db=0.0, ride_max_db=0.0,
            peak_before_dbfs=peak_before_db, peak_after_dbfs=peak_before_db, limiter_engaged=False,
        )

    forced_beat = beat_override and beat_override.lower() in src.name.lower()
    if forced_beat or is_beat_track(src.name, kw, audio, sr, before_lufs):
        shutil.copy2(src, dst)
        return TrackMetrics(
            name=src.name, role="BEAT (untouched)", sr=sr, channels=ch, duration_s=dur_s,
            before_lufs=before_lufs, after_lufs=before_lufs, before_spread_db=before_spread, after_spread_db=before_spread,
            trim_db=0.0, ride_min_db=0.0, ride_max_db=0.0,
            peak_before_dbfs=peak_before_db, peak_after_dbfs=peak_before_db, limiter_engaged=False,
        )

    # Vocal track: Stage 1 macro trim + Stage 2 slow long-term LUFS ride with idle return to 0 dB
    trim_db = float(np.clip(target_lufs - before_lufs, -TRIM_LIMIT_DB, TRIM_LIMIT_DB))
    lt_trimmed = lt_lufs + trim_db
    desired_ride_db = np.where(
        active,
        np.clip(target_lufs - lt_trimmed, -RIDE_LIMIT_DB, RIDE_LIMIT_DB),
        0.0,
    )
    smooth_ride_db = smooth_asymmetric(desired_ride_db, HOP_SEC, ATTACK_SEC, RELEASE_SEC)
    total_gain_db = trim_db + smooth_ride_db

    # Interpolate hop gain curve to sample positions
    hop_centers = (np.arange(len(total_gain_db)) + 0.5) * hop
    sample_idx = np.arange(n_samples, dtype=np.float64)
    sample_gain_db = np.interp(sample_idx, hop_centers, total_gain_db)
    sample_gain_lin = (10.0 ** (sample_gain_db / 20.0)).astype(np.float32)

    out_audio = audio * sample_gain_lin[:, None]
    out_audio, lim_engaged = apply_soft_peak_ceiling(out_audio, sr, PEAK_CEIL_DB)
    write_wav_24bit(dst, out_audio, sr, ch)

    kw_after = k_weight_mono(out_audio, sr)
    after_lufs, after_spread, _, _, _ = measure_active_stats(kw_after, sr)
    peak_after = float(np.max(np.abs(out_audio)))
    peak_after_db = 20.0 * np.log10(max(peak_after, 1e-12))

    return TrackMetrics(
        name=src.name,
        role="VOCAL RIDED",
        sr=sr,
        channels=ch,
        duration_s=dur_s,
        before_lufs=before_lufs,
        after_lufs=after_lufs,
        before_spread_db=before_spread,
        after_spread_db=after_spread,
        trim_db=trim_db,
        ride_min_db=float(np.min(smooth_ride_db[active])) if np.any(active) else 0.0,
        ride_max_db=float(np.max(smooth_ride_db[active])) if np.any(active) else 0.0,
        peak_before_dbfs=peak_before_db,
        peak_after_dbfs=peak_after_db,
        limiter_engaged=lim_engaged,
    )


def format_report(rows: list[TrackMetrics], target_lufs: float) -> str:
    w = max([len(r.name) for r in rows] + [20])
    sep_len = w + 78
    lines = [
        f"Long-Term LUFS Vocal Rider Report (Target Active Loudness: {target_lufs:.1f} LUFS, Slow Ride ±{RIDE_LIMIT_DB:.0f} dB)",
        "=" * sep_len,
        f"{'Track':<{w}} | {'Role':<18} | {'LUFS (Before→After)':<21} | {'Spread P90-P10':<15} | {'Trim / Ride':<19} | {'Peak dBFS'}",
        "-" * sep_len,
    ]
    for r in rows:
        if "SILENT" in r.role:
            lufs_s = "silent"
            spr_s = "-"
            tr_s = "-"
        else:
            lufs_s = f"{r.before_lufs:6.1f} → {r.after_lufs:6.1f}"
            spr_s = f"{r.before_spread_db:4.1f} → {r.after_spread_db:4.1f}"
            tr_s = f"{r.trim_db:+5.1f} | {r.ride_min_db:+4.1f}..{r.ride_max_db:+4.1f}"
        lim_tag = " [LIM]" if r.limiter_engaged else ""
        lines.append(
            f"{r.name:<{w}} | {r.role:<18} | {lufs_s:<21} | {spr_s:<15} | {tr_s:<19} | {r.peak_after_dbfs:+5.1f}{lim_tag}"
        )
    lines.append("=" * sep_len)
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="Offline Long-Term LUFS Vocal Rider for exported stems.")
    ap.add_argument("input_dir", type=Path, help="Folder with exported raw WAV stems")
    ap.add_argument("output_dir", type=Path, help="Destination folder for LUFS-rided WAV stems")
    ap.add_argument("--target", type=float, default=TARGET_LUFS_DEFAULT, help="Target active LUFS (default: -18.0)")
    ap.add_argument("--beat", type=str, default=None, help="Optional filename substring identifying the beat")
    args = ap.parse_args()

    src_dir: Path = args.input_dir
    dst_dir: Path = args.output_dir
    dst_dir.mkdir(parents=True, exist_ok=True)

    wavs = sorted(p for p in src_dir.iterdir() if p.is_file() and p.suffix.lower() == ".wav")
    if not wavs:
        print(f"No .wav files found in {src_dir}", file=sys.stderr)
        return 1

    metrics: list[TrackMetrics] = []
    for wav in wavs:
        out_path = dst_dir / wav.name
        m = process_track(wav, out_path, args.target, args.beat)
        metrics.append(m)

    report = format_report(metrics, args.target)
    (dst_dir / "LUFS_REPORT.txt").write_text(report, encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
