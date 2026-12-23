<p align="center">
  <img src="docs/images/icon.png" width="96" alt="MacBackup icon">
</p>

<h1 align="center">MacBackup</h1>

<p align="center">
  <img alt="macOS 14+" src="https://img.shields.io/badge/macOS-14%2B-000000?logo=apple&logoColor=white">
  <img alt="SwiftUI" src="https://img.shields.io/badge/SwiftUI-native-F05138?logo=swift&logoColor=white">
  <a href="https://github.com/Lemelson/MacBackup/releases/latest"><img alt="Latest Release" src="https://img.shields.io/github/v/release/Lemelson/MacBackup?color=2f80ed"></a>
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-22c55e"></a>
</p>

<p align="center">
  <b>Incremental disaster-recovery backup for developer Macs.</b><br>
  SSH keys, <code>.env</code> secrets, Claude Code &amp; Codex history, every project with its git history —<br>
  compressed with <code>zstd</code>, verified byte by byte, and restorable on any Mac with built-in <code>tar</code>.
</p>

<p align="center">
  <a href="https://github.com/Lemelson/MacBackup/releases/latest"><img alt="Download for macOS" src="https://img.shields.io/badge/⬇%20Download%20for%20macOS-Latest%20Release-2f80ed?style=for-the-badge"></a>
  &nbsp;
  <a href="https://lemelson.github.io/MacBackup/"><img alt="Project Website" src="https://img.shields.io/badge/🌐%20Website-MacBackup-141c2c?style=for-the-badge"></a>
</p>

<p align="center">
  <a href="https://lemelson.github.io/MacBackup/">Website</a> ·
  <a href="https://github.com/Lemelson/MacBackup/releases/latest">Download</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#restore-on-a-new-mac">Restore</a> ·
  <a href="#macbackup-vs-time-machine">vs Time Machine</a> ·
  <a href="#how-it-works">How it works</a>
</p>

<p align="center">
  <img src="docs/images/app-overview.png" width="820" alt="MacBackup main window">
</p>

---

## Why

If your laptop dies today, what do you actually lose?

Not your photos — they are in iCloud. Not your apps — they reinstall. What hurts is the stuff that
**only exists on this one machine**:

- the SSH key that gets you into your production server, and the root password you saved in Keychain;
- `.env` files with API keys for twenty projects;
- months of **Codex and Claude Code** sessions, skills, memory and settings;
- commits you never pushed, branches with no upstream, folders that were never on GitHub at all;
- the little scripts, login items and dotfiles that make your Mac *yours*.

MacBackup copies exactly that to an external drive — about **150 GB instead of a full 800 GB disk image** —
and keeps it fresh automatically.

<p align="center"><img src="docs/images/whats-inside.svg" width="900" alt="What goes into the backup"></p>

## Features

- **Smart scope.** Every folder in your home and in `~/Documents` becomes its own archive. AI tools
  (Codex, Claude Code, Claude app, Gemini/Antigravity, Cursor, Grok) are detected and split sensibly —
  Codex sessions per month, Claude Code chats per project.
- **Leaves out what comes back by itself:** `node_modules`, virtualenvs, build output, caches, large videos
  inside projects (listed in `inventory/skipped-big-media.tsv` so you know exactly what was skipped).
- **Light enough for every day.** The first run takes about an hour. After that only what changed is written: a 6 GB
  project with one edited file costs a few kilobytes, not 6 GB. See [Daily changes](#daily-changes).
- **Verified, not hoped.** After writing, every archive is decompressed and **every file is SHA-256-checked**
  against the manifest, then up to 25 files per part are compared with the originals on your Mac.
- **Live databases done right.** SQLite files (bots, apps, Codex history) are copied with SQLite's backup
  API, so you get a consistent snapshot even while the app is writing.
- **Git history arrives whole.** Git may repack a repository in the middle of a backup. Each `.git` is therefore frozen
  first and checked with git itself; see [Git projects](#git-projects).
- **Secrets collected in one place.** All `.env`, `.pem`, tokens and key folders from every project are also
  gathered into `keys/secret-files`; optionally chosen Keychain passwords are exported too.
- **Restore needs nothing installed.** `bash <drive>/MacBackup/restore.sh projects/my-app` — a short script on the drive that
  uses macOS's own `tar` and the self-contained `zstd` next to it. Archives are plain `tar` + `zstd`, readable without MacBackup.
- **Calm about real life.** A loose cable or an unplugged drive breaks nothing: the backup waits for the drive and goes on
  from the same place, or pauses until it is connected again. Failed attempts are retried every few hours.
- **Watches over old archives.** An archive may stay on the drive for weeks, so every automatic backup also reads some of them
  again and re-checks every file: all of them about once a month. A damaged one is written anew.
- **Doesn't nag.** Successful backups are silent, with one short "all is well" report a week. When there has been no
  successful backup for 2 days, a notification **with the reason** (no space, disk not connected, no access…) comes
  once a day until it is fixed.
- **Never trades a good copy for a bad one.** The old archive is replaced only after the new one is verified; if much of a
  part has disappeared from the Mac, its previous version is set aside in `kept/` for 90 days. A file that cannot be
  read at the moment keeps its earlier copy.
- **Native Mac app** with a menu-bar icon: progress, speed, time left, what's inside, run history and logs.
  English and Russian.
- **Agent-friendly.** The drive carries a `README.md` for people and an `AGENTS.md` for AI agents, plus a
  machine-readable `index.json`, per-file manifests and full logs — point Claude Code or Codex at the drive
  and ask it to restore your Mac.

<p align="center"><img src="docs/images/app-running.png" width="820" alt="A backup in progress"></p>

## MacBackup vs Time Machine

They solve different problems, and they work best **together**.

|  | Time Machine | MacBackup |
|---|---|---|
| What it copies | The whole disk, apps and system included | The work that exists only on this Mac |
| Size on the drive | ≈ everything you use (often 500 GB – 1 TB) + history | ≈ 15–20% of it (e.g. 150 GB of 813 GB) |
| Shares a drive with your films | Wants its own volume and space for history | A folder next to anything else |
| Restore | Whole Mac via Migration Assistant | Any single project, or everything, with `tar` — on any Mac |
| Needs | Same macOS family, Migration Assistant | Nothing: built-in `tar` + `zstd` kept on the drive |
| Proof the copy is good | Trust | Every file re-hashed after every run |
| Understands dev work | No — copies `node_modules` and caches too; a live database may be caught mid-write | Skips rebuildable junk, snapshots live DBs, gathers every secret, reports unpushed git work |
| Readable without the app | Only through Time Machine | Plain archives + manifests + `README.md` / `AGENTS.md` |
| History of old versions | Yes (hourly/daily/weekly) | Latest version of each part; the previous one is kept for 90 days if much of it was deleted |

**Recommendation:** use Time Machine on a dedicated drive if you can, for the full-system safety net and file
history. Use MacBackup for the irreplaceable work — it fits on the drive you already carry, and it's the one
you'll actually be able to restore from on a borrowed Mac in an hour.

## How it works

<p align="center"><img src="docs/images/how-it-works.svg" width="900" alt="How a backup run works"></p>

### Daily changes

Each part (a project, a month of chats) is one main archive. When something in it changes, MacBackup does not write it again:

```
archives/projects/my-app.tar.zst            the main archive, stays as it is
archives/projects/my-app+changes.tar.zst    everything new or edited since, plus a list of what was deleted
```

- **Two archives at most.** Changes are always counted from the main archive and replace the previous `+changes`, so there is
  no chain of twenty increments where one bad link loses everything after it.
- **A new main archive is written when it pays off:** once the changes exceed a quarter of it, or have cost as much writing as
  the archive itself, or more than half of it is out of date. Parts under 20 MB are simply written again.
- **Huge databases don't hold everything else up.** A changed file over 1 GB becomes a part of its own
  (`my-app+history.sqlite-3fa2b1.tar.zst`), rewritten at most every 3 days, while the rest of the part is saved daily.
- **Deleted means deleted.** Restoring removes what was deleted since the main archive was made. Otherwise old git references
  or a stale database journal would come back to life and spoil the project.

On the author's Mac (200 GB in 1000 parts) two weeks of changes took 11 GB to read instead of 124 GB, not counting two huge databases.

### Fast when you are away, quiet when you work

The backup looks at the Mac every two seconds and chooses its own speed:

| Pace | When | What it does |
|---|---|---|
| Fast | charger connected, cool, other programs need little | full speed |
| Quiet | something else is working, a film is playing, the Mac is warm, or it runs on battery | only efficiency cores and the lowest disk priority, like Spotlight |
| Pause | a render, very heavy load, overheating, battery below 50% | waits, then continues from the same place |

It slows down within seconds and speeds up only after the Mac has been free for a while. The app shows the pace and the reason.
After updating from an older version, run `scripts/install-scheduler.sh` once: the old scheduler job keeps every backup slow.

### Git projects

**What used to go wrong.** The list of files was made first and copied later. If git repacked the history in between, the
old pack files were already gone and the new ones were not on the list, so the restored project failed with
`bad object HEAD`. Folders named `build`, `dist` or `worktrees` were also skipped inside `.git`, where they are branches
(`build/x`) and git's own records.

**How it works now, in every backup, with nothing to do by hand:**

1. `.git` is frozen with an instant APFS clone and taken whole, with no exclusions by name.
2. The frozen copy is compared with the original, and git checks that `HEAD`, every branch and the full history can be read.
   If not, a new copy is taken, up to 6 times.
3. If it still fails, the previous good archive stays, the part is reported as failed and tried again a few hours later. When the
   trouble lasts (see `reminder_grace_days`), a notification names the project.
4. If the repository is already broken on the Mac, it is saved as it is, the earlier archive is set aside in `kept/` for 90 days,
   and a notification says so once.

**How to check** (in the `MacBackup` folder on the drive):

```bash
# events about git projects: copies refused, repositories already damaged on the Mac
grep -E 'could not be copied whole|already damaged' logs/runs.jsonl | tail
# try one project without touching the one you work in; "dangling …" lines are normal, "missing" or "error" are not
bash restore.sh projects/my-app /tmp/try && git -C /tmp/try/my-app fsck
```

<details>
<summary><b>Why zstd -9 (measured)</b></summary>

700 MB samples on an M1 Max:

| codec | ratio on code / chats | speed |
|---|---|---|
| zstd -3 | ×1.49 | 1460 MB/s |
| **zstd -9 --long=27** | **×1.59** | **360–440 MB/s** |
| zstd -15 --long=27 | ×1.61 | 65–130 MB/s |
| zstd -19 --long=27 | ×1.64 | 13–15 MB/s |
| xz -6 | ×1.56 | 22 MB/s |
| brotli -9 | ×1.58 | 3–11 MB/s |

Level 9 with a long window is within 1–3% of the strongest settings at 15–30× the speed.
</details>

## Quick start

1. **Install the dependency** (once): `brew install zstd` — Python 3 ships with macOS / Xcode tools.
2. **Download** `MacBackup.zip` from [Releases](../../releases/latest), unzip, move `MacBackup.app` to
   `/Applications` or `~/Applications`. The app is ad-hoc signed: the first time, right-click → **Open**.
3. Open **Settings** (⌘,): choose your backup disk, language, and how often to back up (default: every day).
4. Give MacBackup access to your files: **System Settings → Privacy & Security → Full Disk Access → MacBackup**.
5. Click **Back up now**. The first run takes a while; after that it's minutes.

To back up automatically, install the scheduler (runs hourly and whenever a disk is connected; it only does
work when a backup is due):

```bash
./scripts/install-scheduler.sh
```

### Configuration

`~/Library/Application Support/MacBackup/config.json` — the app edits the common keys; the rest is for power users.
See [`config.example.json`](config.example.json):

| key | meaning |
|---|---|
| `disk_volume`, `dest_folder` | where the backup lives, e.g. `/Volumes/Backup` + `MacBackup` |
| `due_days`, `reminder_grace_days` | back up every N days; notify with the reason after N more days without a successful backup |
| `disk_wait_minutes`, `stage_on_mac` | loose cable: wait this long for the disk before pausing (30); build archives on the Mac and then copy them, so a dropout costs nothing (true) |
| `reminder_every_hours`, `retry_hours`, `min_free_gb` | repeat the notification at most this often (24); wait after a failed attempt (3); space always left free on the disk (5) |
| `pace` | `auto` = fast when the Mac is free, quiet or paused when it is not; `quiet` = never fast; `off` = no control |
| `pace_cpu_quiet`, `pace_cpu_pause`, `pace_gpu_quiet`, `pace_gpu_pause` | how busy other programs must be, in % of the whole processor (55, 80) or graphics (60, 85), to slow the backup down or pause it |
| `pace_battery_pause_below`, `pace_calm_seconds` | on battery power, pause below this charge (50); the Mac must stay free this long before the backup speeds up (45) |
| `pace_render_apps`, `pace_media_apps` | programs whose work pauses the backup; players that get the backup disk to themselves while they play |
| `report_every_days`, `report_hours` | "all is well" report once every N days (7; 0 = never), only between these hours ([10, 22]) |
| `notification_language` | `en` / `ru` for notifications only; empty = same as `language` |
| `split_dirs` | big folders archived per child (e.g. `Documents/Codex`) |
| `system_folders` | home folders that are "system" rather than projects (e.g. `Backups`) |
| `home_skip`, `documents_skip`, `exclude_paths` | things to leave out |
| `mirror_folders` | folders copied as-is, uncompressed (e.g. course videos you also want to watch from the drive) |
| `secret_extra_paths` | extra key files/folders to gather into `keys/secret-files` |
| `keychain_export_regex` | export these Keychain service passwords **with values** (empty = off). Only use on an encrypted drive. |
| `big_file_gb`, `big_file_days` | a changed file this large gets an archive of its own (1; 0 = never), which automatic backups rewrite at most every N days (3) |
| `recheck_days` | read every archive again and check it about this often (30; 0 = never) |
| `video_skip_mb` | skip videos larger than this inside projects (default 20) |

### Command line

```bash
E="python3 MacBackup.app/Contents/Resources/engine/macbackup.py"
$E plan            # what would be backed up, sizes, what changed — writes nothing
$E run             # back up now
$E verify --all    # re-check every archive on the drive
$E auto            # what the scheduler runs
$E check           # what the watchdog runs: notify if backups are failing for too long
$E cancel          # stop gracefully
```

## Restore on a new Mac

Everything needed is on the drive: a restore script and a self-contained `zstd` (macOS's `tar` needs one, a fresh Mac has none).

```bash
cd /Volumes/<YourDisk>/MacBackup
bash restore.sh                          # list of parts
bash restore.sh keys                     # keys first
chmod 700 ~/.ssh && chmod 600 ~/.ssh/*
bash restore.sh projects/my-app          # one project into your home folder…
bash restore.sh projects/my-app /tmp/try # …or somewhere else, to have a look
bash restore.sh all                      # or everything
```

By hand it is two archives: unpack `my-app.tar.zst` with `tar -xf … -C ~`, then `my-app+changes.tar.zst` over it if there is one,
and its big files, `my-app+<name>-….tar.zst`, last (put the drive's `tools` folder first in `PATH`). The script also removes files that were deleted in between.


- Need one file? `grep -l "name" archives/*/*.files.tsv archives/*/*/*.files.tsv` tells you which archive has it.
- Apps: `inventory/apps.tsv` and `inventory/brew.txt` list what to reinstall.
- The drive's own [`README.md`](engine/DISK-README.md) walks through it step by step, and
  [`AGENTS.md`](engine/DISK-AGENTS.md) lets an AI agent do it for you.

## Safety

- **Encrypt the backup drive** (Finder → right-click the disk → Encrypt, or format as APFS (Encrypted)).
  Archives themselves are not password-protected, by design: you should never be locked out of your own
  backup by a forgotten second password. The drive's encryption is the lock.
- Keychain export is **off by default**. When enabled, values go only into the archive on the drive — never into
  logs, the app, or the terminal.
- Nothing is uploaded anywhere. No network access at all.

## Project layout

```
engine/macbackup.py      the whole engine (Python 3.9+, stdlib only, + zstd CLI)
engine/restore.sh        copied to the drive; restores without anything installed
engine/DISK-README.md    copied to the drive as README.md (for people)
engine/DISK-AGENTS.md    copied to the drive as AGENTS.md (for AI agents)
app/                     SwiftUI app (Swift Package) — build with app/build.sh
scripts/                 scheduler install/uninstall, build-portable-zstd.sh (zstd for the drive)
tests/                   engine tests on a throw-away disk image: python3 tests/test_git.py (also test_engine.py, test_dropouts.py, test_changes.py, test_pace.py)
docs/images/             pictures for this README
```

Data on your Mac: `~/Library/Application Support/MacBackup/` (`config.json`, `state/`, `logs/`).
Logs are JSON lines (`logs/runs.jsonl`) plus a human-readable log per run, mirrored to the drive.

## Build from source

```bash
git clone https://github.com/Lemelson/MacBackup && cd MacBackup
./app/build.sh            # builds and installs ~/Applications/MacBackup.app (bundles the engine)
```

Requires Xcode command line tools (Swift 5.10+), macOS 14+.

## License

MIT — see [LICENSE](LICENSE).
