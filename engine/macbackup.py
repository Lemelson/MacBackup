#!/usr/bin/env python3
"""MacBackup engine: incremental, verified, compressed backup of a Mac's work data
(keys, AI-tool history, projects, settings) to an external drive.

Every archive is a tar compressed with zstd whose paths are relative to the home folder.
A part that changed a little gets a small second archive, <part>+changes.tar.zst, next to the main one.
Restore both with:  bash <disk>/MacBackup/restore.sh <part>   (nothing to install on the new Mac).

Commands:
  plan              scan everything, print what would be archived (writes nothing)
  run [--mode M]    back up changed parts, verify each archive byte by byte
  verify [--all]    re-verify archives already on the disk
  auto              what the scheduler runs: back up if due/unfinished and the disk is
                    connected, otherwise remind (rarely)
  check             what the watchdog runs: notify when backups have not succeeded for too long
  cancel            ask a running engine to stop
  status            print the live status JSON

Settings: ~/Library/Application Support/MacBackup/config.json (see config.example.json).
Requires Python 3.9+ (stdlib only) and the `zstd` command (brew install zstd).
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime as dt
import errno
import fcntl
import filecmp
import hashlib
import io
import json
import math
import os
import plistlib
import random
import re
import resource
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import threading
import time
import unicodedata
import urllib.parse
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

ENGINE_VERSION = 1          # part of every fingerprint: after a bump each part is compared again file by file (`run --force` rewrites)
HOME = Path.home()
DATA = Path(os.environ.get("MACBACKUP_DATA", HOME / "Library/Application Support/MacBackup"))
STATE = DATA / "state"
LOGS = DATA / "logs"
CONFIG_FILE = DATA / "config.json"
STATUS_FILE = STATE / "status.json"
LOCK_FILE = STATE / "lock"
CANCEL_FILE = STATE / "cancel"
STOPPED_FILE = STATE / "stopped"      # when a person stopped a backup
PENDING_FILE = STATE / "pending.json"
INDEX_MIRROR = STATE / "index.json"
PROBLEM_FILE = STATE / "problem.json"      # why the last automatic attempt did not succeed
ALERT_STAMP = STATE / "last_reminder"
GIT_DAMAGE_TOLD = STATE / "git_damage_told.json"   # damaged repositories the person already knows about
REPORT_STAMP = STATE / "last_report"       # when the weekly report was last sent (or counting started)
STAGING = STATE / "staging"                # archives are built here before they are copied to the disk
FILE_COPY = STATE / "file-copy"            # instant clones of big files while they are read
GIT_COPY = STATE / "git-copy"              # frozen copies of .git folders while their part is archived
ENGINE_DIR = Path(__file__).resolve().parent

DEFAULTS = {
    "language": "en",
    "disk_volume": "/Volumes/Backup",
    "dest_folder": "MacBackup",
    "due_days": 1,                 # back up when the last successful backup is this old
    "reminder_grace_days": 1,      # no success for due_days + this many days -> notify, with the reason
    "reminder_every_hours": 24,    # repeat the notification at most this often
    "report_every_days": 7,        # "all is well" report this often (0 = never); nothing else is said about successful backups
    "report_hours": [10, 22],      # the report comes only between these hours
    "notification_language": "",   # "en" / "ru"; empty = same as "language"
    "retry_hours": 3,              # after a failed attempt wait this long before the next one
    "min_free_gb": 5,              # never fill the backup disk below this
    "disk_wait_minutes": 30,       # the disk dropped off mid-run: wait this long for it, then pause until the next mount
    "stage_on_mac": True,          # build and check archives on the Mac, then copy them over (survives a loose cable)
    "home_skip": [],               # extra top-level home entries never backed up
    "documents_skip": [],          # Documents/<name> entries never backed up
    "split_dirs": [],              # folders (relative to ~) archived per child, e.g. "Documents/Codex"
    "system_folders": [],          # home folders treated as "system" instead of "projects", e.g. "Backups"
    "exclude_paths": [],           # paths relative to ~ never backed up
    "mirror_folders": [],          # [{"id","title","source","dest"}] copied as plain folders (no compression)
    "secret_extra_paths": [],      # extra files/folders for keys/secret-files (relative to ~ or absolute)
    "keychain_export_regex": "",   # login-keychain generic-password services exported WITH values ("" = off)
    "app_data_folders": ["Obsidian", "Transmission"],  # ~/Library/Application Support/<name>
    "media_draft_dirs": [],        # relative to ~: keep text/code/scripts, skip heavy media/render drafts
    "video_skip_mb": 20,
    "big_file_gb": 1,              # a changed file this large (a database) gets an archive of its own... (0 = never)
    "big_file_days": 3,            # ...which automatic backups rewrite at most this often
    "recheck_days": 30,            # automatic backups read every archive again and check it about this often (0 = never)
    "pace": "auto",                # auto = fast when the Mac is free, quiet or paused when it is not; "quiet" = never fast; "off" = no control
    "pace_cpu_quiet": 55,          # other programs use this % of the whole processor -> quiet
    "pace_cpu_pause": 80,          # ... -> pause
    "pace_gpu_quiet": 60,          # the same for graphics
    "pace_gpu_pause": 85,
    "pace_battery_pause_below": 50,  # on battery power: quiet, and below this charge pause
    "pace_calm_seconds": 45,       # the Mac must stay free this long before the backup speeds up
    "pace_render_apps": ["ffmpeg", "Blender", "HandBrake", "HandBrakeCLI", "Compressor", "Final Cut Pro", "Motion", "Resolve",
                         "aerender", "After Effects", "Adobe Media Encoder", "Adobe Premiere Pro"],   # working -> pause
    "pace_media_apps": ["Plex Media Server", "Plex Transcoder", "VLC", "IINA", "Infuse", "QuickTime Player"],  # playing -> the disk is theirs
    "app_path": "",                # MacBackup.app for notifications (auto-detected when empty)
}


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return cfg


CFG = load_config()
DISK = Path(os.environ.get("MACBACKUP_DISK_ROOT", CFG["disk_volume"]))
DEST = DISK / CFG["dest_folder"]
ZSTD = shutil.which("zstd") or next((p for p in ("/opt/homebrew/bin/zstd", "/usr/local/bin/zstd") if os.path.exists(p)), "zstd")
# Chosen by measurement (see README "Why zstd -9"): within 1-2% of level 19's ratio at 15-30x the speed.
ZSTD_LEVEL_ARGS = ["-9", "--long=27"]
MIN_FREE_BYTES = int(float(CFG["min_free_gb"]) * 1024**3)
MAC_RESERVE_BYTES = 20 * 1024**3   # build on the Mac only when this much stays free there
COPY_STEP = 32 * 1024**2     # flushed to the disk after every step; a dropout costs at most one step
CHANGES = "+changes"          # archives/<part>+changes.tar.zst. File names never bring a "+" into a part's id (see slug)
SMALL_ARCHIVE = 20 * 1024**2  # a part with a smaller archive is simply written again
CHANGES_MAX = 0.25            # changes larger than this share of the main archive: write the part whole
KEPT_DAYS = 90               # how long replaced versions of shrunken parts stay in kept/

# ---- what is never copied --------------------------------------------------
# These names never apply inside a git folder: there they are branches (build/x) or git's own data (.git/worktrees).
EXCLUDE_DIR_NAMES = {
    "node_modules", ".venv", "venv", "__pycache__", ".next", ".nuxt", ".turbo",
    ".parcel-cache", ".pytest_cache", ".mypy_cache", ".ruff_cache", "target",
    "DerivedData", ".gradle", ".build", "build", "dist", ".cache", "Pods",
    ".svelte-kit", ".angular", ".expo", "bower_components", ".tox",
    "Cache", "Code Cache", "GPUCache", "DawnGraphiteCache", "DawnWebGPUCache",
    "ShaderCache", "GrShaderCache", "CacheStorage", "Crashpad", "blob_storage",
    "component_crx_cache", "optimization_guide_model_store",
    "worktrees", ".worktrees",
}
EXCLUDE_FILE_NAMES = {".DS_Store"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".mts", ".m2ts", ".mxf", ".prores", ".h264", ".hevc"}
VIDEO_SKIP_BYTES = int(CFG["video_skip_mb"]) * 1024**2
MEDIA_DRAFT_DIRS = tuple(p.rstrip("/") + "/" for p in CFG.get("media_draft_dirs", []))
MEDIA_DRAFT_SKIP_EXT = {
    ".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".mts", ".m2ts", ".mxf", ".prores", ".h264", ".hevc",
    ".wav", ".aiff", ".flac", ".aac", ".m4a", ".f32",
    ".jpg", ".jpeg", ".png", ".webp", ".svg",
}
MODEL_EXT = {".gguf", ".safetensors"}
MODEL_SKIP_BYTES = 200 * 1024**2
INTERMEDIATE_EXT = {".f32"}   # raw render buffers
HOME_SKIP = {
    "Library", "Downloads", "Movies", "Pictures", "Music", "Applications", "Public",
    ".Trash", ".cache", ".cargo", ".rustup", ".gradle", ".android", ".npm", ".pnpm-store",
    ".yarn", ".bun", ".docker", ".ollama", ".lmstudio", ".m2", ".nvm", ".pyenv", ".conda",
    ".cocoapods", ".swiftpm", ".vscode", ".vscode-shared", ".openjfx", "nltk_data",
    ".antigravity", ".cursor-server", ".zcompdump",
    ".CFUserTextEncoding", ".lesshst", ".viminfo", ".python_history", ".node_repl_history",
} | set(CFG["home_skip"])
HOME_SPECIAL = {".codex", ".claude", ".claude.json", ".gemini", ".t3", ".ssh", ".local", "Documents",
                ".claude-science", ".grok", ".agents", ".cursor", ".copilot", ".codexbar", ".hyperframes"} \
    | set(CFG["system_folders"])
SPLIT_DIRS = {HOME / p for p in CFG["split_dirs"]}
GLOBAL_EXCLUDE_REL = {p.rstrip("/") for p in CFG["exclude_paths"]} | \
    {str(Path(m["source"]).expanduser().relative_to(HOME)) for m in CFG["mirror_folders"]
     if str(Path(m["source"]).expanduser()).startswith(str(HOME) + "/")}

SECRET_NAME_RE = re.compile(
    r"(^\.env($|\.)|\.env$|^\.envrc$|\.pem$|\.key$|\.p12$|\.p8$|^credentials.*\.json$|"
    r"^client_secret.*\.json$|^secrets?\.(json|env|ya?ml|toml)$|^secret_key.*|^\.flask_secret_key$|"
    r"^auth\.json$|^\.netrc$|^\.npmrc$|^\.pypirc$|_ed25519$|_rsa$)", re.I)
SECRET_DIR_NAMES = {".secrets", "2fa-backup-codes"}
SECRET_DEFAULT_PATHS = [".codex/auth.json", ".config/gh", ".kaggle", ".aws", ".config/gcloud", ".netrc"]
KEYCHAIN_EXPORT_RE = re.compile(CFG["keychain_export_regex"], re.I) if CFG["keychain_export_regex"] else None
KEYCHAIN_EXPORT_SKIP_RE = re.compile(r"(Safe Storage|^com\.apple|^Adobe|AirPort|iCloud|WiFi)", re.I)

# ---- texts (status, titles, notifications) in English and Russian ---------
TEXTS = {
    "en": {
        "start": "Starting", "scan": "Looking for changes since last time", "scan_unit": "Checking: {t}",
        "compress": "Compressing: {t}", "verify": "Verifying byte by byte: {t}", "verify_one": "Verifying: {t}",
        "mirror": "Copying folder: {t}", "to_disk": "Copying to the disk: {t}",
        "waiting": "The disk dropped off for a moment. Waiting for it, then the backup continues", "no_disk": "The backup disk is not connected",
        "done": "Done: {d} updated, {s} unchanged, {f} errors. Wrote {w} in {m} min. Whole backup on disk: {a}",
        "cancelled": "Stopped. Finished parts are kept; the next run continues from here.",
        "interrupted": "Paused — the backup disk was disconnected. It will continue when the disk is connected again.",
        "failed": "Backup stopped: {e}", "verified": "Checked {n} archives, {b} with problems",
        # notifications: n_* and r_* (r_* = why there is no fresh backup)
        "n_ok_t": "✅ Backup is ready", "n_ok": "Parts updated: {d}. Whole backup: {a}.",
        "n_err_t": "⚠️ Backup finished with errors", "n_err": "Parts not copied: {f}. Open MacBackup to see which.",
        "n_fail_t": "⚠️ Backup stopped",
        "n_alert_t": "⚠️ No backup for {d}", "n_never_t": "⚠️ No backup has been made yet",
        "n_back_t": "🎉 Backups work again", "n_back": "Everything is saved. Whole backup: {a}.",
        "n_week_t": "✅ Backups are fine", "n_week": "Backups this week: {n}, latest {w}\n💾 {a}, still free: {free}",
        "n_today": "today", "n_yesterday": "yesterday", "n_date": "on {d}",
        "r_disk": "🔌 The disk “{v}” is not connected. Connect it and the backup starts by itself.",
        "r_access": "🔒 macOS blocks access to the disk. Allow MacBackup in Privacy & Security > Full Disk Access.",
        "r_space": "💾 Not enough space on the disk: {free} free, about {need} more needed.",
        "r_errors": "📁 Parts not copied: {n}. The first one: {u}. Details are in MacBackup.",
        "r_failed": "🛠 The backup stops with an error: {e}",
        "r_waiting": "⏸ The backup has been waiting for a long time. {why}",
        # pace: how fast the backup works and why
        "p_start": "Looking at how busy the Mac is", "p_free": "The Mac is free", "p_calm": "The Mac has calmed down, speeding up soon",
        "p_cpu": "Other programs are working: {n}% of the processor ({app})", "p_gpu": "Graphics are busy: {n}%",
        "p_disk": "{app} is reading or writing a lot", "p_media": "{app} is playing, the disk is left to it", "p_render": "{app} is working",
        "p_heat": "The Mac is warm", "p_battery": "On battery power, {n}%", "p_low": "On battery power, only {n}% left",
        "p_charger": "The charger can hardly keep up", "p_memory": "The Mac is short of memory", "p_blind": "Cannot tell how busy the Mac is ({n})",
        "p_set": "Quiet mode is chosen in the settings",
        "p_pinned": "The scheduler keeps the backup slow: run scripts/install-scheduler.sh again",
        "n_git_t": "⚠️ A project has not been saved for {d}", "more": "{p} and {n} more",
        "r_git": "📁 {p}: its git history could not be copied whole. The previous good copy is in place; MacBackup keeps trying.",
        "r_git_new": "📁 {p}: its git history could not be copied whole, and there is no earlier copy yet. MacBackup keeps trying.",
        "n_damaged_t": "⚠️ A git project is damaged on the Mac",
        "n_damaged": "{p}: git cannot read its branches. The files are saved as they are.",
        "n_damaged_kept": "{p}: git cannot read its branches. The copy made before that is kept on the disk for {k} days, in MacBackup/kept.",
        "r_paused": "🔄 The backup starts but keeps getting interrupted. Check the disk's cable.",
        "r_hung": "⏳ A backup has been running for over {h} h and has not finished.",
        "r_norun": "💤 The automatic backup does not start. Open MacBackup.",
        "low_space": "Not enough space on the backup disk for {u}",
        # unit titles
        "t_ssh": "SSH keys and settings", "t_keychains": "Keychain files", "t_kc_export": "Saved service passwords (Keychain export)",
        "t_secret_files": "All .env files, keys and tokens", "t_codex_month": "Codex: sessions {m}",
        "t_codex_files": "Codex: session files", "t_codex_archived": "Codex: archived sessions",
        "t_codex_images": "Codex: generated images", "t_codex_core": "Codex: settings, skills, memory, history",
        "t_claude_project": "Claude Code: {n}", "t_claude_files": "Claude Code: loose project files",
        "t_claude_core": "Claude Code: skills, memory, settings", "t_claude_app": "Claude app: chats and workspaces",
        "t_codex_app": "Codex app", "t_gemini": "Gemini / Antigravity", "t_t3code": "T3 Code: chats, transcripts, settings", "t_t3code_app": "T3 Code app: theme, layout, drafts", "t_other_ai": "Other AI tools (Grok, Cursor, agents…)",
        "t_speech": "Speech recognition models (FluidAudio)", "t_home_files": "Loose files in the home folder",
        "t_docs": "Documents/{n}", "t_docs_files": "Documents (loose files)", "t_split_files": "{n} (loose files)",
        "t_dotfiles": "Hidden settings in the home folder", "t_local": "~/.local: own commands and services",
        "t_libsettings": "Login items, app preferences, fonts", "t_sysfolder": "~/{n}",
        "t_macbackup": "MacBackup settings and logs", "t_browser": "Browser {n}: bookmarks, passwords, profiles",
        "t_appdata": "App data: {n}", "t_voice": "Voice Memos", "t_inventory": "List of apps, login items, repositories",
    },
    "ru": {
        "start": "Начинаю", "scan": "Смотрю, что изменилось с прошлого раза", "scan_unit": "Смотрю: {t}",
        "compress": "Сжимаю: {t}", "verify": "Проверяю побайтово: {t}", "verify_one": "Проверяю: {t}",
        "mirror": "Копирую папку: {t}", "to_disk": "Копирование на диск: {t}",
        "waiting": "Диск на время пропал. Жду его и продолжу с того же места", "no_disk": "Диск для копии не подключён",
        "done": "Готово: обновлено {d}, без изменений {s}, ошибок {f}. Записано {w} за {m} мин. Вся копия на диске: {a}",
        "cancelled": "Остановлено. Готовые части сохранены, в следующий раз продолжу с этого места.",
        "interrupted": "Пауза — диск отключили. Копия продолжится, когда диск снова подключат.",
        "failed": "Копия остановилась: {e}", "verified": "Проверено {n} архивов, с ошибками {b}",
        "n_ok_t": "✅ Копия готова", "n_ok": "Обновлено частей: {d}. Вся копия: {a}.",
        "n_err_t": "⚠️ Копия сделана с ошибками", "n_err": "Не скопировалось частей: {f}. Какие именно, видно в MacBackup.",
        "n_fail_t": "⚠️ Копия остановилась",
        "n_alert_t": "⚠️ Копии нет уже {d}", "n_never_t": "⚠️ Копии ещё ни разу не было",
        "n_back_t": "🎉 Копии снова делаются", "n_back": "Всё сохранено. Вся копия: {a}.",
        "n_week_t": "✅ С копиями всё в порядке", "n_week": "Копий за неделю: {n}, свежая {w}\n💾 {a}, ещё свободно {free}",
        "n_today": "сегодня", "n_yesterday": "вчера", "n_date": "{d}",
        "r_disk": "🔌 Диск «{v}» не подключён. Подключите его, и копия начнётся сама.",
        "r_access": "🔒 macOS не пускает к диску. Включите MacBackup в «Конфиденциальность и безопасность» > «Полный доступ к диску».",
        "r_space": "💾 На диске мало места: свободно {free}, нужно ещё около {need}.",
        "r_errors": "📁 Не скопировалось частей: {n}. Первая: {u}. Подробности в MacBackup.",
        "r_failed": "🛠 Копирование останавливается с ошибкой: {e}",
        "r_waiting": "⏸ Копия давно стоит на паузе. {why}",
        "p_start": "Смотрю, свободен ли Mac", "p_free": "Mac свободен", "p_calm": "Mac освободился, скоро ускорюсь",
        "p_cpu": "Работают другие программы: {n}% процессора ({app})", "p_gpu": "Видеокарта занята: {n}%",
        "p_disk": "{app} много читает или пишет", "p_media": "{app} показывает видео, диск отдан ему", "p_render": "{app} работает",
        "p_heat": "Mac нагрелся", "p_battery": "Работа от батареи, {n}%", "p_low": "Работа от батареи, осталось {n}%",
        "p_charger": "Зарядка еле справляется", "p_memory": "Не хватает оперативной памяти", "p_blind": "Не вижу, насколько занят Mac ({n})",
        "p_set": "В настройках выбран тихий режим",
        "p_pinned": "Планировщик держит копию медленной: запустите scripts/install-scheduler.sh ещё раз",
        "n_git_t": "⚠️ Проект не сохраняется уже {d}", "more": "{p} и ещё {n}",
        "r_git": "📁 {p}: историю git не удалось скопировать целиком. Прошлая хорошая копия на месте, MacBackup пробует снова.",
        "r_git_new": "📁 {p}: историю git не удалось скопировать целиком, а прошлой копии ещё нет. MacBackup пробует снова.",
        "n_damaged_t": "⚠️ Git-проект повреждён на самом Mac",
        "n_damaged": "{p}: git не может прочитать ветки. Файлы сохранены как есть.",
        "n_damaged_kept": "{p}: git не может прочитать ветки. Копия, сделанная до этого, хранится на диске {k} дней в папке MacBackup/kept.",
        "r_paused": "🔄 Копия начинается, но каждый раз прерывается. Проверьте кабель диска.",
        "r_hung": "⏳ Копия идёт больше {h} ч и не заканчивается.",
        "r_norun": "💤 Автоматическая копия не запускается. Откройте MacBackup.",
        "low_space": "На диске не хватает места для {u}",
        "t_ssh": "SSH-ключи и настройки", "t_keychains": "Связка ключей (файлы)", "t_kc_export": "Пароли сервисов из связки ключей",
        "t_secret_files": "Все .env, ключи и токены", "t_codex_month": "Codex: сессии {m}",
        "t_codex_files": "Codex: файлы сессий", "t_codex_archived": "Codex: архив сессий",
        "t_codex_images": "Codex: картинки", "t_codex_core": "Codex: настройки, скиллы, память, история",
        "t_claude_project": "Claude Code: {n}", "t_claude_files": "Claude Code: файлы projects",
        "t_claude_core": "Claude Code: скиллы, память, настройки", "t_claude_app": "Приложение Claude: чаты, рабочие папки",
        "t_codex_app": "Приложение Codex", "t_gemini": "Gemini / Antigravity", "t_t3code": "T3 Code: чаты, транскрипты и настройки", "t_t3code_app": "Приложение T3 Code: тема, вид окна, черновики", "t_other_ai": "Другие ИИ-инструменты (Grok, Cursor, agents…)",
        "t_speech": "Модели распознавания речи (FluidAudio)", "t_home_files": "Файлы в корне домашней папки",
        "t_docs": "Документы/{n}", "t_docs_files": "Документы (файлы в корне)", "t_split_files": "{n} (файлы)",
        "t_dotfiles": "Скрытые настройки в домашней папке", "t_local": "~/.local: свои команды и сервисы",
        "t_libsettings": "Автозапуски, настройки программ, шрифты", "t_sysfolder": "~/{n}",
        "t_macbackup": "Настройки и журналы MacBackup", "t_browser": "Браузер {n}: закладки, пароли, профили",
        "t_appdata": "Данные программ: {n}", "t_voice": "Диктофон", "t_inventory": "Список программ, автозапусков, репозиториев",
    },
}


def note_lang() -> str:
    c = load_config()
    return c.get("notification_language") or c.get("language", "en")


def T(key: str, lang_: str = "", **kw) -> str:
    lang = lang_ or note_lang() if key.startswith(("n_", "r_", "more")) else lang_ or load_config().get("language", "en")
    s = TEXTS.get(lang, TEXTS["en"]).get(key) or TEXTS["en"][key]
    return s.format(**kw) if kw else s


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def days_text(n: int) -> str:
    """For notifications: 1 day / 2 days, 1 день / 2 дня / 5 дней."""
    if note_lang() != "ru":
        return f"{n} day" if n == 1 else f"{n} days"
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} день"
    return f"{n} дня" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else f"{n} дней"


def when_text(t: dt.datetime) -> str:
    """For notifications: today, yesterday, on 12.12."""
    t = t.astimezone()
    ago = (dt.datetime.now().astimezone().date() - t.date()).days
    if ago in (0, 1):
        return T("n_yesterday" if ago else "n_today")
    return T("n_date", d=t.strftime("%d.%m" if note_lang() == "ru" else "%b %d"))


def human(n: float, lang: str | None = None) -> str:
    ru = (lang or load_config().get("language")) == "ru"
    units = ("Б", "КБ", "МБ", "ГБ", "ТБ") if ru else ("B", "KB", "MB", "GB", "TB")
    for i, unit in enumerate(units):
        if abs(n) < 1024 or i == len(units) - 1:
            s = f"{n:.1f} {unit}" if i else f"{int(n)} {unit}"
            return s.replace(".", ",") if ru else s
        n /= 1024
    return str(n)


def disk_ok() -> bool:
    """Mounted AND readable. macOS privacy (Removable Volumes / Full Disk Access) can deny
    access to a mounted disk; that is treated like a disconnected disk: pause, resume later."""
    try:
        if not (DISK.is_dir() and os.path.ismount(DISK)):
            return False
        os.listdir(DISK)
        return True
    except OSError:
        return False


class DiskGone(Exception):
    pass


class Cancelled(Exception):
    pass


class StopFlag:
    """Like threading.Event, but without a lock inside: a signal handler that sets an Event can block itself for ever."""
    on = False

    def wait(self, seconds: float) -> bool:
        end = time.monotonic() + seconds
        while not self.on and time.monotonic() < end:
            time.sleep(0.05)
        return self.on


CANCEL = StopFlag()


def ask_to_stop(signum=None, frame=None):
    """SIGTERM only leaves a note: an exception out of nowhere could stop publish() between its two renames."""
    CANCEL.on = True


def stop_asked() -> bool:
    return CANCEL.on or CANCEL_FILE.exists()


# ---- logging ----------------------------------------------------------------
class Log:
    def __init__(self, run_id: str):
        self.run_id = run_id
        LOGS.mkdir(parents=True, exist_ok=True)
        self.text = open(LOGS / f"run-{run_id}.log", "a", encoding="utf-8")
        self.lock = threading.Lock()

    def event(self, event: str, **kw):
        rec = {"ts": now_iso(), "run_id": self.run_id, "event": event, **kw}
        line = json.dumps(rec, ensure_ascii=False)
        with self.lock:
            with open(LOGS / "runs.jsonl", "a", encoding="utf-8") as f:
                f.write(line + "\n")

    def say(self, msg: str):
        line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
        with self.lock:
            self.text.write(line + "\n")
            self.text.flush()
        print(line, flush=True)

    def close(self):
        self.text.close()
        sync_logs_to_disk()


def sync_logs_to_disk():
    """The disk keeps a copy of all logs, so a new Mac (or agent) can read the history."""
    if not disk_ok() or not DEST.is_dir():
        return
    try:
        (DEST / "logs").mkdir(exist_ok=True)
        for p in LOGS.glob("*"):
            q = DEST / "logs" / p.name
            if p.is_file() and (not q.exists() or q.stat().st_size != p.stat().st_size or q.stat().st_mtime < p.stat().st_mtime):
                shutil.copy2(p, q)
    except OSError:
        pass


# ---- dropouts of the disk -------------------------------------------------------
class DiskGuard:
    """A loose cable makes the disk vanish for a second or a minute. Every step that touches the disk
    goes through run(): when it breaks, wait for the disk and repeat the step instead of ending the backup."""
    TRIES = 5     # failures in a row with the disk present: then it is a real error, not the cable

    def __init__(self, status: Status, log: Log):
        self.status, self.log = status, log
        self.fails = self.drops = 0

    def progress(self):
        self.fails = 0

    def run(self, step, finish=False):
        """`finish`: not interrupted by a cancel. For replacing an archive and noting it in the index, which belong together."""
        self.fails = 0
        while True:
            if stop_asked() and not finish:
                raise Cancelled()
            try:
                if not disk_ok():
                    raise DiskGone()
                return step()
            except (DiskGone, OSError) as ex:
                if getattr(ex, "errno", None) == errno.ENOSPC:
                    raise
                if disk_ok():       # often it is back before we look, so the error alone proves nothing
                    self.fails += 1
                    if self.fails >= self.TRIES:
                        raise ex if isinstance(ex, OSError) else OSError(errno.EIO, "the disk keeps failing")
                    time.sleep(1)
                else:
                    self.wait(finish)

    def wait(self, finish=False):
        t0 = time.time()
        before = self.status.d["message"]
        self.drops += 1
        self.log.event("disk_lost")
        self.status.set(message=T("waiting"))
        while not disk_ok():
            if stop_asked() and not finish:
                raise Cancelled()
            if time.time() - t0 > float(CFG["disk_wait_minutes"]) * 60:
                raise DiskGone()
            time.sleep(0.5)
        self.log.event("disk_back", seconds=round(time.time() - t0, 1))
        self.log.say(f"The disk dropped off for {time.time() - t0:.0f} s, continuing")
        self.status.set(message=before)


def really_there(p: Path) -> bool:
    """The index says this file is on the disk. A "no" may be a dropout, so ask again before believing it."""
    if p.exists():
        return True
    time.sleep(2)
    if not disk_ok():
        raise DiskGone()
    return p.exists()


def full_sync(f):
    """fsync alone leaves data in the drive's own cache, which is lost when the cable drops."""
    f.flush()
    try:
        fcntl.fcntl(f.fileno(), fcntl.F_FULLFSYNC)
    except OSError:
        os.fsync(f.fileno())


# ---- status -----------------------------------------------------------------
class Status:
    def __init__(self, run_id: str, mode: str, state: str):
        self.d = {
            "state": state, "run_id": run_id, "mode": mode, "started_at": now_iso(),
            "updated_at": now_iso(), "finished_at": None, "disk_mounted": disk_ok(),
            "disk_free_bytes": disk_free(), "phase": "scan", "current_unit": None,
            "units_total": 0, "units_done": 0, "units_skipped_unchanged": 0, "units_failed": 0,
            "bytes_total": 0, "bytes_done": 0, "speed_bps": 0.0, "eta_seconds": None,
            "last_success_at": last_success_at(), "pending_since": pending_since(),
            "message": T("start"), "pid": os.getpid(),
        }
        self.lock = threading.Lock()
        self.recent = deque(maxlen=120)      # (time, bytes done) of the last two minutes: the pace changes during a run
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def set(self, **kw):
        with self.lock:
            self.d.update(kw)

    def add_bytes(self, n: int):
        with self.lock:
            self.d["bytes_done"] += n

    def _write(self):
        with self.lock:
            d = dict(self.d)
        self.recent.append((time.monotonic(), d["bytes_done"]))
        (t0, b0), (t1, b1) = self.recent[0], self.recent[-1]
        if d["phase"] in ("archive", "verify") and d["bytes_done"]:
            waiting = bool(d.get("waiting_since"))
            d["speed_bps"] = 0.0 if waiting else round((b1 - b0) / max(1.0, t1 - t0), 1)
            left = max(0, d["bytes_total"] - d["bytes_done"])
            d["eta_seconds"] = int(left / d["speed_bps"]) if d["speed_bps"] else None
        d["updated_at"] = now_iso()
        d["disk_mounted"] = disk_ok()
        d["disk_free_bytes"] = disk_free()
        write_json_atomic(STATUS_FILE, d)

    def _loop(self):
        while not self.stop.wait(1.0):
            if stop_asked():
                CANCEL.on = True
            self._write()

    def finish(self, state: str, message: str):
        self.set(state=state, message=message, finished_at=now_iso(), phase="finish",
                 current_unit=None, last_success_at=last_success_at(), pending_since=pending_since())
        self.stop.set()
        self.thread.join(timeout=3)
        self._write()


def write_json_atomic(path: Path, data, sync: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        if sync:
            full_sync(f)
    os.replace(tmp, path)


def disk_free() -> int:
    try:
        return shutil.disk_usage(DISK).free if disk_ok() else 0
    except OSError:
        return 0


def load_index() -> dict:
    for p in ((DEST / "index.json") if disk_ok() else None, INDEX_MIRROR):
        if p is None:
            continue
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return {"version": 1, "updated_at": None, "units": {}, "runs": []}


def save_index(idx: dict):
    idx["updated_at"] = now_iso()
    write_json_atomic(INDEX_MIRROR, idx)
    if not disk_ok():
        raise DiskGone()
    write_json_atomic(DEST / "index.json", idx, sync=True)


def last_success_at():
    return load_index().get("last_success_at")


def pending_since():
    try:
        return json.loads(PENDING_FILE.read_text()).get("since")
    except (OSError, ValueError):
        return None


# ---- pace: fast when the Mac is free, quiet or paused when it is not ---------------
# Quiet = macOS "background" priority: efficiency cores and the lowest disk priority, like Spotlight. It is set from OUTSIDE
# each process: `taskpolicy` for the engine, setpriority() by the engine for its children. If a process asked for it itself,
# its children would inherit that request and nobody could lift it from them again (they would stay slow for good).
# Pause = quiet, and the main thread waits in PACE.checkpoint(), called only where waiting harms nothing.
FAST, QUIET, PAUSE = 0, 1, 2
PACE_NAMES = ("fast", "quiet", "pause")
PACE_TICK = 2.0             # seconds between looks at the sensors
PACE_LEAVE = 0.8            # a limit is left at 80% of the value that triggered it, so the pace does not jitter around it
PACE_CALM_PAUSE = 20        # seconds of calm that end a pause
PACE_CALM_START = 10        # the first look around at the start of a run
PACE_HOLD = 300             # not fast for so long after heat or a weak charger: our own work may be the reason
PACE_JUMPY = ("p_cpu", "p_gpu", "p_charger")      # one reading proves nothing
LIBC = ctypes.CDLL(None, use_errno=True)


@dataclass
class Sample:
    """What the sensors say. None = nothing to say (a desktop Mac has no battery); `blind` = sensors that failed."""
    battery: bool | None = None     # running on battery power
    charge: int | None = None       # %
    drain_w: float | None = None    # what the battery gives away, also with a charger that is too weak
    load_w: float | None = None     # the whole Mac; macOS refreshes it about once a minute
    adapter_w: float | None = None
    heat: int | None = None         # OSThermalPressureLevel: 0 nominal, 1 moderate, 2 heavy, 3 trapping
    memory: int | None = None       # 1 normal, 2 warning, 4 critical
    cpu: float | None = None        # % of all cores used by others, without macOS's own background work
    cpu_app: str = ""
    gpu: float | None = None        # %
    disk: float | None = None       # MB/s read and written by other programs
    disk_app: str = ""
    media: str = ""                 # a player that is reading a film
    render: str = ""                # a render or video encoder at work
    own_priority: int | None = None
    fresh: bool = True              # False: processor and disk were counted a moment ago, these are the same numbers
    children: list = field(default_factory=list)
    blind: list = field(default_factory=list)


class Sensors:
    """Everything here works without administrator rights."""

    class Usage(ctypes.Structure):  # rusage_info_v2 from <sys/resource.h>
        _fields_ = [("uuid", ctypes.c_uint8 * 16), *((n, ctypes.c_uint64) for n in (
            "user system idle_wakeups interrupt_wakeups pageins wired resident footprint start exit child_user child_system "
            "child_idle child_interrupt child_pageins child_elapsed read written").split())]

    def __init__(self):
        self.pid = os.getpid()
        self.cores = os.cpu_count() or 1
        self.render_apps, self.media_apps = set(CFG["pace_render_apps"]), set(CFG["pace_media_apps"])
        self.heat_token = ctypes.c_int()
        LIBC.notify_register_check(b"com.apple.system.thermalpressurelevel", ctypes.byref(self.heat_token))
        LIBC.mach_host_self.restype = ctypes.c_uint
        self.host = LIBC.mach_host_self()
        self.before: dict = {}
        self.latest: dict = {}
        self.disk_rate = 0.0
        self.played: deque = deque()     # (time, bytes) read by players

    def read(self) -> Sample:
        s = Sample()
        for name, look in (("power", self.power), ("heat", self.heat), ("memory", self.memory), ("gpu", self.gpu), ("programs", self.programs)):
            try:
                look(s)
            except Exception:  # noqa: BLE001 - whatever went wrong, the answer is the same: we cannot see
                s.blind.append(name)
        return s

    @staticmethod
    def out(*cmd) -> bytes:
        return subprocess.run(cmd, capture_output=True, timeout=10, check=True).stdout

    def ioreg(self, *args) -> list:
        data = self.out("/usr/sbin/ioreg", "-a", *args)
        return plistlib.loads(data) if data.strip() else []

    def power(self, s: Sample):
        found = self.ioreg("-rn", "AppleSmartBattery")
        if not found:
            s.battery = False        # a desktop Mac
            return
        b = found[0]
        signed = lambda n: n - 2**64 if n >= 2**63 else n  # noqa: E731
        s.battery, s.charge = not b["ExternalConnected"], int(b["CurrentCapacity"])
        s.drain_w = max(0.0, -signed(b["InstantAmperage"]) * b["Voltage"] / 1e6)
        s.load_w = b.get("PowerTelemetryData", {}).get("SystemLoad", 0) / 1000 or None
        s.adapter_w = b.get("AdapterDetails", {}).get("Watts") or None

    def heat(self, s: Sample):
        level = ctypes.c_uint64()
        if LIBC.notify_get_state(self.heat_token, ctypes.byref(level)):
            raise OSError("notify_get_state")
        s.heat = level.value

    def memory(self, s: Sample):
        level, size = ctypes.c_int(), ctypes.c_size_t(4)
        if LIBC.sysctlbyname(b"kern.memorystatus_vm_pressure_level", ctypes.byref(level), ctypes.byref(size), None, 0):
            raise OSError("sysctl")
        s.memory = level.value

    def gpu(self, s: Sample):
        s.gpu = max(float(g["PerformanceStatistics"]["Device Utilization %"]) for g in self.ioreg("-rc", "IOAccelerator", "-d", "1"))

    def programs(self, s: Sample):
        """CPU and disk use since the last look, split into ours, macOS's background work and everybody else."""
        ticks, n = (ctypes.c_uint * 4)(), ctypes.c_uint(4)
        if LIBC.host_statistics(self.host, 3, ticks, ctypes.byref(n)):
            raise OSError("host_statistics")
        now, table = time.monotonic(), {}
        rush = bool(self.before) and now - self.before["at"] < 1      # too soon to count again: repeat what is known
        for line in self.out("/bin/ps", "-A", "-o", "pid=,ppid=,pri=,time=,comm=").decode(errors="replace").splitlines():
            pid, parent, pri, used, comm = line.split(None, 4)
            secs = sum(float(x) * 60**i for i, x in enumerate(reversed(used.replace("-", ":").split(":"))))
            table[int(pid)] = (int(parent), int(pri), secs, os.path.basename(comm))
        ours = {self.pid}
        while more := {p for p, row in table.items() if row[0] in ours} - ours:
            ours |= more
        own = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
        own_secs = sum(u.ru_utime + u.ru_stime for u in own) + sum(table[p][2] for p in ours if p in table and p != self.pid)
        moved = {p: self.bytes_moved(p) for p in table if p not in ours}
        s.children, s.own_priority = [p for p in ours if p != self.pid], table[self.pid][1]
        if rush:
            vars(s).update(self.latest, fresh=False)
            return
        old, self.before = self.before, {"at": now, "ticks": list(ticks), "own": own_secs, "table": table, "moved": moved}
        span = now - old["at"] if old else 0
        self.latest = {}
        if not 0 < span < 60:
            return                       # the first look, or the Mac has slept
        delta = [(b - a) % 2**32 for a, b in zip(old["ticks"], ticks)]
        busy = (sum(delta) - delta[2]) / max(1, sum(delta)) * self.cores * span
        used, background = {}, 0.0
        for p, (_, pri, secs, name) in table.items():
            was = old["table"].get(p)
            if p in ours or not was or was[3] != name:
                continue
            if pri <= 4 and was[1] <= 4:
                background += secs - was[2]
            else:
                used[name] = used.get(name, 0.0) + secs - was[2]
        others = max(0.0, busy - (own_secs - old["own"]) - background)
        s.cpu, s.cpu_app = 100 * others / (self.cores * span), max(used, key=used.get, default="?")
        s.render = next((a for a in self.render_apps if used.get(a, 0) > 0.5 * span), "")
        traffic, film = {}, 0
        for p, b in moved.items():
            was = old["moved"].get(p)
            if b is None or was is None:
                continue
            name, got, put = table[p][3], b[0] - was[0], b[1] - was[1]
            if name in self.media_apps:
                film += got              # only what it reads: a player also writes its own database
                s.media = name if got > 0 else s.media
            elif table[p][1] > 4:
                traffic[name] = traffic.get(name, 0) + got + put
        # The lower of two counts: one burst is nothing, and a step that begins to use the disk sees at once what lasts.
        rate, last_rate = sum(traffic.values()) / 1e6 / span, self.disk_rate
        s.disk, s.disk_app, self.disk_rate = min(rate, last_rate), max(traffic, key=traffic.get, default="?"), rate
        # A film is read in bursts with long gaps: 10 MB within a minute means that somebody is watching.
        self.played.append((now, film, s.media))
        while self.played[0][0] < now - 60:
            self.played.popleft()
        s.media = next((m for _, _, m in reversed(self.played) if m), "") if sum(b for _, b, _ in self.played) > 10e6 else ""
        self.latest = {k: getattr(s, k) for k in ("cpu", "cpu_app", "render", "disk", "disk_app", "media")}

    def bytes_moved(self, pid: int) -> tuple[int, int] | None:
        u = self.Usage()
        return None if LIBC.proc_pid_rusage(pid, 2, ctypes.byref(u)) else (u.read, u.written)     # None: another user's process


class PaceRules:
    """Decides the pace from samples. No clocks, processes or files here, so tests can feed it anything."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.mode, self.reason = QUIET, ("p_start", {})
        self.cause = "p_start"      # what slowed us down last: decides how long calm must last
        self.doubts = 0             # samples in a row that ask for a slower pace
        self.calm_from = self.last = None
        self.hold_until = 0.0
        self.weak = 0               # readings in a row that say the charger is too weak

    def wanted(self, s: Sample, on_disk: bool) -> list[tuple[int, str, dict]]:
        """Everything that has a say now: (pace, reason, words for it)."""
        found = [(FAST, "p_free", {})]

        def limit(value, quiet, pause, key, **kw):
            for level, at in ((PAUSE, pause), (QUIET, quiet)):
                if value is not None and at is not None and value >= at * (PACE_LEAVE if self.mode >= level and self.cause == key else 1):
                    found.append((level, key, kw))
                    return

        c = self.cfg
        if s.battery:
            low = c["pace_battery_pause_below"] + (5 if self.mode == PAUSE else 0)
            found.append((PAUSE, "p_low", {"n": s.charge}) if s.charge < low else (QUIET, "p_battery", {"n": s.charge}))
        limit(s.heat, 1, 2, "p_heat")
        if s.render:
            found.append((PAUSE, "p_render", {"app": s.render}))
        if s.media:
            found.append((PAUSE if on_disk else QUIET, "p_media", {"app": s.media}))
        limit(s.memory, 2, 4, "p_memory")
        limit(s.cpu, c["pace_cpu_quiet"], c["pace_cpu_pause"], "p_cpu", n=round(s.cpu or 0), app=s.cpu_app)
        limit(s.gpu, c["pace_gpu_quiet"], c["pace_gpu_pause"], "p_gpu", n=round(s.gpu or 0))
        limit(s.disk, 60 if on_disk else 300, None, "p_disk", app=s.disk_app)
        if not s.battery:
            limit(s.drain_w, 2, None, "p_charger")
            limit(s.load_w and s.adapter_w and s.load_w / s.adapter_w, 0.85, None, "p_charger")
        if s.blind:       # never faster than now when we cannot see
            found.append((max(QUIET, self.mode), "p_blind", {"n": ", ".join(s.blind)}))
        if c["pace"] == "quiet":
            found.append((QUIET, "p_set", {}))
        return found

    def update(self, s: Sample, now: float, on_disk: bool = False) -> bool:
        """Returns True when the mode or its reason changed. Slower: at once, or after two samples for things that jump
        (processor, graphics, disk). Faster: one step at a time, after a calm stretch."""
        found = self.wanted(s, on_disk)
        top = lambda some: max(some, key=lambda f: f[0])  # noqa: E731 - the first of equals
        (level, key, kw), sure = top(found), top([f for f in found if f[1] not in PACE_JUMPY])
        was = self.mode, self.reason[0]
        if self.last is not None and now - self.last > 30:       # the Mac slept: old observations mean nothing
            self.calm_from, self.doubts, self.weak = None, 0, 0
        self.last = now
        reasons = {f[1] for f in found}
        self.weak = self.weak + s.fresh if "p_charger" in reasons else 0
        if "p_heat" in reasons or self.weak >= 2:
            self.hold_until = now + PACE_HOLD
        if level > self.mode:
            self.calm_from = None
            self.doubts += s.fresh
            if sure[0] > self.mode:      # at once, even while something else asks for more and has to be confirmed
                self.mode, self.reason, self.cause = sure[0], sure[1:], sure[1]
            if self.doubts >= 2 and level > self.mode:
                self.mode, self.reason, self.cause = level, (key, kw), key
            if self.mode == level:
                self.doubts = 0
        elif level == self.mode:
            self.calm_from, self.doubts = None, 0
            self.reason, self.cause = (key, kw), key
        else:
            self.doubts = 0
            self.calm_from = now if self.calm_from is None else self.calm_from
            need = PACE_CALM_PAUSE if self.mode == PAUSE else PACE_CALM_START if self.cause == "p_start" else self.cfg["pace_calm_seconds"]
            if self.cause != "p_start":
                self.reason = ("p_calm", {})
            if now - self.calm_from >= need and (self.mode == PAUSE or now >= self.hold_until):
                self.mode, self.calm_from = self.mode - 1, now
                self.reason = (key, kw) if self.mode == level else ("p_calm", {})
        return was != (self.mode, self.reason[0])


class Pacer:
    """One per process (PACE). Does nothing until start(), so every step may call checkpoint() freely."""

    def __init__(self):
        self.on = self.on_disk = self.pinned = False
        self.mode = FAST
        self.stop_, self.kick = threading.Event(), threading.Event()
        self.looks = 0

    def start(self, status: Status, log: Log):
        if CFG["pace"] == "off":
            return
        self.status, self.log = status, log
        self.rules, self.sensors = PaceRules(CFG), Sensors()
        self.on, self.seen, self.slow_looks = True, time.monotonic(), 0
        self.apply(QUIET, [])
        self.tell(Sample())
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def stop(self):
        if self.on:
            self.on = False
            self.stop_.set()
            self.kick.set()
            self.thread.join(timeout=15)

    def _loop(self):
        while not self.stop_.is_set():
            try:
                self.look()
            except Exception as ex:  # noqa: BLE001 - this thread must outlive anything
                self.log.say(f"Pace control failed, staying quiet: {ex}")
                self.apply(max(QUIET, self.mode), [])
            self.kick.wait(PACE_TICK)
            self.kick.clear()

    def look(self):
        s = self.sensors.read()
        changed = self.rules.update(s, time.monotonic(), self.on_disk)
        self.apply(self.rules.mode, s.children)
        # Started by an old launchd job of type Background, a process cannot get out of it: say so instead of claiming "fast".
        self.slow_looks = self.slow_looks + 1 if self.mode == FAST and (s.own_priority or 99) <= 4 else 0
        if self.slow_looks >= 3 and not self.pinned:
            self.pinned = changed = True
        self.seen = time.monotonic()
        self.looks += 1
        if changed:
            self.tell(s)

    def apply(self, mode: int, children: list):
        if (mode == FAST) != (self.mode == FAST) or not self.looks:
            subprocess.run(["/usr/sbin/taskpolicy", "-B" if mode == FAST else "-b", "-p", str(os.getpid())], capture_output=True, timeout=30)
        self.mode = mode
        for pid in children:       # every time: a child may have been started just before the change
            LIBC.setpriority(4, pid, 0 if mode == FAST else 0x1000)      # PRIO_DARWIN_PROCESS, PRIO_DARWIN_BG

    def tell(self, s: Sample):
        key, kw = ("p_pinned", {}) if self.pinned and self.mode == FAST else self.rules.reason
        name = PACE_NAMES[self.mode]
        self.status.set(pace=name, pace_reason=T(key, **kw), pace_since=now_iso(), pace_key=key, pace_args=kw)
        num = lambda x: None if x is None else round(x, 1)  # noqa: E731
        self.log.event("pace", pace=name, message=T(key, **kw), cpu=num(s.cpu), gpu=num(s.gpu), disk_mb_s=num(s.disk), watts=num(s.load_w),
                       adapter_watts=s.adapter_w, charge=s.charge, heat=s.heat, bytes_done=self.status.d["bytes_done"])
        self.log.say(f"Pace: {name}. {T(key, **kw)}")

    def paused(self) -> bool:
        return self.on and self.mode == PAUSE

    def checkpoint(self):
        """A place where stopping harms nothing: stops when asked to, waits while the pace is `pause`."""
        if CANCEL.on:
            raise Cancelled()
        if not self.paused():
            return
        self.status.set(waiting_since=now_iso())
        try:
            while self.paused() and time.monotonic() - self.seen < 120:    # sensors silent for long: go on quietly
                if CANCEL.wait(0.5):
                    raise Cancelled()
                if self.on_disk and not disk_ok():
                    raise DiskGone()       # DiskGuard takes over: it waits for the disk, with its own time limit
        finally:
            self.status.set(waiting_since=None)

    @contextlib.contextmanager
    def using_disk(self):
        """Steps that read or write the backup disk. A film playing from it stops them, not the work on the Mac."""
        if not self.on:
            yield
            return
        self.on_disk = True
        before, t0 = self.looks, time.monotonic()
        self.kick.set()                    # look again now, before the first byte
        while self.on and self.looks == before and time.monotonic() - t0 < 5 and not CANCEL.on:
            time.sleep(0.05)
        try:
            yield
        finally:
            self.on_disk = False


PACE = Pacer()


# ---- units ------------------------------------------------------------------
@dataclass
class Unit:
    id: str
    layer: str
    title: str
    items: list            # absolute Paths (files or dirs); arcname = path relative to HOME
    exclude_rel: set = field(default_factory=set)
    extra_exclude_names: set = field(default_factory=set)
    keep_names: set = field(default_factory=set)
    media_rule: bool = True
    generated: dict | None = None
    entries: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    unread: set = field(default_factory=set)         # paths that are there but could not be read: not the same as deleted
    closed_files: set = field(default_factory=set)   # files in git folders that could not be copied
    vanished: set = field(default_factory=set)       # were there during the scan, but not when their turn came
    git_dirs: list = field(default_factory=list)     # .git folders and bare repositories found by the scan
    git_damaged: list = field(default_factory=list)  # repositories whose branches are already broken on the Mac itself
    big_of: str = ""                                 # this part is one big file taken out of the part with this id
    like: dict | None = None                         # index entry of that part: how well its files compress
    moved: set = field(default_factory=set)          # big files that left this part for parts of their own
    keep_why: str = ""                               # why the previous version must go to kept/ instead of being replaced
    scanned_at: float = 0.0                          # when the scan of these entries began
    last_copies: set = field(default_factory=set)    # files whose only saved copy goes away when the new archive is in place
    todo_bytes: int = 0                              # how much will be read for the archive (all of it or only the changes)
    bytes_raw: int = 0
    fingerprint: str = ""

    @property
    def archive_rel(self) -> str:
        return f"archives/{self.id}.tar.zst"

    @property
    def changes_rel(self) -> str:
        return f"archives/{self.id}{CHANGES}.tar.zst"


def slug(s: str) -> str:
    s = s.strip().replace("/", "__")
    s = re.sub(r"[\s]+", "_", s)
    s = re.sub(r"[^\w.\-]+", "-", s, flags=re.UNICODE)
    return s.strip("-_") or "unnamed"


def rel(p: Path) -> str:
    return str(p.relative_to(HOME))


def add_split_or_single(add, p: Path, uid: str, title: str, layer: str = "projects"):
    """A folder becomes one unit, or one unit per child when listed in split_dirs."""
    if p in SPLIT_DIRS:
        loose = []
        for q in sorted(p.iterdir(), key=lambda x: x.name.lower()):
            if q.is_dir() and not q.is_symlink():
                add(Unit(f"{uid}/{slug(q.name)}", layer, f"{title}/{q.name}", [q]))
            else:
                loose.append(q)
        if loose:
            add(Unit(f"{uid}/_files", layer, T("t_split_files", n=title), loose))
    else:
        add(Unit(uid, layer, title, [p]))


def build_units() -> list[Unit]:
    U: list[Unit] = []
    add = U.append
    L = HOME / "Library"
    AS = L / "Application Support"

    # keys ----------------------------------------------------------------
    add(Unit("keys/ssh", "keys", T("t_ssh"), [HOME / ".ssh"], media_rule=False))
    add(Unit("keys/keychains", "keys", T("t_keychains"), [L / "Keychains"], media_rule=False))

    # ai ------------------------------------------------------------------
    codex = HOME / ".codex"
    sess = codex / "sessions"
    if sess.is_dir():
        for y in sorted(p for p in sess.iterdir() if p.is_dir()):
            for m in sorted(p for p in y.iterdir() if p.is_dir()):
                add(Unit(f"ai/codex-sessions-{y.name}-{m.name}", "ai", T("t_codex_month", m=f"{y.name}-{m.name}"), [m], media_rule=False))
            loose = [p for p in y.iterdir() if p.is_file()]
            if loose:
                add(Unit(f"ai/codex-sessions-{y.name}-files", "ai", T("t_codex_files"), loose, media_rule=False))
        loose = [p for p in sess.iterdir() if p.is_file()]
        if loose:
            add(Unit("ai/codex-sessions-files", "ai", T("t_codex_files"), loose, media_rule=False))
    for sub, key in (("archived_sessions", "t_codex_archived"), ("generated_images", "t_codex_images")):
        if (codex / sub).exists():
            add(Unit(f"ai/codex-{slug(sub)}", "ai", T(key), [codex / sub], media_rule=False))
    if codex.is_dir():
        add(Unit("ai/codex-core", "ai", T("t_codex_core"), [codex],
                 exclude_rel={rel(sess), rel(codex / "archived_sessions"), rel(codex / "generated_images"),
                              rel(codex / ".tmp"), rel(codex / "cache")}, media_rule=False))
    claude = HOME / ".claude"
    cproj = claude / "projects"
    if cproj.is_dir():
        for p in sorted(cproj.iterdir()):
            if p.is_dir():
                add(Unit(f"ai/claude-projects/{slug(p.name)}", "ai", T("t_claude_project", n=p.name), [p], media_rule=False))
        loose = [p for p in cproj.iterdir() if not p.is_dir()]
        if loose:
            add(Unit("ai/claude-projects/_files", "ai", T("t_claude_files"), loose, media_rule=False))
    if claude.is_dir():
        items = [claude] + [p for p in HOME.glob(".claude.json*") if p.is_file()]
        add(Unit("ai/claude-core", "ai", T("t_claude_core"), items,
                 exclude_rel={rel(cproj), rel(claude / "cache"), rel(claude / "telemetry"),
                              rel(claude / "shell-snapshots"), rel(claude / "statsig"),
                              rel(claude / "worktrees")}, media_rule=False))
    if (AS / "Claude").is_dir():
        c = AS / "Claude"
        add(Unit("ai/claude-app", "ai", T("t_claude_app"), [c],
                 exclude_rel={rel(c / "vm_bundles"), rel(c / "claude-code"), rel(c / "claude-code-vm")}))
    if (AS / "Codex").is_dir():
        add(Unit("ai/codex-app", "ai", T("t_codex_app"), [AS / "Codex"]))
    g = HOME / ".gemini"
    if g.is_dir():
        add(Unit("ai/gemini-antigravity", "ai", T("t_gemini"), [g], exclude_rel={rel(g / "antigravity-browser-profile")}))
    t3 = HOME / ".t3"
    if t3.is_dir():
        add(Unit("ai/t3code", "ai", T("t_t3code"), [t3],
                 exclude_rel={rel(t3 / "worktrees"), rel(t3 / "scratch"), rel(t3 / "projects"),
                              rel(t3 / "tools"), rel(t3 / "caches"), rel(t3 / "userdata/speech")},
                 media_rule=False))
    if (AS / "t3code-v2").is_dir():   # the window's own storage: theme, sidebar, panel sizes, unsent drafts
        add(Unit("ai/t3code-app", "ai", T("t_t3code_app"), [AS / "t3code-v2"],
                 # locks of the running app: restored on another Mac they could keep it from opening
                 exclude_rel={rel(AS / "t3code-v2" / n) for n in ("SingletonLock", "SingletonCookie", "SingletonSocket")},
                 extra_exclude_names={"GraphiteDawnCache", "GPUPersistentCache", "DawnCache", "Shared Dictionary"},
                 media_rule=False))
    others = [HOME / n for n in (".grok", ".agents", ".cursor", ".copilot", ".codexbar", ".hyperframes", ".claude-science")
              if (HOME / n).exists()]
    if others:
        add(Unit("ai/other-ai-tools", "ai", T("t_other_ai"), others,
                 extra_exclude_names={"conda", "miniconda", "miniconda3", "envs", "pkgs"}))
    if (AS / "FluidAudio").is_dir():
        add(Unit("ai/fluidaudio-models", "ai", T("t_speech"), [AS / "FluidAudio"], media_rule=False))

    # projects ----------------------------------------------------------
    loose_home, dot_items = [], []
    for p in sorted(HOME.iterdir(), key=lambda x: x.name.lower()):
        n = p.name
        if n in HOME_SKIP or n in HOME_SPECIAL or n.startswith(".zcompdump") or rel(p) in GLOBAL_EXCLUDE_REL:
            continue
        if p.is_symlink() or p.is_file():
            (dot_items if n.startswith(".") else loose_home).append(p)
            continue
        if not p.is_dir():
            continue
        if n.startswith("."):
            dot_items.append(p)
            continue
        add_split_or_single(add, p, f"projects/{slug(n)}", n)
    if loose_home:
        add(Unit("projects/_home-files", "projects", T("t_home_files"), loose_home))
    docs = HOME / "Documents"
    if docs.is_dir():
        dloose = []
        for p in sorted(docs.iterdir(), key=lambda x: x.name.lower()):
            if p.name in CFG["documents_skip"] or rel(p) in GLOBAL_EXCLUDE_REL:
                continue
            if p.is_dir() and not p.is_symlink():
                add_split_or_single(add, p, f"projects/Documents/{slug(p.name)}", T("t_docs", n=p.name))
            else:
                dloose.append(p)
        if dloose:
            add(Unit("projects/Documents/_files", "projects", T("t_docs_files"), dloose))

    # system ------------------------------------------------------------
    if dot_items:
        add(Unit("system/dotfiles", "system", T("t_dotfiles"), dot_items, media_rule=False))
    if (HOME / ".local").is_dir():
        add(Unit("system/local", "system", T("t_local"), [HOME / ".local"],
                 exclude_rel={".local/share/uv", ".local/share/pipx", ".local/state"}))
    smalls = [L / "LaunchAgents", L / "Preferences", L / "Fonts", L / "Services", L / "Scripts",
              L / "KeyBindings", L / "Spelling"]
    add(Unit("system/library-settings", "system", T("t_libsettings"), [p for p in smalls if p.exists()], media_rule=False))
    for name in CFG["system_folders"]:
        if (HOME / name).is_dir():
            add(Unit(f"system/{slug(name)}", "system", T("t_sysfolder", n=name), [HOME / name], media_rule=False))
    add(Unit("system/macbackup-data", "system", T("t_macbackup"), [DATA], exclude_rel={rel(STATE)} if str(DATA).startswith(str(HOME)) else set(),
             media_rule=False))
    browsers = [("helium", AS / "net.imput.helium"), ("chrome", AS / "Google" / "Chrome"), ("arc", AS / "Arc"),
                ("brave", AS / "BraveSoftware"), ("edge", AS / "Microsoft Edge"), ("comet", AS / "Comet"),
                ("firefox", AS / "Firefox"), ("safari", L / "Safari")]
    for name, p in browsers:
        if p.is_dir():
            add(Unit(f"system/browser-{name}", "system", T("t_browser", n=name), [p],
                     extra_exclude_names={"Service Worker", "IndexedDB", "WebStorage", "File System",
                                          "Extensions", "Safe Browsing", "OnDeviceHeadSuggestModel",
                                          "ZxcvbnData", "hyphen-data", "Subresource Filter",
                                          "MEIPreload", "TrustTokenKeyCommitments", "WasmTtsEngine", "cache2"}))
    appdata = [AS / n for n in CFG["app_data_folders"] if (AS / n).exists()]
    if appdata:
        add(Unit("system/app-data", "system", T("t_appdata", n=", ".join(p.name for p in appdata)), appdata,
                 extra_exclude_names={"Models", "models", "Caches", "Media", "Metadata", "Logs"}))
    vm = L / "Group Containers" / "group.com.apple.VoiceMemos.shared"
    if vm.is_dir():
        add(Unit("system/voice-memos", "system", T("t_voice"), [vm], media_rule=False))
    taken = set()
    for u in U:
        u.exclude_rel |= GLOBAL_EXCLUDE_REL
        if nfc(u.id).casefold() in taken and u.items:      # "my app" and "my_app": one archive would replace the other
            u.id += "-" + hashlib.sha256(nfc(rel(Path(u.items[0]))).encode()).hexdigest()[:6]
        taken.add(nfc(u.id).casefold())
    return U


# ---- scanning ----------------------------------------------------------------
@dataclass
class Entry:
    path: str
    arc: str
    kind: str     # f, d, l, g
    size: int
    mtime_ns: int
    mode: int
    link: str = ""
    frozen: str = ""       # git folder (relative to ~) whose frozen copy this is from: must be readable to the last byte
    ctime_ns: int = 0      # changes with anything: rights, a link's target, contents with the date put back; 0 = unknown


GIT_LEFTOVER_RE = re.compile(r"(^|/)(HEAD|ORIG_HEAD|FETCH_HEAD|index|config|packed-refs|shallow)\.lock$"
                             r"|(^|/)(refs|objects)/.*\.lock$"
                             r"|^(?!.*(^|/)(refs|logs)/).*(^|/)objects/([0-9a-f]{2}/|pack/)?tmp_[^/]*$")


SIDECARS = ("-wal", "-journal")     # files next to a SQLite database that belong to it


def is_git_dir(path: str, dirs: list, files: list) -> bool:
    return os.path.basename(path) == ".git" or ("HEAD" in files and "objects" in dirs and "refs" in dirs)


def walk_git_dir(root: str, onerror=None):
    """Yields (path, path inside the git folder, is a folder). Everything except what a git command running right
    now leaves for a moment: its locks (restored, they would block git) and half-written objects."""
    for top, dirs, files in os.walk(root, onerror=onerror):
        inner = lambda n: os.path.relpath(os.path.join(top, n), root)  # noqa: E731
        dirs[:] = sorted(d for d in dirs if not GIT_LEFTOVER_RE.search(inner(d)))
        links = [d for d in dirs if os.path.islink(os.path.join(top, d))]
        dirs[:] = [d for d in dirs if d not in links]
        yield top, os.path.relpath(top, root), True
        for f in links + sorted(files):
            if not GIT_LEFTOVER_RE.search(inner(f)):
                yield os.path.join(top, f), inner(f), False


def scan_git_dir(root: str, arc_root: str, excl_rel: set, failed, frozen: str = "") -> list[Entry]:
    """A git folder is taken whole: no exclusions by name, size or type, only the paths excluded in the settings.
    failed(path in the archive, error) is called for what cannot be read."""
    out = []
    arc_of = lambda p: os.path.normpath(os.path.join(arc_root, os.path.relpath(p, root)))  # noqa: E731
    for p, inner, is_dir in walk_git_dir(root, lambda e: failed(arc_of(e.filename or root), e)):
        arc = os.path.normpath(os.path.join(arc_root, inner))
        if any(arc == x or arc.startswith(x + "/") for x in excl_rel):
            continue
        try:
            st = os.lstat(p)
            if is_dir:
                out.append(Entry(p, arc, "d", 0, st.st_mtime_ns, st.st_mode, frozen=frozen))
            elif stat.S_ISLNK(st.st_mode):
                out.append(Entry(p, arc, "l", 0, st.st_mtime_ns, st.st_mode, os.readlink(p), frozen, st.st_ctime_ns))
            elif stat.S_ISREG(st.st_mode):
                out.append(Entry(p, arc, "f", st.st_size, st.st_mtime_ns, st.st_mode, "", frozen, st.st_ctime_ns))
        except OSError as e:
            failed(arc, e)
    return out


def scan_unit(u: Unit, secret_hits: list | None):
    excl_names = (EXCLUDE_DIR_NAMES | u.extra_exclude_names) - u.keep_names
    excl_rel = {e.rstrip("/") for e in u.exclude_rel}
    entries, skipped, errors, git_dirs = [], [], [], []
    u.unread, u.closed_files, u.vanished, u.scanned_at = set(), set(), set(), time.time()

    def failed(arc: str, e: OSError):
        errors.append(f"{arc}: {e.strerror}")
        if e.errno != errno.ENOENT:
            u.unread.add(nfc(arc))

    def add_file(p: str, arc: str, st: os.stat_result):
        name = os.path.basename(p)
        if name in EXCLUDE_FILE_NAMES or name.endswith("-shm"):
            # SQLite "-shm" is shared memory, rebuilt on open; reading the database (our own
            # snapshot) touches it, which would make the part look changed on every run.
            return
        if stat.S_ISLNK(st.st_mode):
            try:
                entries.append(Entry(p, arc, "l", 0, st.st_mtime_ns, st.st_mode, os.readlink(p), "", st.st_ctime_ns))
            except OSError as e:
                failed(arc, e)
            return
        if not stat.S_ISREG(st.st_mode):
            return
        ext = os.path.splitext(name)[1].lower()
        if MEDIA_DRAFT_DIRS and arc.startswith(MEDIA_DRAFT_DIRS) and ext in MEDIA_DRAFT_SKIP_EXT:
            skipped.append((arc, st.st_size))
            return
        if u.media_rule and (ext in INTERMEDIATE_EXT or (ext in VIDEO_EXT and st.st_size > VIDEO_SKIP_BYTES) or
                             (ext in MODEL_EXT and st.st_size > MODEL_SKIP_BYTES)):
            skipped.append((arc, st.st_size))
            return
        entries.append(Entry(p, arc, "f", st.st_size, st.st_mtime_ns, st.st_mode, "", "", st.st_ctime_ns))
        if secret_hits is not None and SECRET_NAME_RE.search(name) and st.st_size < 5 * 1024**2:
            secret_hits.append(p)

    for item in u.items:
        item = Path(item)
        try:
            st = os.lstat(item)
        except OSError as e:
            failed(os.path.relpath(item, HOME), e)
            continue
        if not stat.S_ISDIR(st.st_mode):
            if os.path.relpath(item, HOME) in excl_rel:
                continue
            add_file(str(item), os.path.relpath(item, HOME), st)
            for side in SIDECARS if u.big_of else ():      # of a database: needed when no snapshot can be made
                if os.path.exists(f"{item}{side}"):
                    add_file(f"{item}{side}", os.path.relpath(item, HOME) + side, os.lstat(f"{item}{side}"))
            continue
        for root, dirs, files in os.walk(item, onerror=lambda e: failed(os.path.relpath(e.filename or item, HOME), e)):
            rroot = os.path.relpath(root, HOME)
            PACE.checkpoint()
            prefix = "" if rroot == "." else rroot + "/"
            if is_git_dir(root, dirs, files):
                git_dirs.append(root)
                entries += scan_git_dir(root, rroot, excl_rel, failed)
                dirs[:] = []
                continue
            keep = []
            for d in dirs:
                full = os.path.join(root, d)
                rd = prefix + d
                if d in excl_names or rd in excl_rel:
                    continue
                if os.path.islink(full):
                    try:
                        add_file(full, rd, os.lstat(full))
                    except OSError as e:
                        failed(rd, e)
                    continue
                keep.append(d)
            dirs[:] = sorted(keep)
            if secret_hits is not None and os.path.basename(root) in SECRET_DIR_NAMES:
                secret_hits.append(root)
            try:
                dst = os.lstat(root)
                entries.append(Entry(root, rroot, "d", 0, dst.st_mtime_ns, dst.st_mode))
            except OSError:
                pass
            for f in sorted(files):
                full = os.path.join(root, f)
                if prefix + f in excl_rel:
                    continue
                try:
                    add_file(full, prefix + f, os.lstat(full))
                except OSError as e:
                    failed(prefix + f, e)
    if u.generated:
        for arc, data in sorted(u.generated.items()):
            entries.append(Entry("", arc, "g", len(data), 0, 0o600))
    u.entries, u.skipped, u.errors, u.git_dirs = entries, skipped, errors, git_dirs
    sum_up(u)


def sum_up(u: Unit):
    u.bytes_raw = u.todo_bytes = sum(e.size for e in u.entries)
    h = hashlib.sha256(f"v{ENGINE_VERSION}|{' '.join(ZSTD_LEVEL_ARGS)}\n".encode())
    for e in u.entries:
        if e.kind == "g":
            h.update(f"{e.arc}\0g\0{hashlib.sha256(u.generated[e.arc]).hexdigest()}\n".encode())
        else:
            h.update(f"{e.arc}\0{e.kind}\0{e.size}\0{e.mtime_ns}\0{e.link}\0{e.mode & 0o7777:o}\n".encode())
    u.fingerprint = h.hexdigest()


# ---- git repositories ----------------------------------------------------------
# git rewrites its files at any moment (a commit, `git gc`), so a list made earlier and copied file by file gives a
# repository that does not open. Each .git is therefore frozen first (an instant APFS clone that takes no space),
# checked with git itself, and archived from the frozen copy.
class GitCopyError(Exception):
    def __init__(self, git_dir: str, problem: str):
        self.project = git_dir.removesuffix("/.git")
        super().__init__(f"git repository {self.project} could not be copied whole: {problem}")


GIT_TRIES = 6
GIT_EMPTY = {"e69de29bb2d1d6434b8b29ae775ad8c2e48c5391", "4b825dc642cb6eb9a060e54bf8d69288fbee4904"}  # git knows these without a file


def find_git() -> str | None:
    for g in ("/opt/homebrew/bin/git", "/usr/local/bin/git", shutil.which("git")):
        if g and os.path.exists(g) and subprocess.run([g, "--version"], capture_output=True).returncode == 0:
            return g
    return None


def clone_tree(src: Path, dst: Path):
    """Instant copy (APFS clone). Errors are not looked at here: the result is compared and checked afterwards."""
    subprocess.run(["/bin/cp", "-cRp", str(src), str(dst)], capture_output=True)


def git_files(root: Path) -> set[str]:
    return {inner for p, inner, is_dir in walk_git_dir(str(root)) if not is_dir and (os.path.islink(p) or os.path.isfile(p))}


def repositories_in(root: Path) -> set[Path]:
    """The repository itself and its submodules, relative to `root`."""
    return {Path(top).relative_to(root) for top, dirs, files in os.walk(root)
            if "HEAD" in files and (Path(top) == root or is_git_dir(top, dirs, files))}


class GitCheck:
    """What git can read in one git folder. `bad`: unreadable thing -> True when it belongs to HEAD, a branch, a tag or
    the stash, False when only to other references (remotes, snapshots made by tools)."""

    def __init__(self, git: str, path: Path, original: Path):
        self.git, self.path = git, path
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0", LC_ALL="C", GIT_WORK_TREE=str(path))
        try:      # objects borrowed from another repository; a relative path counts from the original place
            alt = (original / "objects/info/alternates").read_text(errors="surrogateescape").splitlines()
            self.env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = ":".join(
                os.path.normpath(original / "objects" / a) for a in alt if a and not a.startswith("#"))
        except OSError:
            pass
        self.heads: dict[str, str] = {}
        self.bad: dict[str, bool] = {}
        self.look()

    def run(self, *args, stdin: str = "") -> subprocess.CompletedProcess:
        return subprocess.run([self.git, f"--git-dir={self.path}", *args], input=stdin, capture_output=True, text=True,
                              errors="surrogateescape", env=self.env, cwd="/")

    @staticmethod
    def important(ref: str) -> bool:
        return not ref.startswith("refs/") or ref.startswith(("refs/heads/", "refs/tags/", "refs/stash"))

    def look(self):
        r = self.run("for-each-ref", "--format=%(objectname) %(refname)")
        if r.returncode:
            self.bad["repository"] = True
            return
        for ref in re.findall(r"broken ref (\S+)", r.stderr):
            self.bad[ref] = self.important(ref)
        tips = {ref: oid for oid, ref in (line.split(" ", 1) for line in r.stdout.splitlines())}
        for name in ["HEAD"] + [f"worktrees/{p.parent.name}/HEAD" for p in sorted(self.path.glob("worktrees/*/HEAD"))]:
            oid = self.run("rev-parse", "--verify", "--quiet", name).stdout.strip()
            if oid:               # empty: a branch without commits yet
                self.heads[name] = tips[name] = oid
        r = self.run("cat-file", "--batch-check=%(objectname)", stdin="".join(f"{o}\n" for o in sorted(set(tips.values()))))
        gone = {line.split()[0] for line in r.stdout.splitlines() if line.endswith(" missing")}
        for ref, oid in tips.items():
            if oid in gone:
                self.bad[ref] = self.important(ref)
        if any(self.path.glob("objects/pack/*.promisor")):
            return                # a partial clone lacks part of its history on purpose
        tips = {ref: oid for ref, oid in tips.items() if oid not in gone}
        missing = self.history(tips.values())
        if missing:
            main = self.history(oid for ref, oid in tips.items() if self.important(ref))
            self.bad.update({m: m in main for m in missing})

    def history(self, tips) -> set[str]:
        """Objects missing anywhere in the history of `tips` or in what is prepared for the next commit."""
        cmd = [self.git, f"--git-dir={self.path}", "rev-list", "--objects", "--indexed-objects", "--missing=print", "--stdin"]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=self.env, cwd="/") as p:
            try:
                p.stdin.write("".join(f"{o}\n" for o in sorted(set(tips))).encode())
                p.stdin.close()
            except BrokenPipeError:
                pass
            out = {line[1:].split()[0].decode() for line in p.stdout if line.startswith(b"?")} - GIT_EMPTY
        return out | ({"history"} if p.returncode else set())


def freeze_git_dir(src: Path, dst: Path, git: str | None) -> tuple[dict[str, bool], list[str]]:
    """Copy a git folder so that nothing is lost even if git is working in it. Returns what is broken in the original
    too (see GitCheck.bad) and files that could not be copied. Raises GitCopyError when only the copy is broken."""
    lost, left = [], set()
    for attempt in range(GIT_TRIES):
        PACE.checkpoint()
        if attempt:
            time.sleep(min(attempt, 3))
            shutil.rmtree(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        clone_tree(src, dst)
        dst.mkdir(exist_ok=True)
        # Everything the original has AFTER the copy must be in it: then no pack was replaced in between.
        left = git_files(src) - git_files(dst)
        if left and attempt < GIT_TRIES - 1:
            continue
        if not git:
            lost = [p for p in left if "objects/" in p]
            if lost:
                continue
            return {}, sorted(left)
        lost, damage = [], {}
        for inner in sorted(repositories_in(src) | repositories_in(dst)):
            copy = GitCheck(git, dst / inner, src / inner)
            orig = GitCheck(git, src / inner, src / inner)
            lost += [h for h in orig.heads if h not in copy.heads] + [b for b in copy.bad if b not in orig.bad]
            damage.update({(b if inner == Path(".") else f"{inner}: {b}"): main for b, main in copy.bad.items()})
        if not lost:
            return damage, sorted(left)
    raise GitCopyError(rel(src), f"{len(lost)} unreadable in the copy, e.g. {sorted(lost)[:3]}")


def freeze_git_dirs(u: Unit) -> list[str]:
    """Replace the git folders in u.entries with frozen, checked copies. Returns warnings."""
    notes = []
    if not u.git_dirs:
        return notes
    shutil.rmtree(GIT_COPY, ignore_errors=True)
    git = find_git()
    if not git:
        notes.append("git is not installed: repositories are copied, but their history is not checked")
    excl_rel = {e.rstrip("/") for e in u.exclude_rel}
    roots = tuple(rel(Path(g)) for g in u.git_dirs)
    inside = tuple(r + "/" for r in roots)
    ctimes = {e.arc: e.ctime_ns for e in u.entries if e.arc.startswith(inside)}      # the copies have new ones
    u.entries = [e for e in u.entries if e.arc not in roots and not e.arc.startswith(inside)]
    for i, (src, arc) in enumerate(zip(u.git_dirs, roots)):
        if not os.path.isdir(src):
            notes.append(f"{arc}: disappeared while being copied")
            u.vanished.add(nfc(arc))
            continue
        dst = GIT_COPY / str(i)
        damage, left = freeze_git_dir(Path(src), dst, git)
        errors: list[str] = []
        found = scan_git_dir(str(dst), arc, excl_rel, lambda p, ex: errors.append(f"{p}: {ex.strerror}"), frozen=arc)  # noqa: B023
        if errors:
            raise GitCopyError(arc, errors[0])
        for e in found:
            e.ctime_ns = ctimes.get(e.arc, 0)
        u.entries += found
        notes += [f"{arc}/{p}: could not be copied" for p in left[:20]]
        u.closed_files |= {nfc(f"{arc}/{p}") for p in left}
        u.unread |= u.closed_files
        if damage:
            if any(damage.values()):
                u.git_damaged.append(arc.removesuffix("/.git"))
            first = sorted(damage, key=lambda b: (not damage[b], b))[:3]
            notes.append(f"{arc}: the repository is already damaged on the Mac ({len(damage)} unreadable, e.g. {', '.join(first)}); copied as it is")
    return notes


# ---- archiving ---------------------------------------------------------------
class HashingReader:
    """Reads exactly `size` bytes of a file for tar, hashing them; pads if the file shrank."""

    def __init__(self, f, size, status: Status | None):
        self.f, self.left, self.status = f, size, status
        self.h = hashlib.sha256()
        self.short = False

    def read(self, n=-1):
        if self.left <= 0:
            return b""
        PACE.checkpoint()        # safe in the middle of a file: it is a clone or already in memory, see open_steady()
        n = self.left if n is None or n < 0 else min(n, self.left)
        b = self.f.read(n)
        if len(b) < n:
            self.short = True
            b += b"\0" * (n - len(b))
        self.left -= len(b)
        self.h.update(b)
        if self.status:
            self.status.add_bytes(len(b))
        return b


def clone_file(src: str, name: str) -> Path | None:
    """Instant APFS copy of one file, None when impossible (another volume)."""
    FILE_COPY.mkdir(mode=0o700, parents=True, exist_ok=True)
    dst = FILE_COPY / name
    drop_clone(dst)
    return dst if LIBC.clonefile(os.fsencode(src), os.fsencode(dst), 0) == 0 else None


def drop_clone(p: Path | None):
    if p and os.path.lexists(p):
        try:
            os.chflags(p, 0)       # a clone inherits "locked"
            p.unlink()
        except OSError:
            pass


def open_steady(path: str) -> tuple[io.BufferedIOBase, int, Path | None]:
    """Open a file that its program may be writing to: (file, size, copy to delete). Small files are read at once, the rest
    from a clone, so hours may pass before the last byte. Never a mix of two versions: then rather no new archive."""
    for small in (True, False, False, False):
        with open(path, "rb") as f:
            a = os.fstat(f.fileno())
            if small and a.st_size > 4 * 1024**2:
                continue
            copy = None
            if small:
                data = f.read()
            else:
                copy = clone_file(path, "file")
                if copy:
                    f2 = open(copy, "rb")
                    return f2, os.fstat(f2.fileno()).st_size, copy
                copy = FILE_COPY / "file"           # not on APFS
                with open(copy, "wb") as out:       # from the file already open: `path` may be another file by now
                    shutil.copyfileobj(f, out, 8 * 1024**2)
            b = os.fstat(f.fileno())
        got = len(data) if small else copy.stat().st_size
        if (a.st_size, a.st_mtime_ns) == (b.st_size, b.st_mtime_ns) and got == a.st_size:
            if small:
                return io.BytesIO(data), len(data), None
            return open(copy, "rb"), a.st_size, copy
        drop_clone(copy)
    raise OSError(errno.EBUSY, "the file keeps changing", path)


def stat_or_none(path: str) -> os.stat_result | None:
    """None only when the file is not there. A read error is an error: a journal that cannot be read must not look absent."""
    try:
        return os.stat(path)
    except OSError as ex:
        if ex.errno in (errno.ENOENT, errno.ENAMETOOLONG):
            return None
        raise


def is_sqlite(path: str) -> bool:
    """By name, or by a journal next to it (browsers name their databases without an extension)."""
    journal = lambda suf: (st := stat_or_none(path + suf)) and st.st_size > 0  # noqa: E731
    if not path.endswith((".sqlite", ".sqlite3", ".db")) and not journal("-wal") and not journal("-journal"):
        return False
    try:
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def sqlite_snapshot(src: str, dst: Path, mode: str = "ro") -> bool:
    """Consistent copy of a live SQLite database; gives up after 20 s if its app holds a lock."""
    try:
        s = sqlite3.connect(f"file:{urllib.parse.quote(src)}?mode={mode}", uri=True, timeout=5)
        d = sqlite3.connect(dst)
        state = {"deadline": time.monotonic() + 20, "remaining": None}

        def progress(status, remaining, total):
            # Give up only when no pages moved for 20 s (locked by its app), not on big databases.
            if state["remaining"] is None or remaining < state["remaining"]:
                state["remaining"] = remaining
                state["deadline"] = time.monotonic() + 20
            elif time.monotonic() > state["deadline"]:
                raise TimeoutError("sqlite busy")

        with d:
            s.backup(d, pages=8192, progress=progress)
        s.close()
        d.close()
        return True
    except (sqlite3.Error, TimeoutError) as ex:
        dst.unlink(missing_ok=True)
        if mode == "rw" and not re.search("malformed|not a database", str(ex)):
            raise OSError(errno.EIO, f"no snapshot of the database: {ex}", src) from ex
        return False


def locked_sqlite_snapshot(src: str, dst: Path) -> bool:
    """The same when its program never lets go of the database: clone it together with its journals, taken when none of
    them changes, and let SQLite put the clone in order. False: the database is damaged, so nothing better than a plain copy exists."""
    parts = ("", "-wal", "-journal")

    def look():
        found = [stat_or_none(src + x) for x in parts]
        return [st and (st.st_ino, st.st_size, st.st_mtime_ns) for st in found]

    try:
        for _ in range(10):
            before = look()
            clones = [clone_file(src + x, "db" + x) for x, was in zip(parts, before) if was]
            if all(clones) and look() == before:
                return sqlite_snapshot(str(FILE_COPY / "db"), dst, "rw")
            for x in parts:
                drop_clone(FILE_COPY / ("db" + x))
            time.sleep(0.2)
        raise OSError(errno.EBUSY, "the database keeps changing", src)
    finally:
        for x in (*parts, "-shm"):
            drop_clone(FILE_COPY / ("db" + x))


def esc(p: str) -> str:
    """Manifest is TSV: file names may contain tabs/newlines (seen in the wild)."""
    return p.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


def unesc(p: str) -> str:
    out, i = [], 0
    while i < len(p):
        c = p[i]
        if c == "\\" and i + 1 < len(p):
            out.append({"t": "\t", "n": "\n", "r": "\r", "\\": "\\"}.get(p[i + 1], p[i + 1]))
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def in_manifest(p: str) -> str:
    """A line that begins with # is a remark, so a file with such a name in the home folder itself becomes ./#name."""
    return esc(f"./{p}" if p.startswith("#") else p)


def manifest_path_for(archive: Path) -> Path:
    return archive.with_name(archive.name.replace(".tar.zst", ".files.tsv"))


def nfc(p: str) -> str:
    """Names are compared normalised: a restore may change their Unicode form."""
    return unicodedata.normalize("NFC", p)


@dataclass
class Saved:
    """What a manifest says about an archive (or, after with_changes, about an archive plus its changes)."""
    files: dict = field(default_factory=dict)     # normalised path -> (size, mtime_ns, kind, path in the archive, sha256, rights)
    dbs: dict = field(default_factory=dict)       # normalised path of a snapshotted database -> state of its sidecars then
    gone: list = field(default_factory=list)      # changes only: what the main archive has but the Mac no longer had
    main_bytes: int = -1                          # changes only: size of the main archive they belong to
    own_bytes: int = -1                           # size of the archive this manifest describes

    def with_changes(self, new: Saved) -> Saved:
        gone = {nfc(p) for p in new.gone}
        files = {**{k: v for k, v in self.files.items() if k not in gone}, **new.files}
        return Saved(files, {**{k: v for k, v in self.dbs.items() if k not in new.files}, **new.dbs})


def read_manifest(path: Path) -> Saved:
    m = Saved()
    with open(path, encoding="utf-8") as f:
        for line in f:
            c = line.rstrip("\n").split("\t")
            if c[0] == "# db":
                m.dbs[nfc(unesc(c[1]))] = c[2]
            elif c[0] == "# main archive":
                m.main_bytes = int(c[1])
            elif c[0] == "# this archive":
                m.own_bytes = int(c[1])
            elif line.strip() and not line.startswith("#"):
                p, size, mt, sha, kind = c[:5]
                p = unesc(p).removeprefix("./")
                if kind == "x":
                    m.gone.append(p)
                else:
                    m.files[nfc(p)] = (int(size), int(mt), kind, p, sha, int(c[5], 8) if len(c) > 5 else None)
    return m


def read_saved(u: Unit) -> tuple[Saved | None, Saved | None]:
    """What the disk holds of this part: (main archive, main archive with its changes applied)."""
    main, changes = DEST / u.archive_rel, DEST / u.changes_rel
    try:
        saved = read_manifest(manifest_path_for(main))
        size = main.stat().st_size
    except (ValueError, IndexError):
        return None, None
    except OSError:
        if really_there(manifest_path_for(main)) and really_there(main):
            raise                   # a dropout, not a missing file: DiskGuard repeats
        return None, None
    try:
        new = read_manifest(manifest_path_for(changes))
        if new.main_bytes == size and new.own_bytes == changes.stat().st_size:
            return saved, saved.with_changes(new)
    except (ValueError, IndexError):
        pass
    except OSError as ex:
        if not isinstance(ex, FileNotFoundError) or not main.exists():      # no changes is the usual case; no main archive: a dropout
            raise
    return saved, saved


def as_recorded(u: Unit, old: dict) -> bool:
    """The archives on the disk are the ones the index describes. They are not when power was lost between putting
    an archive in place and noting it: then nobody would ever check, repair or renew what lies there."""
    rec = old.get("changes")
    for a, size in ((u.archive_rel, main_bytes(old)), (u.changes_rel, rec["bytes_archive"] if rec else None)):
        arc = DEST / a
        if size is None:
            if arc.exists():
                return False
        elif not really_there(arc) or arc.stat().st_size != size or not really_there(manifest_path_for(arc)):
            return False
    return True


@dataclass
class Diff:
    """How the files on the Mac differ from a saved copy."""
    saved: Saved
    changed: list = field(default_factory=list)   # entries that are new or different
    same: set = field(default_factory=set)        # normalised paths whose saved copy is still right
    gone: list = field(default_factory=list)      # normalised paths that are no longer on the Mac
    main_bytes: int = 0                           # size of the main archive the changes are counted from


def database_of(p: str) -> str:
    return next((p[:-len(x)] for x in SIDECARS if p.endswith(x)), p)


def sidecar_states(entries: list) -> dict[str, str]:
    """Database -> size and date of its non-empty -wal/-journal. With a -wal the newest rows are only there: the
    database file itself keeps its size and date."""
    out: dict[str, str] = {}
    for e in entries:
        if e.kind == "f" and e.size and e.arc.endswith(SIDECARS):
            arc = nfc(e.arc)
            db = database_of(arc)
            out[db] = f"{out.get(db, '')}{arc[len(db):]}:{e.size}:{e.mtime_ns} "
    return out


def link_hash(target: str) -> str:
    return hashlib.sha256(os.fsencode(target)).hexdigest()


def same_content(path: str, sha: str) -> bool:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for b in iter(lambda: f.read(4 * 1024 * 1024), b""):
                PACE.checkpoint()
                h.update(b)
    except OSError:
        return False
    return h.hexdigest() == sha


def compare(u: Unit, saved: Saved, now: Saved | None = None, old: dict | None = None) -> Diff:
    """A file is the same when its size, date and rights are. After a restore from the archives dates lose their last
    digits (tar keeps them as floats), so a microsecond of difference is ignored.
    With `now` (the main archive with its changes) also finds contents changed by a program that puts the date back:
    whatever was touched after `same_until`, when a look at the Mac began that found everything outside the changes equal to
    the main archive, is read; so is what could not be read then (`not_compared`).
    That is much on a Mac that was itself restored a short time ago, but only once and nothing is written."""
    since, doubt = (old or {}).get("same_until", 0) if now else math.inf, set((old or {}).get("not_compared", ()) if now else ())
    doubt_dirs = tuple(p + "/" for p in doubt)
    d = Diff(saved)
    side = sidecar_states(u.entries)
    here, touched = set(), set()      # touched: files whose database/sidecar neighbours must be saved together with them
    for e in u.entries:
        if e.kind == "d":
            continue
        arc = nfc(e.arc)
        here.add(arc)
        db = database_of(arc)
        w = saved.files.get(arc)
        if db != arc and not w and saved.files.get(db, (0, 0, ""))[2] == "s":
            continue                  # part of the snapshot; its state is compared with the database
        settled = e.ctime_ns <= since * 1e9 and arc not in doubt and not arc.startswith(doubt_dirs)
        ok = w is not None and e.kind != "g" and (e.kind == "l") == (w[2] == "l") and abs(w[1] - e.mtime_ns) <= 1000
        if ok and w[2] == "s":
            ok = side.get(arc, "") == saved.dbs.get(arc, "")
        elif ok and e.kind == "f":
            ok = w[0] == e.size
        if ok and e.kind == "l":
            ok = settled if w[4] == "-" else w[4] == link_hash(e.link)     # "-": the first engines
        elif ok:
            ok = w[5] in (None, e.mode & 0o7777)
        if ok and now:
            ok = now.files.get(arc) == w and (w[2] != "f" or settled or same_content(e.path, w[4]))
        if ok:
            d.same.add(arc)
        else:
            touched.add(db)
    d.gone = [p for p in saved.files if p not in here]
    touched.update(database_of(p) for p in d.gone)
    for e in u.entries:
        if e.kind != "d" and database_of(nfc(e.arc)) in touched:
            d.changed.append(e)
            d.same.discard(nfc(e.arc))
    return d


def look_at_saved(u: Unit, old: dict) -> bool:
    """True when every file still is as it was saved, although the fingerprint differs (dates after a restore).
    Otherwise estimates how much there is to write."""
    if not as_recorded(u, old):
        return False
    main, now = read_saved(u)
    if not main:
        return False
    d = compare(u, now)
    if not d.changed and not d.gone:
        return True
    d = compare(u, main)
    if worth_adding(u, old, d):
        u.todo_bytes = sum(e.size for e in d.changed)
    return False


def main_bytes(rec: dict) -> int:
    return rec.get("main_bytes") or rec.get("bytes_archive") or 0


def worth_adding(u: Unit, old: dict | None, d: Diff) -> bool:
    """Write only the changes next to the main archive, or the whole part again?
    The changes are always counted from the main archive, so restoring never takes more than two archives, but the
    same changes are written again every day. When that has cost as much as the main archive itself, a new main
    archive is due: this keeps the total close to the least possible whatever the pace of changes."""
    size = main_bytes(old or {})
    if not old or not old.get("verify_ok") or u.generated or size < SMALL_ARCHIVE:
        return False
    total = sum(v[0] for v in d.saved.files.values())
    useless = total - sum(d.saved.files[p][0] for p in d.same)     # replaced or deleted since: dead weight on the disk
    cost = sum(e.size for e in d.changed) * min(1.0, size / max(total, 1))
    return cost <= CHANGES_MAX * size and useless <= total / 2 and old.get("changes_written", 0) + cost <= size


def why_keep(u: Unit, old: dict | None, now: Saved, closed: list) -> str:
    """Much of the part has disappeared from the Mac (reinstall, accident), or a git repository in it broke there.
    `closed` files are there, only not readable."""
    aside = u.moved.union(closed)
    files = {p: v for p, v in now.files.items() if p not in aside}
    here = {nfc(e.arc): e.size for e in u.entries if nfc(e.arc) not in u.vanished}
    lost = sum(1 for p in files if p not in here)
    size = sum(n for p, n in here.items() if p not in aside)
    if lost > 0.2 * len(files) or (files and size < 0.5 * sum(v[0] for v in files.values())):
        return f"{lost} of {len(files)} files are gone from the Mac"
    if u.git_damaged and not (old or {}).get("git_damaged"):
        return "a git repository is damaged on the Mac"      # once: the next old version is damaged as well
    return ""


class Unreadable(Exception):
    """A file that is in the backup cannot be read now. A new archive without it would destroy its last copy."""
    def __init__(self, paths: list):
        self.paths = paths
        super().__init__(f"no access to {paths[0]}" + (f" and {len(paths) - 1} more" if paths[1:] else "") + "; the earlier copy is kept")


def can_read(path) -> bool:
    try:
        with open(path, "rb") as f:
            f.read(1)
        return True
    except OSError as ex:
        return ex.errno in (errno.ENOENT, errno.EISDIR)      # gone is not "no access"


def readable_again(rec: dict) -> bool:
    """A file that could not be read when its part was saved: its size and date, all the scan sees, need not change."""
    return any(os.path.lexists(HOME / p) and can_read(HOME / p) for p in rec.get("unreadable", ()))


def cannot_read(u: Unit, old: dict | None, saved: Saved) -> list[str]:
    """Files of a saved copy that are still on the Mac but cannot be read (rights, access to the folder)."""
    suspects = {nfc(p) for p in (old or {}).get("unreadable", ())}
    u.unread |= {nfc(e.arc) for e in u.entries if e.kind == "f" and not e.frozen
                 and (not os.access(e.path, os.R_OK) or nfc(e.arc) in suspects) and not can_read(e.path)}
    closed = tuple(p + "/" for p in u.unread)
    return [p for p in saved.files if p in u.unread or p.startswith(closed)] if u.unread else []


def paths_gone(d: Diff) -> list[str]:
    return [d.saved.files[k][3] for k in d.gone]


def came_back(u: Unit, old: dict) -> str:
    """The changes list a file as deleted, but it is on the Mac again, only not as a part of the backup (see left_out).
    Nothing else need have changed, so this is looked at before a part counts as unchanged."""
    if not (old.get("changes") or {}).get("deleted"):
        return ""
    try:
        gone = read_manifest(manifest_path_for(DEST / u.changes_rel)).gone
    except (ValueError, IndexError):
        return "the list of files is damaged"
    return left_out(u, [p for p in gone if not p.endswith("/")])


def left_out(u: Unit, gone: list[str]) -> str:
    """Of paths that the main archive has and the part has not: a file that is still on the Mac but no longer in this part: grown too large, excluded in the
    settings, moved to another part. Listed as deleted it would be removed from the Mac by a restore, and not listed
    it would be replaced by the old copy; only a new main archive without it is right. Returns such a file or ""."""
    excluded = tuple(x.rstrip("/") for x in u.exclude_rel)
    inside_git = tuple(rel(Path(g)) + "/" for g in u.git_dirs)
    home, names = os.path.realpath(HOME), {}
    for p in gone:
        k = nfc(p)
        if k in u.moved or k in u.unread or p.endswith(SIDECARS):
            continue
        if p.startswith(inside_git) and not any(p == x or p.startswith(x + "/") for x in excluded):
            continue                # git folders are taken whole: it was there a moment ago and git removed or renewed it
        folder, name = os.path.split(p)
        if folder not in names:     # through a link it is another folder; and "Name" is not "name"
            here = os.path.realpath(HOME / folder) == os.path.normpath(os.path.join(home, folder))
            try:
                names[folder] = {nfc(n) for n in os.listdir(HOME / folder)} if here else set()
            except OSError:
                names[folder] = set()
        if nfc(name) in names[folder] and not (HOME / p).is_dir():
            return p
    return ""


def choose_changes(u: Unit, old: dict | None, force: bool, log: Log) -> Diff | None:
    """What to add next to the main archive, or None: write the part whole."""
    u.last_copies = set()
    main, now = read_saved(u)
    if not main:
        return None
    size = (DEST / u.archive_rel).stat().st_size
    intact = bool(old and old.get("verify_ok")) and size == main_bytes(old)
    closed = cannot_read(u, old, now)
    in_changes = {p for p, v in now.files.items() if v != main.files.get(p)}
    u.keep_why = why_keep(u, old, now, closed)
    if closed and intact:
        if not u.big_of and not u.keep_why and not in_changes.intersection(closed):
            d = compare(u, main, now, old)      # the main archive has their only copies: it stays, whatever that costs
            d.main_bytes = size
            if not left_out(u, paths_gone(d)):
                u.last_copies = in_changes
                return d
        raise Unreadable(closed)
    if closed and not u.keep_why:
        u.keep_why = f"no access to {closed[0]}"
    if u.keep_why:
        return None
    u.last_copies = set(now.files)
    if force or not intact:
        return None
    if not worth_adding(u, old, compare(u, main)):       # before reading anything
        return None
    d = compare(u, main, now, old)
    d.main_bytes = size
    if not worth_adding(u, old, d):
        return None
    out = left_out(u, paths_gone(d))
    if out:
        log.event("info", unit=u.id, message=f"{out} is on the Mac but no longer backed up; writing the part whole")
        return None
    u.last_copies = in_changes
    checked, differ = compare_with_originals([main.files[p] for p in d.same])
    if differ:
        log.event("warn", unit=u.id, message=f"{differ} of {checked} files changed without a new date; writing the part whole")
        u.last_copies = set(now.files)
        return None
    return d


def split_big_files(units: list[Unit], idx: dict, guard: DiskGuard | None = None):
    """A huge file that keeps changing (a database) would be written again with every change around it.
    It becomes a part of its own, written at most once in big_file_days, and stays one from then on."""
    limit = float(CFG["big_file_gb"]) * 1024**3
    if not limit:
        return
    known: dict[str, set] = {}
    for rec in idx["units"].values():
        if rec.get("big_of"):
            known.setdefault(rec["big_of"], set()).add(rec["path"])
    out = []
    for u in units:
        out.append(u)
        inside_git = tuple(g + "/" for g in u.git_dirs)
        big = [e for e in u.entries if e.kind == "f" and (e.size >= limit or e.arc in known.get(u.id, ()))
               and not e.path.startswith(inside_git) and not e.arc.endswith(SIDECARS)]
        if any(e.arc not in known.get(u.id, ()) for e in big):
            look = lambda: read_saved(u)[1] if disk_ok() else None  # noqa: B023, E731
            now = guard.run(look) if guard else look()
            changed = {e.arc for e in compare(u, now or Saved()).changed}
            big = [e for e in big if e.arc in changed or e.arc in known.get(u.id, ())]
        for e in big:
            name = os.path.basename(e.arc)
            b = Unit(f"{u.id}+{slug(name)}-{hashlib.sha256(nfc(e.arc).encode()).hexdigest()[:6]}", u.layer,
                     f"{u.title}: {name}", [Path(e.path)], media_rule=False, big_of=u.id, like=idx["units"].get(u.id))
            scan_unit(b, None)
            out.append(b)
            u.moved |= {nfc(e.arc + x) for x in ("", *SIDECARS)}
            u.exclude_rel = u.exclude_rel | {e.arc + x for x in ("", *SIDECARS)}
        if big:
            u.entries = [e for e in u.entries if e.arc not in u.exclude_rel]
            sum_up(u)
    units[:] = out


def copy_to_disk(src: Path, dst: Path, guard: DiskGuard) -> str:
    """Copy in flushed steps, continuing after a dropout from the last flushed byte.
    Returns the SHA-256 of what is really on the disk (read back past the Mac's cache)."""
    safe = pos = 0
    h = hashlib.sha256()

    def write():
        nonlocal safe
        if safe and (not dst.exists() or dst.stat().st_size < safe):
            safe = 0
        dst.parent.mkdir(parents=True, exist_ok=True)
        with open(src, "rb") as fi, open(dst, "r+b" if safe else "wb") as fo:
            fi.seek(safe)
            fo.seek(safe)
            fo.truncate()
            for b in iter(lambda: fi.read(COPY_STEP), b""):
                PACE.checkpoint()
                fo.write(b)
                full_sync(fo)
                safe += len(b)
                guard.progress()

    def read_back():
        nonlocal pos
        with open(dst, "rb") as f:
            fcntl.fcntl(f.fileno(), fcntl.F_NOCACHE, 1)
            f.seek(pos)
            for b in iter(lambda: f.read(8 * 1024**2), b""):
                PACE.checkpoint()
                h.update(b)
                pos += len(b)
                guard.progress()

    guard.run(write)
    guard.run(read_back)
    return h.hexdigest()


def kept_name(uid: str) -> Path:
    return DEST / "kept" / f"{uid}.{dt.datetime.now().strftime('%Y-%m-%dT%H-%M-%S')}.tar.zst"


def with_changes_and_lists(archive: Path) -> list[Path]:
    """The files of a saved part in the order they are moved: see mend_moves."""
    changes = archive.with_name(archive.name.removesuffix(".tar.zst") + f"{CHANGES}.tar.zst")
    return [changes, manifest_path_for(changes), archive, manifest_path_for(archive)]


def set_aside(uid: str, keep: Path):
    keep.parent.mkdir(parents=True, exist_ok=True)
    for a, b in zip(with_changes_and_lists(DEST / f"archives/{uid}.tar.zst"), with_changes_and_lists(keep)):
        if a.exists() and not b.exists():
            os.utime(a)               # kept/ is pruned by age since it was set aside
            os.replace(a, b)


def mend_moves(log: Log):
    """Power was lost in the middle of set_aside or of a replacement. Changes that went to kept/ without their main archive
    go back, a list left behind follows its archive."""
    kept, archives = DEST / "kept", DEST / "archives"
    n = 0
    for p in kept.rglob("*.*T*-*-*") if kept.is_dir() else []:
        m = re.fullmatch(rf"(.+)\.(\d{{4}}-\d\d-\d\dT\d\d-\d\d-\d\d)({re.escape(CHANGES)})?(\.tar\.zst|\.files\.tsv)", p.name)
        if not m or p.name.startswith("._"):
            continue
        uid = (p.parent / m[1]).relative_to(kept)
        main, kept_main = archives / f"{uid}.tar.zst", p.with_name(f"{m[1]}.{m[2]}.tar.zst")
        if m[3] and not kept_main.exists() and main.exists():
            back = archives / f"{uid}{m[3]}{m[4]}"
            if not back.exists():
                os.replace(p, back)
                n += 1
        elif not m[3] and m[4] == ".tar.zst" and not main.exists():
            a, b = manifest_path_for(main), manifest_path_for(p)
            if a.exists() and not b.exists():
                os.replace(a, b)
                n += 1
    for tmp in archives.rglob("*.files.tsv.tmp") if archives.is_dir() else []:
        arc = tmp.with_name(tmp.name.replace(".files.tsv.tmp", ".tar.zst"))
        try:
            if not arc.with_name(arc.name + ".part").exists() and read_manifest(tmp).own_bytes == arc.stat().st_size:
                os.replace(tmp, manifest_path_for(arc))
                n += 1
        except (FileNotFoundError, ValueError, IndexError):
            pass                      # half-written: cleanup_leftovers removes it
    if n:
        log.event("info", message=f"finished {n} moves that a loss of power had interrupted")


def big_parts_on_disk() -> dict[str, list[str]]:
    """Part -> parts of its big files, as they lie on the disk: a restore of the part unpacks them all."""
    out: dict[str, list[str]] = {}
    root = DEST / "archives"
    for p in sorted(root.rglob("*+*.tar.zst")) if root.is_dir() else []:
        uid = str(p.relative_to(root)).removesuffix(".tar.zst")
        if not uid.endswith(CHANGES) and not p.name.startswith("._"):
            out.setdefault(uid.split("+")[0], []).append(uid)
    return out


def source_of(u: Unit) -> str:
    return ", ".join(str(p) for p in u.items[:5]) + (" …" if len(u.items) > 5 else "")


def superseded(idx: dict, units: list[Unit]) -> list[str]:
    """Parts that are no longer made and not needed either: all their files that are still on the Mac are in other parts now.
    So it is after a change of `split_dirs`, when a folder's name changes in case only, or when of "my app" and "my_app" one is
    gone and the other gets its plain id back. An archive with anything else (a deleted folder, an excluded one, one that is a link
    to another disk now, a single video that is skipped today) may be the last copy and stays."""
    low = lambda p: nfc(p).casefold()  # noqa: E731
    present, elsewhere, out = {u.id for u in units}, None, []
    for uid, rec in idx["units"].items():
        if uid in present or uid.startswith(("media/", "keys/")) or not rec.get("source"):
            continue
        main, now = read_saved(Unit(uid, "", "", []))
        here = [v[3] for v in {**main.files, **now.files}.values() if os.path.lexists(HOME / v[3])] if main else []
        if here and elsewhere is None:
            elsewhere = {low(e.arc) for u in units if u.layer != "keys" for e in u.entries}
        if here and all(low(p) in elsewhere for p in here):
            out.append(uid)
    return out


def retire_part(uid: str, unread: set, keep: Path, idx: dict, present: set, log: Log):
    """An archive that no part needs any more: a big file that was deleted, replaced by a link, excluded, or belongs to its part
    again (big_file_gb), or see superseded(). A restore would bring old files back over the right ones: off to kept/."""
    arc = DEST / f"archives/{uid}.tar.zst"
    for x in present:
        if x.casefold() == uid.casefold() and arc.exists() and (DEST / f"archives/{x}.tar.zst").samefile(arc):
            idx["units"].pop(uid, None)         # "app" is called "App" now: on most disks its new archive is this very file
            save_index(idx)
            return
    try:
        paths = [nfc(v[3]) for v in read_manifest(manifest_path_for(arc)).files.values()]
    except (FileNotFoundError, ValueError, IndexError):
        paths = []
    closed = tuple(p + "/" for p in unread)
    if any(p in unread or p.startswith(closed) for p in paths):
        return                        # it is there, only not readable now
    set_aside(uid, keep)
    idx["units"].pop(uid, None)
    save_index(idx)
    log.event("info", unit=uid, message=f"no longer needed; previous version kept: {keep.relative_to(DEST)}")


def publish(u: Unit, res: dict, diff: Diff | None, guard: DiskGuard, log: Log) -> tuple[bool, str]:
    """Put the checked new archive in place: the whole part instead of the old one and its changes, or only the changes.
    When much of the part has disappeared from the Mac (see why_keep), the old version moves to kept/ instead of being lost.
    Every step may be repeated after a dropout, so each one first looks at what is already done."""
    out = DEST / (u.changes_rel if diff else u.archive_rel)
    man = manifest_path_for(out)
    changes = DEST / u.changes_rel
    part, part_man = out.with_name(out.name + ".part"), man.with_suffix(".tsv.tmp")
    keep = None
    if u.keep_why and not diff:
        keep = kept_name(u.id)

    def swap():
        if keep:
            set_aside(u.id, keep)
        # Archive first: if we die in between, the old manifest no longer matches and the part is redone.
        if part.exists():
            os.replace(part, out)
        if part_man.exists():
            os.replace(part_man, man)
        if not diff:                  # they belonged to the previous main archive (and restore.sh would ignore them)
            changes.unlink(missing_ok=True)
            manifest_path_for(changes).unlink(missing_ok=True)
        with open(out, "rb") as f:
            full_sync(f)              # makes the renames above permanent too
        return out.stat().st_size == res["bytes_archive"] and man.exists()

    if res["part"] != part:           # built on the Mac, perhaps for hours: others may have filled the disk since
        check_room(u.id, res["bytes_archive"], guard)
    for _ in range(3):
        if res["part"] != part and copy_to_disk(res["part"], part, guard) != res["archive_sha256"]:
            continue
        if res["part_manifest"] != part_man:
            want = hashlib.sha256(res["part_manifest"].read_bytes()).hexdigest()
            if copy_to_disk(res["part_manifest"], part_man, guard) != want:
                continue
        if guard.run(swap, finish=True):
            if keep:
                path = keep.relative_to(DEST)
                log.event("info", unit=u.id, message=f"{u.keep_why}; previous version kept: {path}")
                log.say(f"KEPT {u.id}: {u.keep_why}, previous version -> {path}")
            return True, ""
    return False, "archive on disk differs from what was written"


def drop_part(u: Unit):
    for out in (DEST / u.archive_rel, DEST / u.changes_rel):
        out.with_name(out.name + ".part").unlink(missing_ok=True)
        manifest_path_for(out).with_suffix(".tsv.tmp").unlink(missing_ok=True)


def prune_kept(log: Log):
    root = DEST / "kept"
    for p in sorted(root.rglob("*.tar.zst")) if root.is_dir() else []:
        main = p.with_name(p.name.replace(f"{CHANGES}.tar.zst", ".tar.zst"))
        if main != p and main.exists():
            continue                  # goes together with its main archive
        if time.time() - p.stat().st_mtime > KEPT_DAYS * 86400:
            for f in with_changes_and_lists(p) if main == p else [p, manifest_path_for(p)]:
                f.unlink(missing_ok=True)
            log.say(f"Removed kept version older than {KEPT_DAYS} days: {p.relative_to(DEST)}")


class NoRoom(Exception):
    def __init__(self, unit: str, short: int):
        self.short = short            # bytes missing on the backup disk
        super().__init__(T("low_space", u=unit))


def check_room(uid: str, size: int, guard: DiskGuard):
    short = size + MIN_FREE_BYTES - guard.run(lambda: shutil.disk_usage(DISK).free)
    if short > 0:
        raise NoRoom(uid, short)


def space_needed(u: Unit, old: dict | None, entries: list) -> tuple[int, int]:
    """Free space needed for the new archive (last ratio + 15%) and, only where it is built, for the largest
    database snapshot. A wrong guess is safe: a full disk fails only this part."""
    ratio, old = 1.0, old or u.like
    if old and old.get("bytes_raw") and old.get("bytes_archive"):
        ratio = min(1.0, old["bytes_archive"] / old["bytes_raw"] * 1.15)
    snap = max((e.size for e in entries if e.kind == "f" and e.path.endswith((".sqlite", ".sqlite3", ".db"))), default=0)
    return int(sum(e.size for e in entries) * ratio), snap


def build_part(u: Unit, old: dict | None, force: bool, status: Status, guard: DiskGuard, log: Log) -> tuple[dict, Diff | None, bool, str]:
    """Write the new archive (the whole part or only its changes) and check it. Normally on the Mac, where a dropout
    of the disk cannot touch it; straight on the disk only when the Mac is short of space."""
    def build(part: Path, part_manifest: Path, staging: Path):
        for d in (part.parent, staging):
            d.mkdir(parents=True, exist_ok=True)
        status.set(phase="archive", message=T("compress", t=u.title))
        res = archive_unit(u, entries, diff, status, part, part_manifest, staging)
        status.set(phase="verify", message=T("verify", t=u.title))
        ok, note, sha_read = verify_archive(part, part_manifest, status)
        if ok and sha_read != res["archive_sha256"]:
            ok, note = False, "archive on disk differs from what was written"
        return res, ok, note

    try:
        git_notes = freeze_git_dirs(u)
        diff = guard.run(lambda: choose_changes(u, old, force, log))
        entries = u.entries
        if diff:                      # all folders: they weigh nothing, and new empty ones or new dates are not lost
            changed = {id(e) for e in diff.changed}
            entries = [e for e in u.entries if e.kind == "d" or id(e) in changed]
        planned, u.todo_bytes = u.todo_bytes, sum(e.size for e in entries)
        status.set(bytes_total=status.d["bytes_total"] + 2 * (u.todo_bytes - planned))
        res, ok, note = build_somewhere(u, diff, space_needed(u, old, entries), build, guard, log)
        if u.vanished and not u.keep_why:
            now = guard.run(lambda: read_saved(u))[1]
            why = now and why_keep(u, old, now, cannot_read(u, old, now))
            if why:
                raise RuntimeError(f"{why}, and it happened during the backup; the earlier copy is kept, the next run looks again")
    finally:
        shutil.rmtree(GIT_COPY, ignore_errors=True)
    res["warnings"][:0] = git_notes
    return res, diff, ok, note


def build_somewhere(u: Unit, diff: Diff | None, need: tuple[int, int], build, guard: DiskGuard, log: Log) -> tuple[dict, bool, str]:
    archive, snapshot = need
    if CFG["stage_on_mac"] and shutil.disk_usage(STATE).free > archive + snapshot + MAC_RESERVE_BYTES:
        check_room(u.id, archive, guard)       # snapshots of databases stay on the Mac
        STAGING.mkdir(mode=0o700, exist_ok=True)
        try:
            return build(STAGING / "part.tar.zst", STAGING / "part.files.tsv", STAGING)
        except OSError as ex:
            if ex.errno != errno.ENOSPC:
                raise
            log.say(f"{u.id}: the Mac ran out of space, writing straight to the disk")
    check_room(u.id, archive + snapshot, guard)
    out = DEST / (u.changes_rel if diff else u.archive_rel)
    with PACE.using_disk():
        return guard.run(lambda: build(out.with_name(out.name + ".part"), manifest_path_for(out).with_suffix(".tsv.tmp"), DEST / ".staging"))


def no_longer_there(u: Unit, diff: Diff, packed: set, unreadable: set) -> list[str]:
    """Paths of the main archive that a restore must remove: files deleted on the Mac, then folders left without files
    (with a "/" at the end, deepest first). Without this, old git references or a stale -wal would come back to life.
    What is still there but could not be read is not in the list: its older copy is better than none."""
    unreadable = unreadable | u.unread | {p for p in u.vanished if not p.endswith(SIDECARS)}      # perhaps for a moment only
    closed = tuple(p + "/" for p in unreadable)
    gone = [v[3] for p, v in diff.saved.files.items()
            if p not in diff.same and p not in packed and p not in unreadable and not p.startswith(closed)]
    dirs_now, dirs_gone = {nfc(e.arc) for e in u.entries if e.kind == "d"}, set()
    for p in gone:
        while "/" in p:
            p = p.rsplit("/", 1)[0]
            if p in dirs_gone or nfc(p) in dirs_now or (os.path.isdir(HOME / p) and not os.path.islink(HOME / p)):
                break
            dirs_gone.add(p)
    return gone + [p + "/" for p in sorted(dirs_gone, key=lambda p: (-p.count("/"), p))]


def archive_unit(u: Unit, entries: list, diff: Diff | None, status: Status, part: Path, part_manifest: Path, staging: Path) -> dict:
    t0 = time.time()
    proc = subprocess.Popen([ZSTD, *ZSTD_LEVEL_ARGS, "-T0", "-q", "-c"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    arch_hash = hashlib.sha256()
    written = [0]
    drain_error = []

    def drain():
        try:
            with open(part, "wb") as fo:
                while True:
                    b = proc.stdout.read(4 * 1024 * 1024)
                    if not b:
                        break
                    arch_hash.update(b)
                    fo.write(b)
                    written[0] += len(b)
                fo.flush()
                os.fsync(fo.fileno())
        except OSError as ex:
            drain_error.append(ex)
            proc.kill()

    th = threading.Thread(target=drain, daemon=True)
    th.start()
    manifest, snapshotted, warnings = [], set(), []
    packed, unreadable = set(), set()
    side = sidecar_states(entries)
    try:
        with tarfile.open(fileobj=proc.stdin, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            for e in entries:
                PACE.checkpoint()
                ti = tarfile.TarInfo(e.arc)
                ti.mode = e.mode & 0o7777
                ti.mtime = e.mtime_ns / 1e9
                if e.kind == "d":
                    ti.type = tarfile.DIRTYPE
                    tar.addfile(ti)
                    continue
                if e.kind == "l":
                    ti.type = tarfile.SYMTYPE
                    ti.linkname = e.link
                    tar.addfile(ti)
                    manifest.append(f"{in_manifest(e.arc)}\t0\t{e.mtime_ns}\t{link_hash(e.link)}\tl")
                    packed.add(nfc(e.arc))
                    continue
                if e.kind == "g":
                    data = u.generated[e.arc]
                    ti.size = len(data)
                    ti.mtime = time.time()
                    r = HashingReader(io.BytesIO(data), len(data), status)
                    tar.addfile(ti, r)
                    manifest.append(f"{in_manifest(e.arc)}\t{len(data)}\t0\t{r.h.hexdigest()}\tg")
                    continue
                if database_of(e.path) in snapshotted:
                    continue
                src, kind, snap = e.path, "f", None
                if is_sqlite(e.path) and not e.frozen:
                    snap = staging / "snapshot.db"        # a short name: SQLite adds to it
                    if sqlite_snapshot(e.path, snap) or locked_sqlite_snapshot(e.path, snap):
                        src, kind = str(snap), "s"
                        snapshotted.add(e.path)
                    else:
                        snap = None
                        warnings.append(f"{e.arc}: SQLite cannot read this database, copied as it is")
                try:
                    if e.frozen or snap:
                        f, clone = open(src, "rb"), None
                        size = os.fstat(f.fileno()).st_size
                    else:
                        f, size, clone = open_steady(src)
                    try:
                        ti.size = size
                        r = HashingReader(f, size, status)
                        tar.addfile(ti, r)
                    finally:
                        f.close()
                        drop_clone(clone)
                    if r.short and e.frozen:
                        raise GitCopyError(e.frozen, f"{e.arc} changed in the frozen copy")
                    if r.short:
                        raise OSError(errno.EIO, "the copy is shorter than the file", e.path)
                    manifest.append(f"{in_manifest(e.arc)}\t{size}\t{e.mtime_ns}\t{r.h.hexdigest()}\t{kind}\t{e.mode & 0o7777:o}")
                    packed.add(nfc(e.arc))
                    if kind == "s" and side.get(nfc(e.arc)):
                        manifest.append(f"# db\t{esc(e.arc)}\t{side[nfc(e.arc)]}")
                except OSError as ex:
                    if isinstance(ex, BrokenPipeError) or ex.errno in (errno.EBUSY, errno.ENOSPC, errno.EIO):
                        raise
                    if e.frozen:
                        raise GitCopyError(e.frozen, f"{e.arc}: {ex.strerror}") from ex
                    if u.big_of:
                        raise         # an archive without its only file would replace a good one
                    if not isinstance(ex, FileNotFoundError):
                        unreadable.add(nfc(e.arc))
                        if nfc(e.arc) in u.last_copies:
                            raise Unreadable([e.arc]) from ex
                    if isinstance(ex, PermissionError):
                        warnings.append(f"{e.arc}: No access ({ex.strerror}) / Нет доступа")
                    elif isinstance(ex, FileNotFoundError):
                        u.vanished.add(nfc(e.arc))
                        warnings.append(f"{e.arc}: disappeared while being copied")
                    elif src == e.path:
                        warnings.append(f"{e.arc}: {ex.strerror}")
                    else:
                        raise
                finally:
                    if snap:
                        try:
                            snap.unlink()
                        except OSError:
                            pass
        proc.stdin.close()
        while th.is_alive():
            th.join(0.5)
            if CANCEL.on:
                raise Cancelled()
        if drain_error:
            raise drain_error[0]
        if proc.wait() != 0:
            raise RuntimeError(f"zstd exited with code {proc.returncode}")
    except BaseException as ex:
        try:
            proc.kill()
        except OSError:
            pass
        th.join(timeout=5)
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(ex, BrokenPipeError) and drain_error:
            raise drain_error[0]      # the pipe broke because writing the archive failed: that is the reason
        raise
    gone = no_longer_there(u, diff, packed, unreadable) if diff else []
    manifest += [f"{in_manifest(p)}\t0\t0\t-\tx" for p in gone]
    with open(part_manifest, "w", encoding="utf-8") as f:
        f.write("# path\tsize\tmtime_ns\tsha256\tkind(f=file,s=sqlite snapshot,l=symlink,g=generated,x=deleted since the main archive)\trights\n")
        f.write(f"# this archive\t{written[0]}\n")
        if diff:
            f.write(f"# main archive\t{diff.main_bytes}\n")
        f.write("\n".join(manifest) + "\n")
        f.flush()
        os.fsync(f.fileno())
    return {"part": part, "part_manifest": part_manifest, "unreadable": sorted(unreadable), "bytes_archive": written[0], "archive_sha256": arch_hash.hexdigest(),
            "files": sum(1 for x in manifest if x[0] != "#") - len(gone), "deleted": len(gone), "seconds": round(time.time() - t0, 1), "warnings": warnings}


def verify_archive(archive: Path, manifest_path: Path, status: Status | None, spot_check: int = 25) -> tuple[bool, str, str]:
    """Decompress the archive and hash every member; compare with the manifest.
    Then compare up to `spot_check` unchanged files with the originals on the Mac."""
    try:
        want = {v[3]: v for v in read_manifest(manifest_path).files.values()}
    except (ValueError, IndexError):
        return False, "the list of files is damaged", ""
    proc = subprocess.Popen([ZSTD, "-dc", "--long=27", "-q"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    fh = hashlib.sha256()
    feed_error = []

    def feed():
        try:
            with open(archive, "rb") as f:
                while True:
                    b = f.read(4 * 1024 * 1024)
                    if not b:
                        break
                    fh.update(b)
                    proc.stdin.write(b)
        except BrokenPipeError:
            pass
        except OSError as ex:
            feed_error.append(ex)
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    th = threading.Thread(target=feed, daemon=True)
    th.start()
    seen, bad = set(), []
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            for m in tar:
                if m.isdir():
                    continue
                if m.issym():
                    seen.add(m.name)
                    w = want.get(m.name)
                    if not w or w[4] not in ("-", link_hash(m.linkname)):
                        bad.append(m.name)
                    continue
                f = tar.extractfile(m)
                h = hashlib.sha256()
                n = 0
                while True:
                    PACE.checkpoint()
                    b = f.read(4 * 1024 * 1024)
                    if not b:
                        break
                    h.update(b)
                    n += len(b)
                    if status:
                        status.add_bytes(len(b))
                seen.add(m.name)
                w = want.get(m.name)
                if not w or w[4] != h.hexdigest() or w[0] != n:
                    bad.append(m.name)
        while proc.stdout.read(1024 * 1024):      # the padding after the last file: closed too early, zstd would die of it
            pass
    except (tarfile.TarError, OSError, EOFError) as ex:
        proc.kill()
        th.join(timeout=5)
        if feed_error:
            raise feed_error[0]       # the file could not be read (dropout), which says nothing about the archive
        return False, f"archive unreadable: {ex}", ""
    except BaseException:             # stopped, or the disk is gone: zstd and feed() may be blocked on full pipes
        proc.kill()
        th.join(timeout=5)
        raise
    finally:
        proc.stdout.close()
        if proc.poll() is None and sys.exc_info()[0]:
            proc.wait()
    th.join()
    rc = proc.wait()
    if feed_error:
        raise feed_error[0]
    if rc != 0:
        return False, f"zstd -d returned {rc}", fh.hexdigest()
    missing = [p for p in want if p not in seen]
    if bad or missing:
        return False, f"{len(bad)} mismatched, {len(missing)} missing: {(bad + missing)[:3]}", fh.hexdigest()
    checked, mism = compare_with_originals(list(want.values()), spot_check)
    if mism:
        return False, f"compared with originals: {mism} of {checked} differ", fh.hexdigest()
    return True, f"{len(seen)} files identical byte for byte; {checked} compared with originals", fh.hexdigest()


def compare_with_originals(files: list, spot_check: int = 25) -> tuple[int, int]:
    """Hash up to `spot_check` random files (rows of Saved.files) that look unchanged on the Mac: (compared, different)."""
    checked = mism = 0
    for s, mt, k, p, sha, _ in random.sample(files, len(files)):
        if checked >= spot_check:
            break
        src = HOME / p
        if k != "f" or s > 512 * 1024**2:
            continue
        h = hashlib.sha256()
        try:
            st = os.stat(src)
            if st.st_size != s or st.st_mtime_ns != mt:
                continue
            with open(src, "rb") as f:
                for b in iter(lambda: f.read(4 * 1024 * 1024), b""):
                    PACE.checkpoint()
                    h.update(b)
                now = os.fstat(f.fileno())
            if (now.st_size, now.st_mtime_ns) != (s, mt) or os.stat(src).st_ino != now.st_ino:
                continue               # changed while we were reading: proves nothing about the archive
        except OSError:
            continue
        checked += 1
        if h.hexdigest() != sha:
            mism += 1
    return checked, mism


# ---- generated units -----------------------------------------------------------
def run_cmd(cmd, timeout=60) -> str:
    # GIT_OPTIONAL_LOCKS=0: `git status` must not rewrite .git/index, or every repo
    # would look changed on the next run and be re-archived.
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return r.stdout + (("\n[stderr]\n" + r.stderr) if r.returncode and r.stderr else "")
    except Exception as e:  # noqa: BLE001
        return f"[failed: {e}]"


def keychain_services() -> list[tuple[str, str, str]]:
    out = run_cmd(["security", "dump-keychain", str(HOME / "Library/Keychains/login.keychain-db")], timeout=60)
    items, cur = [], {}
    for line in out.splitlines():
        if line.startswith("keychain:"):
            if cur:
                items.append(cur)
            cur = {}
        m = re.match(r'\s+"(svce|acct)"<blob>=(?:"(.*)"|0x[0-9A-F]+\s+"(.*)")', line)
        if m:
            cur[m.group(1)] = m.group(2) if m.group(2) is not None else (m.group(3) or "")
        m = re.match(r'class: (0x\w+|"\w+")', line)
        if m:
            cur["class"] = m.group(1).strip('"')
    if cur:
        items.append(cur)
    return [(i.get("class", ""), i.get("svce", ""), i.get("acct", "")) for i in items]


def build_keychain_export(log: Log | None) -> tuple[dict, list[str]]:
    """Values of selected login-keychain items (keychain_export_regex). Never printed anywhere."""
    res, names = {}, []
    for cls, svce, acct in keychain_services():
        names.append(f"{cls}\t{svce}\t{acct}")
        if (KEYCHAIN_EXPORT_RE is None or cls != "genp" or not svce or KEYCHAIN_EXPORT_SKIP_RE.search(svce)
                or not KEYCHAIN_EXPORT_RE.search(svce)):
            continue
        cmd = ["security", "find-generic-password", "-s", svce] + (["-a", acct] if acct else []) + ["-w"]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            res[f"{svce} | {acct}"] = r.stdout.rstrip("\n") if r.returncode == 0 else None
        except subprocess.TimeoutExpired:
            res[f"{svce} | {acct}"] = None
    if log and KEYCHAIN_EXPORT_RE is not None:
        log.say(f"Keychain: exported {sum(v is not None for v in res.values())} of {len(res)} selected items (values never printed)")
    return res, sorted(set(names))


def build_inventory(units: list[Unit]) -> dict[str, str]:
    inv = {}
    apps = []
    for d in (Path("/Applications"), HOME / "Applications"):
        if d.is_dir():
            for a in sorted(d.glob("*.app")):
                ver = ""
                try:
                    with open(a / "Contents/Info.plist", "rb") as f:
                        ver = plistlib.load(f).get("CFBundleShortVersionString", "")
                except Exception:  # noqa: BLE001
                    pass
                mas = (a / "Contents/_MASReceipt").exists()
                apps.append(f"{a.name}\t{ver}\t{'App Store' if mas else ''}\t{d}")
    inv["apps.tsv"] = "name\tversion\tsource\tfolder\n" + "\n".join(apps) + "\n"
    brew = shutil.which("brew") or "/opt/homebrew/bin/brew"
    inv["brew.txt"] = ("# brew leaves (installed on purpose)\n" + run_cmd([brew, "leaves"]) +
                       "\n# brew casks\n" + run_cmd([brew, "list", "--cask"]) +
                       "\n# brew taps\n" + run_cmd([brew, "tap"]) +
                       "\n# Restore: brew install <leaves> ; brew install --cask <casks>\n")
    inv["global-tools.txt"] = ("# pipx\n" + run_cmd(["pipx", "list", "--short"]) + "\n# uv tools\n" +
                               run_cmd(["uv", "tool", "list"]) + "\n# npm -g\n" + run_cmd(["npm", "-g", "ls", "--depth=0"]))
    la = []
    for p in sorted((HOME / "Library/LaunchAgents").glob("*.plist")):
        try:
            with open(p, "rb") as f:
                pl = plistlib.load(f)
            prog = pl.get("ProgramArguments") or [pl.get("Program", "")]
            la.append(f"{pl.get('Label', p.stem)}\t{' '.join(map(str, prog))[:300]}")
        except Exception:  # noqa: BLE001
            la.append(f"{p.stem}\t(unreadable)")
    inv["launchagents.tsv"] = "label\tcommand\n" + "\n".join(la) + "\n"
    inv["crontab.txt"] = run_cmd(["crontab", "-l"])
    rows = ["repo\tremote\tbranch\tuncommitted\tunpushed_on_current\tbranches_without_upstream"]
    for u in units:
        for item in u.items:
            if not (Path(item) / ".git").exists():
                continue
            repo = Path(item)
            g = lambda *a: run_cmd(["git", "-C", str(repo), *a], timeout=30).strip()  # noqa: E731
            remote = (g("remote", "get-url", "origin").splitlines() or ["(none)"])[0] if g("remote") else "(none)"
            br = g("branch", "--show-current")
            unc = len([x for x in g("status", "--porcelain").splitlines() if x.strip()])
            unp = g("rev-list", "--count", "@{u}..HEAD") if "fatal" not in g("rev-parse", "@{u}") else "no upstream"
            nou = g("for-each-ref", "--format=%(upstream:short)", "refs/heads").splitlines().count("")
            rows.append(f"{rel(repo)}\t{remote}\t{br}\t{unc}\t{unp}\t{nou}")
    inv["git-repos.tsv"] = "\n".join(rows) + "\n"
    sk = ["unit\tpath\tbytes"]
    for u in units:
        for arc, size in u.skipped:
            sk.append(f"{u.id}\t{arc}\t{size}")
    inv["skipped-big-media.tsv"] = "\n".join(sk) + "\n"
    inv["system.txt"] = (run_cmd(["sw_vers"]) + run_cmd(["sysctl", "-n", "machdep.cpu.brand_string", "hw.memsize"]) +
                         run_cmd(["df", "-h", "/", str(DISK)]) + run_cmd(["fdesetup", "status"]))
    return inv


# ---- helpers -----------------------------------------------------------------
def engine_running() -> bool:
    """The lock's process exists AND is a backup engine (after a reboot the number may belong to another program)."""
    try:
        pid = int(LOCK_FILE.read_text().strip())
        os.kill(pid, 0)
    except (ValueError, OSError):
        return False
    r = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
    return "macbackup" in r.stdout.lower()


def set_problem(key: str | None, **kw):
    """key: one of the r_* texts, or None when all is well."""
    if key is None:
        PROBLEM_FILE.unlink(missing_ok=True)
    else:
        write_json_atomic(PROBLEM_FILE, {"at": now_iso(), "kind": key, "reason": T(key, **kw)})


def get_problem() -> dict:
    try:
        return json.loads(PROBLEM_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def acquire_lock() -> bool:
    STATE.mkdir(parents=True, exist_ok=True)
    if engine_running():
        return False
    LOCK_FILE.write_text(str(os.getpid()))
    return True


def release_lock():
    try:
        if LOCK_FILE.read_text().strip() == str(os.getpid()):
            LOCK_FILE.unlink()
    except OSError:
        pass


def find_app() -> Path | None:
    cands = [CFG.get("app_path") or "", str(HOME / "Applications/MacBackup.app"), "/Applications/MacBackup.app"]
    p = ENGINE_DIR
    for _ in range(4):   # engine bundled inside MacBackup.app/Contents/Resources/engine
        if p.suffix == ".app":
            cands.insert(0, str(p))
        p = p.parent
    for c in cands:
        if c and (Path(c) / "Contents/MacOS/MacBackup").exists():
            return Path(c)
    return None


def notify(title: str, text: str, sound: bool = False):
    """Notifications come from MacBackup.app itself (its icon); osascript only as a fallback.
    All of them: a problem that lasts (once a day), "works again" after it, the weekly report, a git project damaged on the Mac (once),
    and the result of a backup the person started with the button in the app."""
    app = find_app()
    if app:
        try:
            r = subprocess.run([str(app / "Contents/MacOS/MacBackup"), "--notify", title, text, *(["--sound"] if sound else [])],
                               capture_output=True, timeout=15)
            if r.returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
    q = lambda x: x.replace("\\", "\\\\").replace('"', '\\"')  # noqa: E731
    subprocess.run(["osascript", "-e", f'display notification "{q(text)}" with title "{q(title)}"'], capture_output=True, timeout=10)


def scan_all(units: list[Unit], status: Status | None) -> list[str]:
    secret_hits: list[str] = []
    for u in units:
        if status:
            status.set(current_unit=u.id, message=T("scan_unit", t=u.title), units_total=len(units))
        scan_unit(u, secret_hits)
        if stop_asked():
            raise Cancelled()
    return secret_hits


def make_generated_units(units: list[Unit], secret_hits: list[str], log: Log | None, with_keychain: bool,
                         guard: DiskGuard | None = None):
    extra = [Path(p).expanduser() if Path(p).expanduser().is_absolute() else HOME / p
             for p in SECRET_DEFAULT_PATHS + list(CFG["secret_extra_paths"])]
    paths = sorted({Path(p) for p in secret_hits} | {p for p in extra if p.exists()})
    dirs = [p for p in paths if p.is_dir()]
    paths = [p for p in paths if not any(p != d and d in p.parents for d in dirs)]
    sec = Unit("keys/secret-files", "keys", T("t_secret_files"), paths, media_rule=False, keep_names={"build", "dist", "target"})
    scan_unit(sec, None)
    units.append(sec)
    names = []
    if with_keychain:
        kc, names = build_keychain_export(log)
        gen = {"MacBackup-restore/keychain-item-names.tsv": ("class\tservice\taccount\n" + "\n".join(names) + "\n").encode()}
        if KEYCHAIN_EXPORT_RE is not None:
            gen["MacBackup-restore/keychain-work-items.json"] = json.dumps(kc, ensure_ascii=False, indent=1).encode()
        kunit = Unit("keys/keychain-export", "keys", T("t_kc_export"), [], media_rule=False, generated=gen)
        scan_unit(kunit, None)
        units.insert(0, kunit)
    inv = build_inventory(units)
    def write_inventory():
        (DEST / "inventory").mkdir(parents=True, exist_ok=True)
        for k, v in inv.items():
            (DEST / "inventory" / k).write_text(v, encoding="utf-8")
        if names:
            (DEST / "inventory" / "keychain-item-names.tsv").write_text("class\tservice\taccount\n" + "\n".join(names) + "\n", encoding="utf-8")

    if guard:
        guard.run(write_inventory)
    iu = Unit("system/inventory", "system", T("t_inventory"), [], media_rule=False,
              generated={f"MacBackup-restore/inventory/{k}": v.encode() for k, v in inv.items()})
    scan_unit(iu, None)
    units.append(iu)


def run_pausable(cmd: list[str]) -> tuple[int, str]:
    """Run a long command that knows nothing about the pace: freeze it for a pause, end it when the backup is stopped."""
    # A process group of its own, so that everything it starts is frozen too. Not a new session: when the engine is killed,
    # macOS then ends a frozen group by itself instead of leaving it frozen for ever.
    group = "import os, sys; os.setpgid(0, 0); os.execvp(sys.argv[1], sys.argv[1:])"
    PACE.checkpoint()
    p = subprocess.Popen([sys.executable, "-c", group, *cmd], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

    def send(sig):
        try:
            os.killpg(p.pid, sig)
        except (ProcessLookupError, PermissionError):
            p.send_signal(sig)       # has just started, or has just ended

    try:
        while True:
            try:
                err = p.communicate(timeout=0.5)[1]
                return p.returncode, err
            except subprocess.TimeoutExpired:
                pass
            if PACE.paused():
                send(signal.SIGSTOP)
                PACE.checkpoint()
                send(signal.SIGCONT)
            elif CANCEL.on:
                raise Cancelled()
    except BaseException:
        send(signal.SIGKILL)
        p.wait()
        raise


def copy_mirrors(status: Status, log: Log, idx: dict, guard: DiskGuard):
    """Plain-folder copies (no compression), verified file by file with SHA-256."""
    def sha(path: Path) -> bytes:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for b in iter(lambda: f.read(8 * 1024 * 1024), b""):
                PACE.checkpoint()
                h.update(b)
        return h.digest()

    for m in CFG["mirror_folders"]:
        src = Path(m["source"]).expanduser()
        dst = DISK / m["dest"]
        uid = m.get("id") or f"media/{slug(src.name)}"
        if not src.is_dir():
            continue
        status.set(phase="copy", current_unit=uid, message=T("mirror", t=m.get("title", src.name)))
        t0 = time.time()

        def sync():
            dst.parent.mkdir(parents=True, exist_ok=True)
            code, err = run_pausable(["rsync", "-a", "--exclude", ".DS_Store", f"{src}/", f"{dst}/"])
            if code != 0:     # files already copied are skipped when this is repeated
                raise OSError(errno.ENOSPC if "No space left" in err else errno.EIO, err[-500:])

        def same(p: Path) -> bool:
            try:
                return guard.run(lambda: sha(p)) == guard.run(lambda: sha(dst / p.relative_to(src)))
            except OSError:
                return False

        def copy_again(p: Path):
            """When the disk drops off right after rsync, a file may keep its size and date but not its contents: rsync
            would never touch it again."""
            to = dst / p.relative_to(src)
            part = to.with_name(to.name + ".part")

            def swap():
                if part.exists():
                    os.replace(part, to)
                shutil.copystat(p, to)
            try:
                check_room(uid, p.stat().st_size, guard)
                copy_to_disk(p, part, guard)
                guard.run(swap, finish=True)
                log.event("info", unit=uid, message=f"copied again, it was damaged on the disk: {p.relative_to(src)}")
            except (OSError, NoRoom) as ex:
                log.say(f"{uid}: {p.name}: {ex}")
                guard.run(lambda: part.unlink(missing_ok=True))

        try:
            guard.run(sync)
        except OSError as ex:
            log.event("unit_fail", unit=uid, error=str(ex)[-500:])
            continue
        bad, n, total = [], 0, 0
        for p in src.rglob("*"):
            if p.is_file() and p.name != ".DS_Store":
                n += 1
                total += p.stat().st_size
                if not same(p):
                    copy_again(p)
                    if not same(p):
                        bad.append(str(p.relative_to(src)))
        ok = not bad
        idx["units"][uid] = {
            "layer": "media", "title": m.get("title", src.name), "source": str(src), "archive": m["dest"],
            "files": n, "bytes_raw": total, "bytes_archive": total, "archive_sha256": "", "created_at": now_iso(),
            "verified_at": now_iso(), "verify_ok": ok,
            "verify_note": "every file compared by SHA-256" if ok else f"mismatch: {bad[:5]}",
            "seconds": round(time.time() - t0, 1), "fingerprint": ""}
        log.event("copy_done", unit=uid, bytes_raw=total, seconds=round(time.time() - t0, 1), message="ok" if ok else f"mismatch {len(bad)}")
        log.say(f"Mirror {uid}: {n} files, {human(total)}, {'identical' if ok else 'MISMATCH'}")


def cleanup_leftovers(log: Log):
    """Remove half-written files from an interrupted run (disk unplugged, Mac asleep, killed)."""
    if not DEST.is_dir():
        return
    mend_moves(log)
    n = 0
    for p in (DEST / "archives").rglob("*.part") if (DEST / "archives").is_dir() else []:
        p.unlink(missing_ok=True)
        n += 1
    for p in (DEST / "archives").rglob("*.tsv.tmp") if (DEST / "archives").is_dir() else []:
        p.unlink(missing_ok=True)
        n += 1
    if (DEST / ".staging").exists():
        shutil.rmtree(DEST / ".staging", ignore_errors=True)
        n += 1
    if n:
        log.event("info", message=f"cleanup: removed {n} leftovers of an interrupted run")
        log.say(f"Removed {n} leftovers of an interrupted run")


def copy_docs_to_disk():
    """README for people + AGENTS for agents + the engine itself, next to the archives."""
    if not disk_ok() or not DEST.is_dir():
        return
    try:
        personal = DATA / "disk-docs"
        for name in ("README.md", "AGENTS.md"):
            for src in (personal / name, ENGINE_DIR / f"DISK-{name}"):
                if src.exists():
                    shutil.copy2(src, DEST / name)
                    break
        (DEST / "tools").mkdir(exist_ok=True)
        shutil.copy2(Path(__file__), DEST / "tools" / "macbackup.py")
        shutil.copy2(ENGINE_DIR / "restore.sh", DEST / "restore.sh")
        copy_portable_zstd()
    except OSError:
        pass


def copy_portable_zstd():
    """macOS's built-in tar needs an external `zstd` to read .tar.zst, and a fresh Mac has none.
    Put the self-contained one (built by scripts/build-portable-zstd.sh, bundled in the app)
    on the disk, where restore.sh finds it."""
    src = Path(os.environ.get("MACBACKUP_PORTABLE_ZSTD", ENGINE_DIR / "zstd"))
    dst = DEST / "tools" / "zstd"
    if not src.is_file():
        return
    try:
        if dst.is_file() and filecmp.cmp(src, dst, shallow=False):
            return
        tmp = dst.with_name("zstd.partial")
        shutil.copy2(src, tmp)
        tmp.chmod(0o755)
        os.replace(tmp, dst)
    except OSError:
        pass


# ---- commands ----------------------------------------------------------------
def cmd_plan(args):
    units = build_units()
    t0 = time.time()
    hits = scan_all(units, None)
    idx = load_index()
    split_big_files(units, idx)
    make_generated_units(units, hits, None, with_keychain=False)
    by_layer, rows, todo = {}, [], [0, 0]      # bytes to read: only the changes, whole parts
    for u in units:
        old = idx["units"].get(u.id, {})
        what = ""
        if old.get("fingerprint") != u.fingerprint and not (disk_ok() and old.get("verify_ok") and look_at_saved(u, old)):
            what = f"changes {human(u.todo_bytes)}" if u.todo_bytes < u.bytes_raw else "whole"
            if postponed(u, old):
                what = "later"
            else:
                todo[what == "whole"] += u.todo_bytes
        bl = by_layer.setdefault(u.layer, [0, 0, 0])
        bl[0] += u.bytes_raw
        bl[1] += len(u.entries)
        bl[2] += sum(s for _, s in u.skipped)
        rows.append((u.bytes_raw, u.id, len(u.entries), sum(s for _, s in u.skipped), len(u.errors), what))
    rows.sort(reverse=True)
    for b, uid, n, sk, er, ch in rows[: args.top]:
        print(f"{human(b):>10}  {n:>8} files  skipped video {human(sk):>9}  errors {er:>3}  {ch:<16}  {uid}")
    print("\nBy layer:")
    for layer, (b, n, sk) in by_layer.items():
        print(f"  {layer:9} {human(b):>10}  {n} files, big videos skipped {human(sk)}")
    print(f"\nTotal: {human(sum(u.bytes_raw for u in units))} in {len(units)} parts; scan {time.time() - t0:.0f} s")
    print(f"To write now: whole parts {human(todo[1])}, only changes {human(todo[0])} (before compression)")


def index_record(u: Unit, old: dict, res: dict, diff: Diff | None, note: str) -> dict:
    """`bytes_archive` and `created_at` describe the part as a whole; `main_*` and `changes` its two archives."""
    now = now_iso()
    files = lambda rel_path: rel_path.replace(".tar.zst", ".files.tsv")  # noqa: E731
    rec = {
        "layer": u.layer, "title": u.title,
        "source": source_of(u),
        "archive": u.archive_rel, "manifest": files(u.archive_rel),
        "files": sum(1 for e in u.entries if e.kind != "d") if diff else res["files"], "bytes_raw": u.bytes_raw,
        "fingerprint": u.fingerprint, "created_at": now, "verified_at": now, "verify_ok": True, "verify_note": note,
        "seconds": res["seconds"], "skipped_large_files": len(u.skipped),
        "skipped_large_bytes": sum(s for _, s in u.skipped), "warnings": len(res["warnings"]),
    }
    if diff:
        rec.update(
            bytes_archive=main_bytes(old) + res["bytes_archive"], archive_sha256=old["archive_sha256"], main_bytes=main_bytes(old),
            main_created_at=old.get("main_created_at", old["created_at"]), verified_at=old["verified_at"],
            changes_written=old.get("changes_written", 0) + res["bytes_archive"],
            changes={"archive": u.changes_rel, "manifest": files(u.changes_rel), "files": res["files"], "deleted": res["deleted"],
                     "bytes_archive": res["bytes_archive"], "archive_sha256": res["archive_sha256"], "created_at": now})
    else:
        rec.update(bytes_archive=res["bytes_archive"], archive_sha256=res["archive_sha256"], main_bytes=res["bytes_archive"], main_created_at=now)
    unreadable = sorted(u.closed_files.union(res["unreadable"]))
    if unreadable:
        rec["unreadable"] = unreadable[:1000]
    rec["same_until"] = u.scanned_at
    skipped = sorted(u.unread | u.vanished | set(res["unreadable"]))
    if len(skipped) > 5000:
        rec["same_until"] = old.get("same_until", 0) if diff else 0
    elif skipped:
        rec["not_compared"] = skipped
    if u.vanished:
        rec["fingerprint"] = ""       # it belongs to the scan, which still saw them: the next run must look again
    if u.git_damaged:
        rec.update(git_damaged=u.git_damaged, git_kept=bool(u.keep_why or old.get("git_kept")))
    if u.big_of:
        rec.update(big_of=u.big_of, path=rel(Path(u.items[0])))
    return rec


def check_saved(uid: str, rec: dict, status: Status, guard: DiskGuard, log: Log) -> bool:
    """Read the archives of a part back from the disk and check every file in them; the result goes into the index."""
    ok, note = True, ""
    for a, sha_want in [(rec["archive"], rec.get("archive_sha256"))] + ([(rec["changes"]["archive"], rec["changes"]["archive_sha256"])] if rec.get("changes") else []):
        arc = DEST / a
        if not guard.run(lambda: really_there(arc)):  # noqa: B023
            ok, note = False, "archive missing on the disk"
            break
        try:
            with PACE.using_disk():
                ok, note, sha = guard.run(lambda: verify_archive(arc, manifest_path_for(arc), status))  # noqa: B023
        except OSError as ex:
            ok, note, sha = False, f"archive unreadable: {ex}", ""
        if ok and sha != sha_want:
            ok, note = False, "archive checksum changed since it was written"
        if not ok:
            break
    rec.update(verified_at=now_iso(), verify_ok=ok, verify_note=note)
    log.event("verify_ok" if ok else "verify_fail", unit=uid, message=note)
    if not ok:
        log.say(f"FAILED {uid}: {note}")
    return ok


def recheck_oldest(idx: dict, status: Status, guard: DiskGuard, log: Log) -> list[str]:
    """Main archives now stay on the disk for weeks, so each automatic backup reads some of them again, the longest
    unchecked first: all of them in about recheck_days. A damaged one is written anew by the next backup.
    Returns the titles of damaged parts."""
    if not CFG["recheck_days"]:
        return []
    recs = [(r["verified_at"], k, r) for k, r in idx["units"].items() if not k.startswith("media/") and r.get("verify_ok")]
    share = min(1.0, max(float(CFG["due_days"]), 0.1) / float(CFG["recheck_days"]))
    left = share * sum(r["bytes_archive"] for _, _, r in recs)
    week_ago = dt.datetime.now().astimezone() - dt.timedelta(days=7)
    bad, n = [], 0
    for at, k, rec in sorted(recs, key=lambda x: x[:2]):
        if left <= 0 or dt.datetime.fromisoformat(at) > week_ago:
            break
        if stop_asked():
            raise Cancelled()
        status.set(phase="verify", current_unit=k, message=T("verify_one", t=rec["title"]))
        if not check_saved(k, rec, status, guard, log):
            bad.append(rec["title"])
        guard.run(lambda: save_index(idx))        # at once: a stopped run must not forget what it found
        left -= rec["bytes_archive"]
        n += 1
    if n:
        log.say(f"Checked {n} older archives again, {len(bad)} with problems")
    return bad


def postponed(u: Unit, old: dict | None) -> bool:
    """A big file saved less than big_file_days ago waits (half a day early, so that it does not slip to the next day)."""
    if not u.big_of or not old or not old.get("verify_ok"):
        return False
    age = dt.datetime.now().astimezone() - dt.datetime.fromisoformat(old["created_at"])
    return age < dt.timedelta(days=float(CFG["big_file_days"]) - 0.5)


def cmd_run(args) -> int:
    if not acquire_lock():
        print("A backup is already running", file=sys.stderr)
        return 3
    CANCEL_FILE.unlink(missing_ok=True)

    CANCEL.on = False
    signal.signal(signal.SIGTERM, ask_to_stop)
    run_id = dt.datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    log = Log(run_id)
    status = Status(run_id, args.mode, "running")
    guard = DiskGuard(status, log)
    t0 = time.time()
    done = skipped = failed = 0
    low_space, bad_units = [], []      # (part, bytes missing), titles of parts that failed otherwise
    bad_git = []                       # (project, has an earlier copy): git history that could not be copied whole
    braw = barch = 0
    if not disk_ok():
        status.finish("failed", T("no_disk"))
        log.event("run_fail", mode=args.mode, error="disk not mounted")
        log.close()
        release_lock()
        return 2
    if not args.only and not PENDING_FILE.exists():
        write_json_atomic(PENDING_FILE, {"since": now_iso(), "run_id": run_id})
    status.set(pending_since=pending_since())
    try:
        shutil.rmtree(STAGING, ignore_errors=True)
        shutil.rmtree(GIT_COPY, ignore_errors=True)
        shutil.rmtree(FILE_COPY, ignore_errors=True)
        PACE.start(status, log)
        guard.run(lambda: DEST.mkdir(exist_ok=True))
        log.event("run_start", mode=args.mode, message=f"engine v{ENGINE_VERSION}")
        log.say(f"Backup {run_id} started ({args.mode}), destination {DEST}")
        guard.run(lambda: cleanup_leftovers(log))
        guard.run(lambda: prune_kept(log))
        idx = load_index()
        units = build_units()
        if args.only:
            units = [u for u in units if u.id.startswith(args.only.split("+")[0])]
        status.set(phase="scan", message=T("scan"))
        hits = scan_all(units, status)
        split_big_files(units, idx, guard)
        if args.only:
            units = [u for u in units if u.id.startswith(args.only)]
        if not args.only or args.only.startswith(("keys", "system")):
            make_generated_units(units, hits, log, with_keychain=not args.no_keychain, guard=guard)
        todo, same = [], 0
        present = {u.id for u in units}
        big_on_disk = {} if args.only else guard.run(big_parts_on_disk)

        def retire(uids: list, unread: set):
            for uid in uids:
                keep = kept_name(uid)
                guard.run(lambda: retire_part(uid, unread, keep, idx, present, log), finish=True)  # noqa: B023

        big_leftovers = lambda u: [x for x in big_on_disk.get(u.id, ()) if x not in present]  # noqa: E731
        for u in units:
            old = idx["units"].get(u.id)
            fresh, later = False, {}
            if old:
                old["title"] = u.title   # follow the current language
                if old.get("verify_ok") and not args.force:
                    fresh = old.get("fingerprint") == u.fingerprint and not readable_again(old)
                    if not fresh and args.mode == "auto" and postponed(u, old):
                        fresh, later = True, {"message": f"changed; big files are saved every {CFG['big_file_days']} days"}
                    elif not fresh and guard.run(lambda: look_at_saved(u, old)):
                        old["fingerprint"] = u.fingerprint
                        same += 1
                        fresh = True
                    fresh = fresh and guard.run(lambda: as_recorded(u, old) and not came_back(u, old))
            if fresh:
                skipped += 1
                retire(big_leftovers(u), u.unread)
                log.event("unit_skip", unit=u.id, **later)
            else:
                todo.append(u)
            for er in u.errors[:20]:
                log.event("warn", unit=u.id, message=("No access / Нет доступа: " if ("ermission" in er or "not permitted" in er) else "") + er)
        if same:
            guard.run(lambda: save_index(idx))
            log.say(f"{same} parts differ only in date precision (restored files): nothing to rewrite")
        total = sum(u.todo_bytes for u in todo)
        status.set(phase="archive", units_total=len(units), units_skipped_unchanged=skipped, bytes_total=total * 2, bytes_done=0)
        log.say(f"Parts: {len(units)}, unchanged {skipped}, to write {len(todo)} ({human(total)})")
        layer_order = {"keys": 0, "system": 1, "projects": 2, "ai": 3, "media": 4}
        # A big file is saved on its own before the part it came from is written without it.
        new_big = {u.id for u in todo if u.big_of and not idx["units"].get(u.id, {}).get("verify_ok")}
        for u in sorted(todo, key=lambda x: (x.id not in new_big, layer_order.get(x.layer, 9), x.todo_bytes, x.id)):
            if stop_asked():
                raise Cancelled()
            old = idx["units"].get(u.id)
            waits_for = [x for x in new_big if x.startswith(f"{u.id}+")]
            if waits_for:
                log.event("unit_skip", unit=u.id, message=f"kept as it was: {waits_for[0]} could not be saved")
                continue
            if u.items:         # the first look may be hours old by now: archive what is there today
                planned = u.todo_bytes
                scan_unit(u, None)
                status.set(bytes_total=status.d["bytes_total"] + 2 * (u.todo_bytes - planned))
            status.set(current_unit=u.id)
            log.event("unit_start", unit=u.id, bytes_raw=u.bytes_raw)
            try:
                res, diff, ok, note = build_part(u, old, args.force, status, guard, log)
                # The old archive is replaced only after the new one has been read back and checked.
                if ok:
                    status.set(phase="verify", message=T("to_disk", t=u.title))
                    with PACE.using_disk():
                        ok, problem = publish(u, res, diff, guard, log)
                    note = problem or note
                if not ok:
                    guard.run(lambda: drop_part(u))
            except (Cancelled, DiskGone):
                raise
            except Exception as ex:  # noqa: BLE001
                failed += 1
                if isinstance(ex, NoRoom):
                    low_space.append((u.title, ex.short))
                elif getattr(ex, "errno", None) == errno.ENOSPC:
                    low_space.append((u.title, u.todo_bytes))
                elif isinstance(ex, Unreadable) and old:
                    old["unreadable"] = sorted({*old.get("unreadable", ()), *ex.paths})[:1000]
                    bad_units.append(u.title)
                elif isinstance(ex, GitCopyError):
                    bad_git.append((ex.project, bool(old and old.get("verify_ok"))))
                else:
                    bad_units.append(u.title)
                status.set(units_failed=failed)
                log.event("unit_fail", unit=u.id, error=str(ex)[:500])
                log.say(f"ERROR {u.id}: {ex}")
                guard.run(lambda: drop_part(u))
                continue
            for w in res["warnings"][:50]:
                log.event("warn", unit=u.id, message=w)
            if not ok:      # the previous archive and its index record stay as they were
                failed += 1
                bad_units.append(u.title)
                log.event("verify_fail", unit=u.id, error=note)
                log.say(f"VERIFY FAILED {u.id}: {note}")
                status.set(units_failed=failed)
                continue
            idx["units"][u.id] = index_record(u, old or {}, res, diff, note)
            new_big.discard(u.id)
            guard.run(lambda: save_index(idx), finish=True)
            retire(big_leftovers(u), u.unread)
            done += 1
            braw += u.todo_bytes
            barch += res["bytes_archive"]
            if diff:
                note = f"only changes: {res['files']} files, {res['deleted']} deleted; {note}"
            log.event("unit_done", unit=u.id, bytes_raw=u.todo_bytes, bytes_archive=res["bytes_archive"], seconds=res["seconds"], message=note)
            log.say(f"OK {u.id}: {human(u.todo_bytes)} -> {human(res['bytes_archive'])} in {res['seconds']} s; {note}")
            status.set(units_done=done, units_failed=failed)
        if not args.only or args.only.startswith("media"):
            with PACE.using_disk():
                copy_mirrors(status, log, idx, guard)
        if not args.only and not failed:
            unread = set().union(*(u.unread | u.vanished for u in units))
            for uid in present:
                rec = idx["units"].get(uid, {})
                unread.update(rec.get("unreadable", ()), rec.get("not_compared", ()))
            retire(guard.run(lambda: superseded(idx, units)), unread)
        if args.mode == "auto" and not args.only:
            for title in recheck_oldest(idx, status, guard, log):
                failed += 1
                bad_units.append(title)
        if not args.only:
            for uid, rec in idx["units"].items():
                rec["source_missing"] = uid not in present and not uid.startswith("media/")
        secs = round(time.time() - t0, 1)
        state = "done" if failed == 0 else "failed"
        if not args.only:
            idx["last_completed_at"] = now_iso()
            if failed == 0:
                idx["last_success_at"] = now_iso()
            PENDING_FILE.unlink(missing_ok=True)
            if low_space:
                set_problem("r_space", free=human(disk_free(), note_lang()), need=human(max(x for _, x in low_space), note_lang()))
            elif bad_git:
                set_problem("r_git" if bad_git[0][1] else "r_git_new", p=and_more([p for p, _ in bad_git]))
            elif failed:
                set_problem("r_errors", n=failed, u=bad_units[0] if bad_units else "?")
            else:
                set_problem(None)
        idx.setdefault("runs", []).append({"run_id": run_id, "mode": args.mode, "state": state, "seconds": secs,
                                           "units_done": done, "units_skipped_unchanged": skipped, "units_failed": failed,
                                           "bytes_raw": braw, "bytes_archive": barch})
        idx["runs"] = idx["runs"][-200:]
        guard.run(lambda: save_index(idx))
        tot_arch = sum(r.get("bytes_archive", 0) for r in idx["units"].values())
        msg = T("done", d=done, s=skipped, f=failed, w=human(barch), m=int(secs // 60), a=human(tot_arch))
        log.event("run_done" if failed == 0 else "run_fail", mode=args.mode, units_done=done, units_skipped_unchanged=skipped,
                  units_failed=failed, bytes_raw=braw, bytes_archive=barch, seconds=secs, message=msg)
        log.say(msg)
        status.set(units_done=done)
        PACE.stop()
        status.finish(state, msg)
        # Background runs are silent; `check` reports lasting trouble and sends the weekly report.
        size = human(tot_arch, note_lang())
        if failed == 0 and not args.only and ALERT_STAMP.exists():
            notify(T("n_back_t"), T("n_back", a=size))
            ALERT_STAMP.unlink(missing_ok=True)
            REPORT_STAMP.write_text(str(time.time()))      # this was the good news; the next report is in a week
        elif by_button(args):
            notify(*((T("n_ok_t"), T("n_ok", d=done, a=size)) if failed == 0 else (T("n_err_t"), T("n_err", f=failed))))
        return 0 if failed == 0 else 1
    except DiskGone:
        PACE.stop()
        # Unplugged for longer than disk_wait_minutes: not an error. Finished parts are already indexed; the next
        # mount resumes (launchd StartOnMount -> auto sees pending.json). No notification.
        log.event("run_interrupted", mode=args.mode, units_done=done, units_skipped_unchanged=skipped, units_failed=failed,
                  bytes_raw=braw, bytes_archive=barch, seconds=round(time.time() - t0, 1), message="backup disk disconnected")
        log.say("Backup disk disconnected - paused, will resume when it is connected again")
        status.finish("interrupted", T("interrupted"))
        return 5
    except Cancelled:
        PACE.stop()
        log.event("run_cancel", mode=args.mode, units_done=done, units_skipped_unchanged=skipped, units_failed=failed,
                  bytes_raw=braw, bytes_archive=barch, seconds=round(time.time() - t0, 1))
        log.say("Stopped on request")
        if CANCEL_FILE.exists() and not args.only:      # a person (not a shutdown): the next disk that is mounted must not start it again
            STOPPED_FILE.write_text(str(time.time()))
            PENDING_FILE.unlink(missing_ok=True)
        status.finish("cancelled", T("cancelled"))
        return 4
    except Exception as ex:  # noqa: BLE001
        PACE.stop()
        if not disk_ok():
            log.event("run_interrupted", mode=args.mode, message="backup disk disconnected", seconds=round(time.time() - t0, 1))
            status.finish("interrupted", T("interrupted"))
            return 5
        log.event("run_fail", mode=args.mode, error=str(ex)[:500], units_done=done, units_failed=failed,
                  units_skipped_unchanged=skipped, bytes_raw=braw, bytes_archive=barch, seconds=round(time.time() - t0, 1))
        log.say(f"FAILED: {ex}")
        status.finish("failed", T("failed", e=ex))
        set_problem("r_failed", e=str(ex)[:120])
        if by_button(args):
            notify(T("n_fail_t"), T("r_failed", e=str(ex)[:120]))
        return 1
    finally:
        PACE.stop()
        CANCEL_FILE.unlink(missing_ok=True)
        shutil.rmtree(STAGING, ignore_errors=True)
        shutil.rmtree(FILE_COPY, ignore_errors=True)
        if disk_ok():
            shutil.rmtree(DEST / ".staging", ignore_errors=True)
        log.close()
        copy_docs_to_disk()
        release_lock()


def cmd_verify(args) -> int:
    if not acquire_lock():
        print("A backup is already running", file=sys.stderr)
        return 3
    run_id = dt.datetime.now().strftime("%Y-%m-%dT%H-%M-%S") + "-verify"
    log = Log(run_id)
    status = Status(run_id, "manual", "verifying")
    guard = DiskGuard(status, log)
    t0 = time.time()
    if not disk_ok():
        status.finish("failed", T("no_disk"))
        log.close()
        release_lock()
        return 2
    idx = load_index()
    recs = [(k, v) for k, v in idx["units"].items() if not k.startswith("media/") and (not args.only or k.startswith(args.only))]
    status.set(phase="verify", units_total=len(recs), bytes_total=sum(v.get("bytes_raw", 0) for _, v in recs))
    log.event("run_start", mode="verify", message=f"{len(recs)} archives")
    bad = 0
    CANCEL.on = False
    signal.signal(signal.SIGTERM, ask_to_stop)
    try:
        PACE.start(status, log)
        for i, (k, v) in enumerate(sorted(recs)):
            if stop_asked():
                raise Cancelled()
            status.set(current_unit=k, message=T("verify_one", t=v.get("title", k)), units_done=i)
            if not check_saved(k, v, status, guard, log):
                bad += 1
        guard.run(lambda: save_index(idx))
        msg = T("verified", n=len(recs), b=bad)
        log.event("run_done" if not bad else "run_fail", mode="verify", units_done=len(recs), units_failed=bad,
                  units_skipped_unchanged=0, bytes_raw=0, bytes_archive=0, seconds=round(time.time() - t0, 1), message=msg)
        log.say(msg)
        PACE.stop()
        status.finish("done" if not bad else "failed", msg)
        return 0 if not bad else 1
    except DiskGone:
        PACE.stop()
        status.finish("interrupted", T("interrupted"))
        log.event("run_interrupted", mode="verify", seconds=round(time.time() - t0, 1))
        return 5
    except Cancelled:
        try:
            save_index(idx)
        except DiskGone:
            pass
        PACE.stop()
        status.finish("cancelled", T("cancelled"))
        log.event("run_cancel", mode="verify", seconds=round(time.time() - t0, 1))
        return 4
    finally:
        PACE.stop()
        CANCEL_FILE.unlink(missing_ok=True)
        log.close()
        release_lock()


def by_button(args) -> bool:
    """Started by the person in the app (it sets MACBACKUP_APP), not by the scheduler, a script or an AI agent."""
    return args.mode == "manual" and bool(os.environ.get("MACBACKUP_APP"))


def read_stamp(p: Path) -> float:
    try:
        return float(p.read_text())
    except (OSError, ValueError):
        return 0


def weekly_report(idx: dict, last_success: dt.datetime):
    """Backups are healthy: say so once in report_every_days, in the daytime."""
    every = CFG["report_every_days"]
    if not every:
        return
    last = read_stamp(REPORT_STAMP)
    if not last:
        REPORT_STAMP.write_text(str(time.time()))          # first launch: start counting
        return
    start, end = CFG["report_hours"]
    if time.time() - last < every * 86400 or not start <= dt.datetime.now().hour < end:
        return
    week_ago = dt.datetime.now() - dt.timedelta(days=every)
    runs = 0
    for r in idx.get("runs", []):
        try:
            if r["mode"] == "auto" and r["state"] == "done" and dt.datetime.strptime(r["run_id"][:19], "%Y-%m-%dT%H-%M-%S") >= week_ago:
                runs += 1
        except (KeyError, ValueError):
            pass
    try:
        free = json.loads(STATUS_FILE.read_text(encoding="utf-8")).get("disk_free_bytes") or 0
    except (OSError, ValueError):
        free = 0
    size = sum(r.get("bytes_archive", 0) for r in idx.get("units", {}).values())
    send_logged(T("n_week_t"), T("n_week", n=max(runs, 1), w=when_text(last_success), a=human(size, note_lang()),
                                 free=human(free, note_lang()) if free else "?"))
    REPORT_STAMP.write_text(str(time.time()))


def and_more(names: list[str]) -> str:
    return names[0] if len(names) == 1 else T("more", p=names[0], n=len(names) - 1)


def tell_git_damage(idx: dict):
    """A repository broke on the Mac itself: say so once, while a good copy can still be taken from kept/."""
    now = {p: bool(rec.get("git_kept")) for rec in idx.get("units", {}).values() for p in rec.get("git_damaged") or []}
    try:
        told = json.loads(GIT_DAMAGE_TOLD.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        told = []
    new = sorted(p for p in now if p not in told)
    if new:
        kept = all(now[p] for p in new)
        send_logged(T("n_damaged_t"), T("n_damaged_kept" if kept else "n_damaged", p=and_more(new), k=KEPT_DAYS), sound=True)
    if sorted(now) != told:       # repaired ones are forgotten, so new damage is reported again
        write_json_atomic(GIT_DAMAGE_TOLD, sorted(now))


def send_logged(title: str, text: str, sound: bool = False):
    notify(title, text, sound)
    with open(LOGS / "runs.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now_iso(), "run_id": "-", "event": "info", "message": f"notification: {title}. {text}"}, ensure_ascii=False) + "\n")


def last_success_or_first_seen(idx: dict) -> tuple[dt.datetime, bool]:
    """(moment to count from, was there ever a successful backup)"""
    if idx.get("last_success_at"):
        return dt.datetime.fromisoformat(idx["last_success_at"]), True
    first = STATE / "first_seen"
    if not first.exists():
        STATE.mkdir(parents=True, exist_ok=True)
        first.write_text(now_iso())
    return dt.datetime.fromisoformat(first.read_text().strip()), False


def cmd_auto(args) -> int:
    """Run by the scheduler hourly and on every disk mount. Backs up when the last SUCCESSFUL backup
    is due_days old; keeps trying until it works. Never notifies: that is the job of `check`."""
    now = dt.datetime.now().astimezone()
    if 0 <= time.time() - read_stamp(STOPPED_FILE) < CFG["retry_hours"] * 3600:
        return 0
    since, ever = last_success_or_first_seen(load_index())
    # Two hours early, so a daily backup does not drift later every day.
    if not pending_since() and ever and now < since + dt.timedelta(days=CFG["due_days"], hours=-2):
        return 0
    if not disk_ok():
        set_problem("r_access") if os.path.ismount(DISK) else set_problem("r_disk", v=DISK.name)
        return 0
    at = get_problem().get("at")
    if (at and not pending_since() and now < dt.datetime.fromisoformat(at) + dt.timedelta(hours=CFG["retry_hours"])
            and get_problem().get("kind") not in ("r_disk", "r_access")):
        return 0
    args.mode, args.only, args.force, args.no_keychain = "auto", None, False, False
    return cmd_run(args)


def waiting_reason() -> str | None:
    """The backup is alive and waits for the Mac to become free: that is not a hang."""
    try:
        d = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        if d.get("waiting_since") and time.time() - STATUS_FILE.stat().st_mtime < 120:
            return T("r_waiting", why=T(d["pace_key"], note_lang(), **d["pace_args"]))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def cmd_check(args) -> int:
    """Watchdog, a separate hourly job: works even if the backup job hangs or never starts.
    Fresh backup -> at most the weekly report. No success for too long -> the reason, once a day until fixed.
    Reads only the state on the Mac, so it needs no access to the backup disk."""
    now = dt.datetime.now().astimezone()
    try:
        idx = json.loads(INDEX_MIRROR.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        idx = load_index()
    tell_git_damage(idx)
    since, ever = last_success_or_first_seen(idx)
    age = now - since
    if age < dt.timedelta(days=CFG["due_days"] + CFG["reminder_grace_days"]):
        if ever:
            weekly_report(idx, since)
        return 0
    prob = get_problem()
    if engine_running():
        hours = (time.time() - LOCK_FILE.stat().st_mtime) / 3600
        if hours < 24:
            return 0            # being fixed right now
        reason = waiting_reason() or T("r_hung", h=int(hours))
    elif not os.path.ismount(DISK):
        reason = T("r_disk", v=DISK.name)
    elif prob.get("reason") and prob.get("kind") != "r_disk":
        reason = prob["reason"]
    else:
        reason = T("r_paused") if pending_since() else T("r_norun")
    if time.time() - read_stamp(ALERT_STAMP) < CFG["reminder_every_hours"] * 3600:
        return 0
    title = "n_git_t" if reason == prob.get("reason") and str(prob.get("kind")).startswith("r_git") else "n_alert_t"
    send_logged(T(title, d=days_text(age.days)) if ever else T("n_never_t"), reason, sound=True)
    ALERT_STAMP.write_text(str(time.time()))
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("plan")
    p.add_argument("--top", type=int, default=60)
    p = sp.add_parser("run")
    p.add_argument("--mode", default="manual", choices=["manual", "auto"])
    p.add_argument("--only", help="only parts whose id starts with this (e.g. projects/my-app)")
    p.add_argument("--force", action="store_true", help="rebuild even if unchanged")
    p.add_argument("--no-keychain", action="store_true", help="skip the keychain export")
    p = sp.add_parser("verify")
    p.add_argument("--all", action="store_true")
    p.add_argument("--only")
    sp.add_parser("auto")
    sp.add_parser("check")
    sp.add_parser("cancel")
    sp.add_parser("status")
    a = ap.parse_args()
    LOGS.mkdir(parents=True, exist_ok=True)
    STATE.mkdir(parents=True, exist_ok=True)
    if a.cmd == "plan":
        cmd_plan(a)
        return 0
    if a.cmd == "run":
        return cmd_run(a)
    if a.cmd == "verify":
        return cmd_verify(a)
    if a.cmd == "auto":
        return cmd_auto(a)
    if a.cmd == "check":
        return cmd_check(a)
    if a.cmd == "cancel":
        CANCEL_FILE.write_text(str(time.time()))
        print("Asked the running backup to stop")
        return 0
    if a.cmd == "status":
        print(STATUS_FILE.read_text(encoding="utf-8") if STATUS_FILE.exists() else "{}")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
