# MacBackup — notes for AI agents

Read this before restoring from this drive, or before debugging/changing MacBackup.
Explain results to the owner in plain words; never print secret values (Keychain export, `.env`, keys).

## Where things are

| What | Path |
|---|---|
| Engine (one file, Python 3.9+ stdlib + `zstd` CLI) | on the Mac: `MacBackup.app/Contents/Resources/engine/macbackup.py`; copy here: `tools/macbackup.py` |
| Self-contained `zstd` (universal, only libSystem) | `tools/zstd` here; built by `scripts/build-portable-zstd.sh`, bundled in the app |
| Settings | `~/Library/Application Support/MacBackup/config.json` |
| Live status (updated every second while running) | `~/Library/Application Support/MacBackup/state/status.json` |
| Index | `index.json` here (mirror: `…/MacBackup/state/index.json` on the Mac) |
| Event log (JSON lines, all runs) | `logs/runs.jsonl` here and on the Mac in `…/MacBackup/logs/` |
| Per-run log | `logs/run-<run_id>.log` |
| Unfinished run marker | `…/MacBackup/state/pending.json` (`since`) |
| Scheduler | `~/Library/LaunchAgents/com.macbackup.auto.plist` → `MacBackup --auto` → engine `auto` |

## Commands

```bash
E="python3 <path>/macbackup.py"
$E plan                     # scan only: sizes per part, what changed
$E run                      # exit 0 ok · 1 errors · 2 no disk · 3 already running · 4 cancelled · 5 paused (disk gone)
$E run --only projects/foo  # one part (prefix)
$E run --force --only ai/   # rebuild even if unchanged
$E verify --all             # re-verify every archive
$E auto                     # scheduler logic
$E check                    # watchdog: notify if backups keep failing
$E cancel
```

## Model

- **Part (unit)** = `archives/<layer>/<id>.tar.zst` + manifest `<id>.files.tsv`
  (`path, size, mtime_ns, sha256, kind, rights`; kind f=file, s=SQLite snapshot, l=symlink (sha256 of its target), g=generated,
  x=deleted, only in changes). Lines with `#` are remarks: `# this archive <bytes>`, `# main archive <bytes>`, `# db`.
  Layers: `keys`, `ai`, `projects`, `system`, `media` (`media` = plain uncompressed folder copies, path relative to the disk root).
- Parts are rebuilt from the home folder on every run, so new folders are picked up automatically.
- **Restore** = `bash restore.sh <part> [folder]` on the disk (source: `engine/restore.sh`; bash 3.2, `tar`, `tools/zstd`). Paths in
  archives are relative to `~`. Order: main archive → remove the paths of kind `x` listed in `<id>+changes.files.tsv` → changes.
  Unpacking the main archive alone gives an old state; both without the removal bring deleted files back.
- **Changes** (`choose_changes`, `worth_adding`): a changed part with a main archive ≥ 20 MB gets `<id>+changes.tar.zst` with everything
  that differs from the MAIN archive (never from the previous changes), so there are two archives at most. The part is written whole
  when changes > 25% of the main archive, or > half of it is out of date, or `changes_written` (all changes written since) would exceed
  its size, or a spot check finds a file that changed without a new date, or the previous version must go to `kept/`.
  `# main archive <bytes>` in the manifest ties changes to their main archive; if the size differs they are ignored.
  In `index.json`: `bytes_archive`, `created_at` = the part as a whole; `main_bytes`, `main_created_at`, `archive_sha256` = main archive;
  `changes` = the second one.
- **Big files** (`split_big_files`): a file ≥ `big_file_gb` that changed becomes the part `<id>+<name>-<hash>` (`big_of`, `path` in the
  index) and stays one even if it shrinks. Automatic runs rewrite it at most every `big_file_days`; other runs always. It is saved
  before its old part is written without it; if that fails, the old part is left alone.
- **Databases**: with a `-wal` the newest rows do not touch the database file, so a `# db` line in the manifest remembers the state of
  its `-wal`/`-journal`. A database and these files are always saved together (`database_of`).
- **What could not be read** (`Unit.unread`) is never treated as deleted. If the main archive has its latest copy, the main archive
  stays and only changes are added; if a new archive would destroy that copy, the part fails (`Unreadable`). `unreadable` in the
  index makes the next run try again even when nothing else changed. A file that is gone only when its turn comes (`Unit.vanished`)
  is not listed as deleted either, and the part is looked at again. A saved file that stays unreadable can make its part fail on every
  run, loudly, when the part has to be written whole: give the file its rights back or exclude it.
- **Still on the Mac but no longer in the part** (excluded, a video that grew over the limit): never listed as `x`, because a restore
  over the live folder would delete it; the part is written whole (`left_out`, and `came_back` for old changes). A big file that is
  no longer a part of its own: its archive goes to `kept/` as soon as its part is saved (`retire_part`). The same for a part
  that is no longer made when all its files that are still on the Mac are in other parts now (`superseded`). Parts of deleted, excluded
  or moved folders stay in `archives/`; `restore.sh` unpacks the oldest first, so that newer copies win,
  but a big file always after its part: the part may still have an old copy of it, or list it as deleted.
- **Touched but same size and date** (ctime later than `same_until` in the index, or in `not_compared`): the content is compared
  with the saved hash.
- **Loss of power** between two renames: the list of new changes is still there as `.files.tsv.tmp` (`restore.sh` uses it, `mend_moves`
  finishes the move), `as_recorded` compares the archives on the disk with the index before a part counts as unchanged.
- **`restore.sh` and a loose cable**: a file opened before the dropout tells that the drive was away (`drive_stayed`), even when it is
  back already; then the script waits up to an hour and starts the same part again. It is read into memory whole (`{ … }`).
- **`restore.sh` never deletes or writes through a link in the target folder**, and removes journals only next to databases it restored.
- **Re-check** (`recheck_oldest`): each automatic run verifies the archives that were not checked for longest, all in about
  `recheck_days`. A damaged one makes the run fail and is written whole by the next one.
- macOS's `tar` turns AppleDouble entries (`._name`) into extended attributes of `name` instead of files;
  the manifest still lists them, so they look "missing" in a file-by-file comparison. Expected.
- **Incremental**: fingerprint over (path, kind, size, mtime_ns, link target) + engine version + zstd args.
  Same fingerprint + archives present + last verification ok → skipped. `run --force` rebuilds everything.
- **Excluded**: dependency/build/cache directory names (`EXCLUDE_DIR_NAMES`), videos > `video_skip_mb`,
  `.gguf/.safetensors` > 200 MB, `.f32` render buffers (list: `inventory/skipped-big-media.tsv`).
- **Git folders** (`.git`, bare repositories). Before December 2026 files were copied from a list made earlier: when git repacked in
  between, packs were lost (`bad object HEAD` after a restore), and `EXCLUDE_DIR_NAMES` also dropped `.git/worktrees` and branches
  like `build/x`. Now `freeze_git_dirs`:
  - takes them whole: no exclusions by name or media type inside (working copies in folders named `worktrees` stay excluded; after a
    restore run `git worktree prune` to forget them);
  - freezes each with an APFS clone (`state/git-copy`), compares it with the original and checks HEAD, all refs and full history with
    git (`GitCheck`), up to 6 attempts;
  - copy broken → `GitCopyError` → `unit_fail`, the old archive stays;
  - original broken on the Mac → archived with a `warn` event; if HEAD, branches, tags or the stash are affected, also `git_damaged`
    in the index, and the previous archive goes to `kept/` once.

  Never read `.git` from the live folder in new code. Test: `python3 tests/test_git.py`. Check a part: `restore.sh` it into an empty
  temporary folder, not `~`, and run `git fsck` there (`dangling` lines are normal).
- **SQLite** files are snapshotted with the backup API (gives up after 20 s if locked, then copies raw).
- **Verification**: decompress, hash every member, compare with the manifest, compare the archive's SHA-256 with
  the one computed while writing, then spot-check up to 25 unchanged files against the originals.
- Archives are built and verified on the Mac (`state/staging`, needs the part's size + 20 GB free; `stage_on_mac`), then copied to
  `*.part` on the disk in 32 MB flushed steps, read back past the cache, and only then replace the old archive.
  Free space on the disk (`min_free_gb` always stays) is checked twice: before building, by an estimate, and before copying, by
  the real size. Database snapshots are not counted: they stay on the Mac.
  Leftovers are removed at the start of the next run.
- **Plain copies** (`mirror_folders`): `rsync`, then every file is compared by SHA-256. One that differs is copied again (`copy_again`):
  after a dropout a file may have the right size and date but not the contents, and `rsync` would skip it for ever.
- **Disk drops off for a moment (loose cable)** → every disk step goes through `DiskGuard.run`: it waits up to `disk_wait_minutes`
  (events `disk_lost` / `disk_back`), then repeats the step; a copy continues from the last flushed byte. The run does not stop.
  New code that touches the disk must go through it too. Test: `tests/test_dropouts.py` (pulls a disk image out by force);
  changes and big files: `tests/test_changes.py`.
- If >20% of a part's files (or half its bytes) are gone from the Mac, the previous version moves to `kept/<id>.<time>.tar.zst`
  (+ changes, + manifests) for 90 days; restore it with `restore.sh kept/<id>.<time> <folder>`. Look there after an accidental deletion or a reinstall.
- Files whose dates differ only below a microsecond (after a restore) count as unchanged.
- **Disk gone for longer / access denied mid-run** → `run_interrupted` event, status `interrupted`, `pending.json`
  stays; the scheduler resumes on the next mount. No notification.
- **Pace** (`PaceRules`, `Sensors`, `Pacer` in the engine). `fast` when the Mac is free, `quiet` (macOS background priority, for the
  engine and its children) when others need it, `pause` when there is a render, real heat or a low battery. Every 2 s it reads, without
  administrator rights: charger, battery and watts, heat, memory pressure, graphics load, and per program the processor time and the
  bytes read and written. Our own processes and macOS's background work (priority 4: Spotlight, other backups) do not count.
  - Slower: at once, or after two readings in a row for things that jump (processor, graphics, disk, charger). Faster: one step at a
    time, 20 s after the cause of a pause is gone, then `pace_calm_seconds` (45), 5 minutes after heat or a weak charger.
    A limit is left at 80% of its value. After sleep the calm is counted anew.
  - Always at least quiet on battery power; pause below `pace_battery_pause_below`. A sensor that cannot be read: quiet, never faster.
  - A player that reads a film (> 10 MB a minute) gets the backup disk to itself: steps in `PACE.using_disk()` pause, the rest is quiet.
  - A pause is the main thread waiting in `PACE.checkpoint()`: between files, inside big files, between directories and disk steps;
    `rsync` is frozen. Not inside a git snapshot, an SQLite snapshot or `publish`'s replacement: they finish in background priority first.
    New long loops need a `checkpoint()`; steps on the disk also need `using_disk()`.
  - A database its program never lets go of is cloned together with its journals and put in order by SQLite (`locked_sqlite_snapshot`).
    A read error or a file that never holds still fails the part, so the old archive stays.
  - A pause may last hours, so a file is never read straight from its original: up to 4 MB at once, bigger ones from an APFS clone
    (`state/file-copy`, `open_steady`).
  - Quiet is set from outside each process (`taskpolicy -b -p`, `setpriority` for children). If a process asks for it itself, its
    children inherit the request and nobody can lift it. For the same reason the launchd job is `ProcessType` Standard, without
    `Nice` and `LowPriorityIO`: out of launchd's `Background` there is no way back up (measured on macOS 27).
  - Look: `pace`, `pace_reason`, `pace_since`, `waiting_since` in `status.json`; `pace` events in `runs.jsonl` with all readings.
    Settings: the `pace_*` keys in `DEFAULTS`; `"pace": "quiet"` never speeds up, `"off"` switches control off.
    Test: `python3 tests/test_pace.py`.
- **Stopped by a person** (`cancel`, the button): `pending.json` is removed and the scheduler rests for `retry_hours` (`state/stopped`). After
  a SIGTERM (shutdown) or a lost disk `pending.json` stays and the scheduler goes on as soon as it can.
- **Cancel / SIGTERM** only leave a note (`CANCEL`, `state/cancel`), read at checkpoints. An exception from a signal could split the
  replacement of an archive from its file list and index entry; those run with `guard.run(…, finish=True)`.
- **Failures**: `auto` retries `retry_hours` after a failed attempt; the reason is in `state/problem.json`. A separate job
  (`com.macbackup.check` → `check`) notifies with the reason when there was no success for `due_days` + `reminder_grace_days`,
  at most once per `reminder_every_hours`, until fixed.
- **Notifications, the full list**: lasting trouble (above; for a git project that could not be copied it names the project) ·
  a git project damaged on the Mac itself (once per repository, `state/git_damage_told.json`) · "works again" after it · "all is well" once per `report_every_days`
  (sent by `check`, stamp `state/last_report`) · the result of a backup started with the button in the app. Background runs and
  runs from a terminal or an AI agent are silent. Sent ones are in `runs.jsonl` (`notification: …`).

## Reading the logs

`runs.jsonl` events: `run_start`, `unit_start`, `unit_done` (bytes_raw, bytes_archive, seconds, note), `unit_skip`,
`unit_fail` (error), `verify_ok` / `verify_fail`, `warn` (unreadable files; "No access" = grant Full Disk Access to
MacBackup.app), `copy_done` (mirror folders), `run_done` / `run_fail` / `run_cancel` / `run_interrupted` with totals, `info`.

```bash
python3 -c "import json;i=json.load(open('index.json'));u=i['units'];print(i.get('last_success_at'),len(u),sum(not v.get('verify_ok') for v in u.values()),'failed')"
tail -5 logs/runs.jsonl
```

When you change something by hand, append an `info` line to `runs.jsonl` saying what and why, so the next agent can follow.
