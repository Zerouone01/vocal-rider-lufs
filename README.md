# Vocal Rider LUFS — Free Offline Long-Term LUFS Vocal Stem Leveler

> **Offline ITU-R BS.1770-4 / EBU R128 vocal rider DSP in Python. Levels exported vocal stems smoothly to a target long-term LUFS without squashing transients or pumping breaths/noise — a clean open-source workflow alternative to manual clip-gain riding.**

### How It Works (`vocal_rider_lufs.py`)
1. **Auto-skips beats & silence:** Automatically leaves instrumentals/beats (by keyword detection) and silent tracks untouched
2. **True K-weighting (ITU-R BS.1770-4):** Analyzes active vocal energy using 400 ms momentary and 3.0 s active-gated long-term LUFS windows (50 ms hop)
3. **Two-stage smooth gain curve:**
   - **Macro trim (`±12 dB`):** Centers the active vocal take around your target LUFS (default `-18.0 LUFS`)
   - **Slow ride (`±5 dB`):** 350 ms attack / 900 ms release smoothing so phrasing stays musical and dynamic
   - **Idle gate:** Smoothly returns ride gain to `0 dB` during pauses/silence (zero breath or room-noise pumping)
4. **Safety ceiling & report:** Soft-protects peaks at `-1.0 dBFS`, writes **24-bit PCM WAV** at original sample rate & channel count, and generates `LUFS_REPORT.txt` with before/after LUFS, dynamic spread, and ride range per stem
5. **Optional macOS FL Studio launcher (`run_workflow.py`):** Interactive dialog wrapper that exports stems from an open FL Studio project on macOS and automatically runs the LUFS rider on them

### Quick Start
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Level all vocal stems in a folder to -18 LUFS (default)
python vocal_rider_lufs.py --help
python vocal_rider_lufs.py "/path/to/raw_stems" --target -18.0
```

### Requirements
- Python 3.10+
- `ffmpeg` installed and on `PATH`
- `numpy`, `scipy`, `pyloudnorm`

### License
MIT
