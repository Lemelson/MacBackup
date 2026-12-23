# MacBackup — backup of a Mac's work data

This drive holds everything that mattered on the Mac it came from: keys and server access, AI-tool
history (Codex, Claude Code, …), every project with its git history, and system settings —
so the work can be restored on any other Mac.

The archives are not password-protected; protect the drive itself (APFS encrypted).

## What's here

| Path | Contents |
|---|---|
| `archives/keys/` | SSH keys, Keychain files, optional Keychain export (`keychain-export`), all `.env`/key/token files gathered from projects (`secret-files`) |
| `archives/ai/` | Codex (sessions per month, settings, skills, memory, images), Claude Code (chats per project, skills, memory, settings), Claude/Codex apps, other AI tools |
| `archives/projects/` | One archive per project folder: code, git history, `.env`, databases. Without `node_modules`, venvs, build output, caches, and videos > 20 MB |
| `archives/system/` | Dotfiles, `~/.config`, `~/.local`, login items, app preferences, fonts, browser profiles, Voice Memos, app data, list of apps |
| `inventory/` | Readable without unpacking: `apps.tsv`, `brew.txt`, `launchagents.tsv`, `git-repos.tsv` (unpushed work), `keychain-item-names.tsv`, `skipped-big-media.tsv` |
| `restore.sh` | Restores one part, a layer or everything (see below) |
| `kept/` | Earlier versions of parts from which much was deleted on the Mac; removed after 90 days |
| `index.json` | Table of contents: every part, its size, when it was written, whether it passed verification |
| `logs/` | `runs.jsonl` (every event of every run) and `run-*.log` (one human-readable log per run) |
| `tools/macbackup.py` | The engine itself |

A part that changed a little since its archive was written has a second, small one next to it: `my-app+changes.tar.zst` holds
everything new or edited since, and its manifest lists what was deleted. A huge database may have an archive of its own:
`my-app+history.sqlite-3fa2b1.tar.zst`. `restore.sh` puts all of them together.

Every archive has a `*.files.tsv` manifest: path, size, change time, SHA-256 of each file (kind `x` = deleted since the main archive).
Which archive contains a file: `grep -l "file-name" archives/*/*.files.tsv archives/*/*/*.files.tsv`

## Restore on a new Mac

Nothing to install: the script uses the `tar` built into macOS and the `zstd` from `tools/` on this drive.

```bash
cd /Volumes/<Disk>/MacBackup
bash restore.sh                            # list of parts
bash restore.sh projects/my-app            # into the home folder; files with the same names are overwritten
bash restore.sh projects/my-app /tmp/try   # somewhere else, to have a look first
```

By hand, if the script cannot be used: `export PATH="/Volumes/<Disk>/MacBackup/tools:$PATH"`, then
`tar -xf archives/projects/my-app.tar.zst -C ~`, then the same with `my-app+changes.tar.zst` if it exists. Files deleted in between
come back this way; in a git project or next to a database remove them (lines ending with `x` in `my-app+changes.files.tsv`).
Unpack the big files, `my-app+<name>-….tar.zst`, last: the list of deleted files names them too.

Suggested order (or ask Claude Code / Codex: "restore my Mac from this drive using its README"):

1. **Keys**
   ```bash
   bash restore.sh keys
   chmod 700 ~/.ssh; chmod 600 ~/.ssh/*
   ```
   Exported Keychain passwords (if enabled) land in `~/MacBackup-restore/keychain-work-items.json`.
   The whole login Keychain is `~/Library/Keychains/login.keychain-db`: Keychain Access → File → Import;
   its password is the **login password of the old Mac**.
2. **AI tools** — `bash restore.sh ai`, then install the apps and sign in again.
3. **Projects** — `bash restore.sh projects` (or one at a time). Reinstall dependencies
   (`npm install`, `python3 -m venv .venv && pip install -r requirements.txt`, …).
4. **System** — `bash restore.sh system`. Reinstall apps from `inventory/apps.tsv` and `inventory/brew.txt`.
5. **Everything at once** on an empty Mac: `bash restore.sh all`

## How the copy is kept fresh

- The MacBackup app ("Back up now", progress, contents, history) and a scheduler that checks hourly and on
  every disk mount; it backs up when the last backup is older than the configured interval.
- Later runs write only what changed, into `+changes` archives; a part is written whole again when its changes have grown.
  Files over 1 GB that keep changing are saved every 3 days.
- Older archives are read again and checked little by little, all of them about once a month.
- Every archive is decompressed after writing and every file re-hashed; up to 25 files per part are compared
  with the originals.
- Git history is copied whole even if git was working at that moment: `.git` is frozen first and checked with git (`HEAD`, all
  branches, full history). A copy that fails the check never replaces the previous good archive. Archives written before this
  was added (December 2026) may hold an incomplete `.git`; to check one project:
  ```bash
  bash restore.sh projects/my-app /tmp/try && git -C /tmp/try/my-app fsck
  ```
  Lines starting with `dangling` are normal; `missing` or `error` means damage. Then look for an older copy in `kept/` or on GitHub.
- Unplugging the disk mid-run is safe: the run waits for it and goes on from the same place; after 30 minutes it pauses until the disk is connected.
- Parts whose source was deleted on the Mac stay here (`source_missing: true` in `index.json`).
