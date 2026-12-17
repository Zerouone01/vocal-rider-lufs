#!/usr/bin/env python3
"""Interactive macOS app launcher for FL Studio stem export + Long-Term LUFS Vocal Rider."""

from __future__ import annotations

import argparse
import datetime
import os
import re
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
RIDER_SCRIPT = BASE_DIR / "vocal_rider_lufs.py"
LOG_FILE = BASE_DIR / "logs" / "app.log"
STEMS_ROOT = Path.home() / "Desktop" / "Stems"
PYTHON_BIN = os.environ.get("VOCAL_RIDER_PYTHON", sys.executable)

AX_ERROR_MARKERS = (
    "-1719",
    "-25211",
    "-1743",
    "not allowed assistive access",
    "not authorized to send apple events",
    "assistive",
)


def log(msg: str) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with LOG_FILE.open("a", encoding="utf-8") as fh:
        fh.write(f"[{ts}] {msg}\n")


def as_quote(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def run_osascript(script: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["osascript", "-"],
        input=script,
        text=True,
        capture_output=True,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def is_ax_permission_error(err: str) -> bool:
    low = err.lower()
    return any(m in low for m in AX_ERROR_MARKERS)


def show_ax_help_dialog(detail: str) -> None:
    msg = (
        "macOS запросил разрешение на управление окнами (Универсальный доступ / Автоматизация), "
        "чтобы запускать экспорт в FL Studio.\n\n"
        "Открой настройки и включи тумблер для «Vocal Rider LUFS» (или терминала).\n\n"
        f"Детали: {detail[:180]}"
    )
    script = f"""
set res to display dialog {as_quote(msg)} with title "ZEROUONE · Vocal Rider LUFS" buttons {{"Закрыть", "Открыть настройки"}} default button "Открыть настройки" with icon caution
return button returned of res
"""
    rc, out, _ = run_osascript(script)
    if rc == 0 and "Открыть настройки" in out:
        subprocess.run(
            ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"],
            check=False,
        )


def show_error_dialog(msg: str) -> None:
    run_osascript(
        f'display dialog {as_quote(msg)} with title "ZEROUONE · Vocal Rider LUFS" buttons {{"OK"}} default button "OK" with icon stop'
    )


def show_notify(text: str) -> None:
    run_osascript(f'display notification {as_quote(text)} with title "Vocal Rider LUFS"')


def sanitize_project_name(raw_title: str) -> str:
    title = raw_title.strip()
    m = re.match(r"^(.*?)\.flp\b", title, flags=re.IGNORECASE)
    name = m.group(1).strip() if m else title.split(" - ")[0].strip()
    name = re.sub(r'[/:\\*?"<>|]+', "_", name).strip(" .")
    if not name or name.lower().startswith("fl studio"):
        return datetime.datetime.now().strftime("FL_Project_%Y-%m-%d_%H-%M")
    return name


def detect_fl_project() -> tuple[bool, str, str | None]:
    pg = subprocess.run(["pgrep", "-x", "OsxFL"], capture_output=True, text=True)
    if pg.returncode != 0:
        return False, "", None

    script = """
tell application "System Events"
  if not (exists process "OsxFL") then return ""
  tell process "OsxFL"
    set bestTitle to ""
    repeat with w in windows
      try
        set t to name of w as string
        if t contains ".flp" then return t
        if bestTitle is "" then set bestTitle to t
      end try
    end repeat
    return bestTitle
  end tell
end tell
"""
    rc, out, err = run_osascript(script)
    if rc != 0:
        if is_ax_permission_error(err):
            return True, datetime.datetime.now().strftime("FL_Project_%Y-%m-%d_%H-%M"), err
        return True, datetime.datetime.now().strftime("FL_Project_%Y-%m-%d_%H-%M"), None

    return True, sanitize_project_name(out), None


def parse_target_lufs(raw: str) -> float:
    try:
        val = float(raw.strip().replace(",", "."))
    except ValueError:
        return -18.0
    if val > 0:
        val = -val
    return max(-30.0, min(-8.0, val))


def ask_user(fl_running: bool, project_name: str) -> tuple[str, float] | None:
    if fl_running:
        prompt = (
            f"Открыт проект FL Studio: «{project_name}»\n\n"
            "Начать выгрузку дорожек из FL Studio и Long-Term LUFS выравнивание?\n\n"
            "Target LUFS (по умолчанию -18):"
        )
        script = f"""
set res to display dialog {as_quote(prompt)} with title "ZEROUONE · Vocal Rider LUFS" default answer "-18" buttons {{"Отмена", "Папка WAV…", "Начать (FL → LUFS)"}} default button "Начать (FL → LUFS)" cancel button "Отмена"
return (button returned of res) & "||" & (text returned of res)
"""
    else:
        prompt = (
            "FL Studio сейчас не открыт.\n\n"
            "Выбрать готовую папку с WAV-дорожками для Long-Term LUFS выравнивания?\n\n"
            "Target LUFS (по умолчанию -18):"
        )
        script = f"""
set res to display dialog {as_quote(prompt)} with title "ZEROUONE · Vocal Rider LUFS" default answer "-18" buttons {{"Отмена", "Папка WAV…"}} default button "Папка WAV…" cancel button "Отмена"
return (button returned of res) & "||" & (text returned of res)
"""

    rc, out, err = run_osascript(script)
    if rc != 0:
        if "User canceled" in err or "-128" in err:
            return None
        log(f"Dialog error ({rc}): {err}")
        return None

    btn, _, ans = out.partition("||")
    target_lufs = parse_target_lufs(ans)
    if "Начать" in btn:
        return "fl_export", target_lufs
    if "Папка" in btn:
        return "pick_folder", target_lufs
    return None


def pick_project_dirs(project_name: str) -> tuple[Path, Path, Path]:
    base = STEMS_ROOT / project_name
    raw_dir = base / "01_RAW"
    if raw_dir.exists() and any(p.suffix.lower() == ".wav" for p in raw_dir.iterdir() if p.is_file()):
        stamp = datetime.datetime.now().strftime("%H%M")
        base = STEMS_ROOT / f"{project_name}_{stamp}"
        raw_dir = base / "01_RAW"
    rided_dir = base / "02_LUFS_RIDED"
    raw_dir.mkdir(parents=True, exist_ok=True)
    rided_dir.mkdir(parents=True, exist_ok=True)
    return base, raw_dir, rided_dir


def trigger_fl_export(raw_dir: Path) -> str | None:
    open_menu_script = """
tell application "FL Studio 2026" to activate
delay 0.5
tell application "System Events"
  tell process "OsxFL"
    set ptMenu to menu 1 of menu item "All playlist tracks" of menu 1 of menu item "Export" of menu 1 of menu bar item "File" of menu bar 1
    click menu item "From song start..." of ptMenu
  end tell
end tell
"""
    rc, _, err = run_osascript(open_menu_script)
    if rc != 0:
        return err

    wait_win_script = """
tell application "System Events"
  tell process "OsxFL"
    repeat 25 times
      if exists window "Select rendering folder" then return "OK"
      delay 0.2
    end repeat
  end tell
end tell
return "TIMEOUT"
"""
    rc, out, err = run_osascript(wait_win_script)
    if rc != 0:
        return err
    if out != "OK":
        return "Не дождался окна выбора папки («Select rendering folder») в FL Studio."

    go_to_folder_script = f"""
tell application "FL Studio 2026" to activate
delay 0.2
tell application "System Events"
  tell process "OsxFL"
    set frontmost to true
    key code 5 using {{command down, shift down}}
    repeat 10 times
      if (count of sheets of window "Select rendering folder") > 0 then exit repeat
      delay 0.2
    end repeat
    if (count of sheets of window "Select rendering folder") is 0 then
      return "NO_SHEET"
    end if
    set tf to text field 1 of sheet 1 of window "Select rendering folder"
    set focused of tf to true
    set value of tf to {as_quote(str(raw_dir))}
    delay 0.3
    key code 36
    delay 0.7
    key code 36
    delay 1.0
    key code 36
  end tell
end tell
return "OK"
"""
    rc, out, err = run_osascript(go_to_folder_script)
    if rc != 0:
        return err
    if out == "NO_SHEET":
        return "Не открылось поле ввода пути (Cmd+Shift+G) в окне выбора папки."
    return None


def wait_for_wav_render(raw_dir: Path, timeout_sec: int = 300) -> list[Path]:
    deadline = time.time() + timeout_sec
    prev_snap: tuple[tuple[str, int], ...] | None = None
    stable = 0
    while time.time() < deadline:
        wavs = sorted(p for p in raw_dir.iterdir() if p.is_file() and p.suffix.lower() == ".wav")
        snap = tuple((p.name, p.stat().st_size) for p in wavs)
        if snap and snap == prev_snap:
            stable += 1
            if stable >= 3:
                return wavs
        else:
            stable = 0
        prev_snap = snap
        time.sleep(2.0)
    return sorted(p for p in raw_dir.iterdir() if p.is_file() and p.suffix.lower() == ".wav")


def run_lufs_rider(src_dir: Path, dst_dir: Path, target_lufs: float) -> tuple[bool, str]:
    cmd = [PYTHON_BIN, str(RIDER_SCRIPT), str(src_dir), str(dst_dir), "--target", f"{target_lufs:.1f}"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    log(f"vocal_rider_lufs rc={proc.returncode} src={src_dir} dst={dst_dir}")
    if proc.stdout:
        for line in proc.stdout.splitlines():
            log(f"  {line}")
    if proc.stderr:
        for line in proc.stderr.splitlines():
            log(f"  [stderr] {line}")
    return proc.returncode == 0, (proc.stderr or proc.stdout).strip()


def show_done_dialog(title_folder: Path, count: int, target_lufs: float) -> None:
    msg = (
        f"Готово! Обработано дорожек: {count}\n"
        f"Target LUFS: {target_lufs:.1f} LUFS (Slow ±5 dB, бит не тронут)\n\n"
        f"Папка: {title_folder}\n"
        "Отчёт: LUFS_REPORT.txt внутри папки с выровненным вокалом."
    )
    run_osascript(
        f'display dialog {as_quote(msg)} with title "ZEROUONE · Vocal Rider LUFS" buttons {{"OK"}} default button "OK" with icon note'
    )


def choose_wav_folder() -> Path | None:
    STEMS_ROOT.mkdir(parents=True, exist_ok=True)
    script = f"""
set f to choose folder with prompt "Выбери папку с WAV-дорожками:" default location POSIX file {as_quote(str(STEMS_ROOT))}
return POSIX path of f
"""
    rc, out, err = run_osascript(script)
    if rc != 0:
        if "User canceled" not in err and "-128" not in err:
            log(f"choose folder error: {err}")
        return None
    return Path(out.rstrip("/"))


def main() -> int:
    ap = argparse.ArgumentParser(description="ZEROUONE Vocal Rider LUFS desktop workflow.")
    ap.add_argument("--detect-only", action="store_true", help="Check FL Studio state and exit.")
    args = ap.parse_args()

    fl_running, proj_name, ax_err = detect_fl_project()
    if args.detect_only:
        print(f"FL_RUNNING={fl_running} PROJECT={proj_name!r} AX_ERR={ax_err!r}")
        return 0

    log(f"Launched app: fl_running={fl_running} proj={proj_name!r}")
    if ax_err and is_ax_permission_error(ax_err):
        show_ax_help_dialog(ax_err)
        return 1

    choice = ask_user(fl_running, proj_name)
    if not choice:
        log("Cancelled by user.")
        return 0

    action, target_lufs = choice
    if action == "fl_export":
        base_dir, raw_dir, rided_dir = pick_project_dirs(proj_name)
        log(f"Starting FL export -> {raw_dir} (target={target_lufs:.1f} LUFS)")
        err = trigger_fl_export(raw_dir)
        if err:
            log(f"FL export trigger error: {err}")
            if is_ax_permission_error(err):
                show_ax_help_dialog(err)
            else:
                show_error_dialog(f"Не удалось запустить экспорт в FL Studio:\n\n{err}")
            return 1

        show_notify("Выгружаю дорожки из FL Studio…")
        wavs = wait_for_wav_render(raw_dir)
        if not wavs:
            show_error_dialog(f"Не дождался WAV-файлов в папке:\n{raw_dir}\n\nПроверь окно рендера в FL Studio.")
            return 1

        show_notify(f"Выравниваю {len(wavs)} дорожек по Long-Term LUFS…")
        ok, out = run_lufs_rider(raw_dir, rided_dir, target_lufs)
        if not ok:
            show_error_dialog(f"Ошибка при выравнивании LUFS:\n\n{out[:400]}")
            return 1

        subprocess.run(["open", str(base_dir)], check=False)
        show_done_dialog(base_dir, len(wavs), target_lufs)
        return 0

    picked = choose_wav_folder()
    if not picked:
        log("Folder selection cancelled.")
        return 0

    out_dir = (picked.parent / "02_LUFS_RIDED") if picked.name == "01_RAW" else (picked / "LUFS_RIDED")
    wavs = sorted(p for p in picked.iterdir() if p.is_file() and p.suffix.lower() == ".wav")
    if not wavs:
        show_error_dialog(f"В выбранной папке нет WAV-файлов:\n{picked}")
        return 1

    show_notify(f"Выравниваю {len(wavs)} дорожек по Long-Term LUFS…")
    ok, out = run_lufs_rider(picked, out_dir, target_lufs)
    if not ok:
        show_error_dialog(f"Ошибка при выравнивании LUFS:\n\n{out[:400]}")
        return 1

    subprocess.run(["open", str(out_dir)], check=False)
    show_done_dialog(out_dir, len(wavs), target_lufs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
