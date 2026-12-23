#!/usr/bin/env python3
"""End-to-end tests of the engine on a throw-away disk image with a fake home folder.
Touches neither the real backup nor the real settings.  Run: python3 tests/test_engine.py"""
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent / "engine/macbackup.py"
MB = 1024**2


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="macbackup-test-")).resolve()
        self.home, self.vol, self.bin = self.t / "home", self.t / "vol", self.t / "bin"
        for d in (self.home / "Library/Keychains", self.home / ".ssh", self.home / "proj", self.vol, self.bin):
            d.mkdir(parents=True)
        self.notes = self.t / "notes.txt"
        self.notes.touch()
        (self.bin / "osascript").write_text(f'#!/bin/sh\necho "$2" >> "{self.notes}"\n')
        for slow in ("brew", "npm", "pipx", "uv"):       # only for the list of installed programs, seconds each
            (self.bin / slow).write_text("#!/bin/sh\n")
        for p in self.bin.iterdir():
            p.chmod(0o755)
        self.data = self.home / "Library/Application Support/MacBackup"
        self.data.mkdir(parents=True)
        self.config()
        self.dmg = self.t / "d.sparseimage"
        subprocess.run(["hdiutil", "create", "-size", "200m", "-type", "SPARSE", "-fs", "APFS", "-volname", "mbtest", str(self.dmg)],
                       check=True, capture_output=True)
        self.attach()
        for i in range(10):
            (self.home / f"proj/f{i}.txt").write_text(f"file {i}\n" * 50)
        (self.home / ".ssh/id").write_text("key")

    def tearDown(self):
        self.detach()
        shutil.rmtree(self.t, ignore_errors=True)

    def attach(self):
        subprocess.run(["hdiutil", "attach", str(self.dmg), "-nobrowse", "-mountpoint", str(self.vol)], check=True, capture_output=True)

    def detach(self):
        subprocess.run(["hdiutil", "detach", "-force", str(self.vol)], capture_output=True)

    def config(self, **kw):
        c = {"language": "en", "disk_volume": str(self.vol), "due_days": 1, "reminder_grace_days": 1, "min_free_gb": 0.005,
             "pace": "off", **kw}     # these tests must not depend on how busy this Mac is; the pace has its own: test_pace.py
        (self.data / "config.json").write_text(json.dumps(c))

    def run_engine(self, *args, env=None):
        e = {**os.environ, "HOME": str(self.home), "PATH": f"{self.bin}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
             "PYTHONDONTWRITEBYTECODE": "1", **(env or {})}
        e.pop("MACBACKUP_DATA", None)
        return subprocess.run([sys.executable, str(ENGINE), *args], capture_output=True, text=True, env=e, timeout=400)      # generous: other programs may keep this Mac busy

    def index(self):
        return json.loads((self.vol / "MacBackup/index.json").read_text())

    def age(self, days):
        """Pretend that the last successful backup was `days` ago."""
        for p in (self.vol / "MacBackup/index.json", self.data / "state/index.json"):
            if p.exists():
                i = json.loads(p.read_text())
                i["last_success_at"] = (dt.datetime.now().astimezone() - dt.timedelta(days=days)).isoformat()
                p.write_text(json.dumps(i))

    def alerts(self):
        return self.notes.read_text()

    def test_backup_skip_restore(self):
        r = self.run_engine("run", "--mode", "auto")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.alerts(), "", "automatic success must be silent")
        first = self.index()["units"]["projects/proj"]["created_at"]
        # dates lose their last digits, as after a restore from tar: nothing may be rewritten
        for p in [*(self.home / "proj").iterdir(), self.home / "proj"]:
            ns = p.stat().st_mtime_ns
            os.utime(p, ns=(ns, ns - ns % 1000 + 1))
        time.sleep(1.1)
        r = self.run_engine("run", "--mode", "auto")
        self.assertIn("differ only in date precision", r.stdout)
        self.assertEqual(self.index()["units"]["projects/proj"]["created_at"], first)
        # a real edit is picked up, and the archive restores
        (self.home / "proj/f1.txt").write_text("edited")
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)
        out = self.t / "restore"
        out.mkdir()
        subprocess.run(f'zstd -dc --long=27 "{self.vol}/MacBackup/archives/projects/proj.tar.zst" | tar -xf - -C "{out}"',
                       shell=True, check=True, env={**os.environ, "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"})
        self.assertEqual((out / "proj/f1.txt").read_text(), "edited")
        self.assertEqual((out / "proj/f2.txt").read_text(), (self.home / "proj/f2.txt").read_text())

    def test_t3code_app_folder(self):
        rel = Path("Library/Application Support/t3code-v2")
        keep = ["Local Storage/leveldb/000003.log", "IndexedDB/app.leveldb/000003.log", "IndexedDB/app.blob/2/00/6",
                "Session Storage/000003.log", "Preferences", "Cookies", "Partitions/p/Local Storage/leveldb/000003.log"]
        caches = ["Cache/Cache_Data/f", "Code Cache/js/f", "GPUCache/f", "DawnGraphiteCache/f", "DawnWebGPUCache/f",
                  "GraphiteDawnCache/f", "GPUPersistentCache/GPUCache/f", "Shared Dictionary/db", "blob_storage/x/f",
                  "Partitions/p/Cache/Cache_Data/f"]
        for n in keep + caches:
            f = self.home / rel / n
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(f"data {n}")
        for n in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            (self.home / rel / n).symlink_to("other-mac-123")
        r = self.run_engine("run", "--only", "ai/t3code-app")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = self.t / "restore"
        out.mkdir()
        subprocess.run(f'zstd -dc --long=27 "{self.vol}/MacBackup/archives/ai/t3code-app.tar.zst" | tar -xf - -C "{out}"',
                       shell=True, check=True, env={**os.environ, "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"})
        got = {str(p.relative_to(out / rel)) for p in (out / rel).rglob("*") if p.is_file() or p.is_symlink()}
        self.assertEqual(got, set(keep))
        for n in keep:
            self.assertEqual((out / rel / n).read_text(), f"data {n}")

    def test_shrunk_part_keeps_old_version(self):
        self.run_engine("run", "--mode", "auto")
        for i in range(5):
            (self.home / f"proj/f{i}.txt").unlink()
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)
        kept = list((self.vol / "MacBackup/kept/projects").glob("proj.*.tar.zst"))
        self.assertEqual(len(kept), 1)
        self.assertTrue(kept[0].with_name(kept[0].name.replace(".tar.zst", ".files.tsv")).exists())

    def test_bad_write_keeps_old_archive(self):
        self.run_engine("run", "--mode", "auto")
        arc = self.vol / "MacBackup/archives/projects/proj.tar.zst"
        before = arc.read_bytes()
        (self.home / "proj/f1.txt").write_text("new content")
        # a zstd that damages what it writes
        (self.bin / "zstd").write_text('#!/bin/sh\nZ=/opt/homebrew/bin/zstd; [ -x $Z ] || Z=/usr/local/bin/zstd\n'
                                       'case "$*" in *-dc*) exec $Z "$@";; *) $Z "$@" | head -c 200;; esac\n')
        (self.bin / "zstd").chmod(0o755)
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 1)
        self.assertEqual(arc.read_bytes(), before)
        self.assertTrue(self.index()["units"]["projects/proj"]["verify_ok"])
        self.assertEqual(list((self.vol / "MacBackup").rglob("*.part")), [])
        (self.bin / "zstd").unlink()
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)

    def test_low_space_retry_alert_recover(self):
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)
        big = self.home / "big"
        big.mkdir()
        (big / "x.bin").write_bytes(os.urandom(250 * MB))
        self.age(1.5)
        self.assertEqual(self.run_engine("auto").returncode, 1)
        self.run_engine("check")
        self.assertEqual(self.alerts(), "", "too early to alert")
        self.age(2.2)
        runs = len(self.index()["runs"])
        self.run_engine("auto")
        self.assertEqual(len(self.index()["runs"]), runs, "must wait retry_hours after a failure")
        self.run_engine("check")
        self.run_engine("check")
        self.assertEqual(self.alerts().count("No backup for 2 days"), 1, self.alerts())
        self.assertIn("Not enough space", self.alerts())
        self.stamp("last_reminder", hours=25)
        self.run_engine("check")
        self.assertEqual(self.alerts().count("No backup for 2 days"), 2, "again after a day while it is not fixed")
        (big / "x.bin").unlink()
        self.config(retry_hours=0)
        self.assertEqual(self.run_engine("auto").returncode, 0)
        self.assertIn("Backups work again", self.alerts())
        self.assertFalse((self.data / "state/problem.json").exists())

    def stamp(self, name, hours):
        """Pretend that this notification was sent `hours` ago."""
        (self.data / "state" / name).write_text(str(time.time() - hours * 3600))

    def test_weekly_report(self):
        self.config(report_hours=[0, 24], notification_language="ru")
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)
        self.run_engine("check")
        self.stamp("last_report", hours=6.9 * 24)
        self.run_engine("check")
        self.assertEqual(self.alerts(), "", "nothing during the first week")
        self.stamp("last_report", hours=7.1 * 24)
        self.run_engine("check")
        self.run_engine("check")
        self.assertEqual(self.alerts().count("С копиями всё в порядке"), 1, self.alerts())
        self.assertIn("Копий за неделю: 1, свежая ", self.alerts())
        # trouble: the reason instead of the report
        self.age(5)
        self.detach()
        self.stamp("last_report", hours=8 * 24)
        self.run_engine("check")
        self.assertEqual(self.alerts().count("С копиями всё в порядке"), 1)
        self.assertIn("Копии нет уже 5 дней", self.alerts())
        self.assertIn("Диск «vol» не подключён", self.alerts())

    def test_manual_run_notifies_only_from_the_app(self):
        self.assertEqual(self.run_engine("run", "--only", "projects/").returncode, 0)
        self.assertEqual(self.alerts(), "", "a run from a terminal or an agent must be silent")
        self.assertEqual(self.run_engine("run", env={"MACBACKUP_APP": "/x"}).returncode, 0)
        self.assertEqual(self.alerts().count("Backup is ready"), 1, self.alerts())

    def test_no_disk_alert(self):
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)
        self.age(3)
        self.detach()
        self.assertEqual(self.run_engine("auto").returncode, 0)
        self.run_engine("check")
        self.assertIn("not connected", self.alerts())
        self.attach()
        runs = len(self.index()["runs"])
        self.assertEqual(self.run_engine("auto").returncode, 0)
        self.assertEqual(len(self.index()["runs"]), runs + 1, "must start as soon as the disk is back")

    def test_stale_lock_and_not_due(self):
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)
        (self.data / "state/lock").write_text(str(os.getppid()))   # alive, but not a backup engine
        self.age(1)
        runs = len(self.index()["runs"])
        self.assertEqual(self.run_engine("auto").returncode, 0)
        self.assertEqual(len(self.index()["runs"]), runs + 1)
        self.run_engine("auto")
        self.assertEqual(len(self.index()["runs"]), runs + 1, "not due yet")


if __name__ == "__main__":
    unittest.main()
