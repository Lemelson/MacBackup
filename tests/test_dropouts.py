#!/usr/bin/env python3
"""A loose cable: the disk image is pulled out by force again and again while the engine works.
Run: python3 tests/test_dropouts.py"""
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine  # noqa: E402

MB = 1024**2
Base = test_engine.EngineTest


class DropoutTest(unittest.TestCase):
    tearDown, attach, detach, config, run_engine, index = (
        Base.tearDown, Base.attach, Base.detach, Base.config, Base.run_engine, Base.index)

    def setUp(self):
        Base.setUp(self)
        self.drops = 0
        for i in range(6):
            d = self.home / f"big{i}"
            d.mkdir()
            for j in range(3):
                (d / f"{j}.bin").write_bytes(os.urandom(4 * MB))

    def shaking(self, *args, on=(0.3, 1.5), off=(0.05, 1.0)):
        """Run the engine while the cable keeps losing contact."""
        stop = threading.Event()

        def shake():
            while not stop.wait(random.uniform(*on)):
                self.detach()
                self.drops += 1
                time.sleep(random.uniform(*off))
                for _ in range(20):
                    try:
                        self.attach()
                        break
                    except subprocess.CalledProcessError:
                        time.sleep(0.2)

        t = threading.Thread(target=shake)
        t.start()
        try:
            return self.run_engine(*args)
        finally:
            stop.set()
            t.join()

    def events(self, name):
        lines = (self.data / "logs/runs.jsonl").read_text().splitlines()
        return [e for e in map(json.loads, lines) if e["event"] == name]

    def assert_restores(self):
        out = self.t / "restore"
        shutil.rmtree(out, ignore_errors=True)
        subprocess.run(["/bin/bash", str(self.vol / "MacBackup/restore.sh"), "projects", str(out)], check=True, capture_output=True,
                       env={"HOME": str(self.home), "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"})
        for u in ("proj", *(f"big{i}" for i in range(6))):
            self.assertEqual({p.name for p in (out / u).iterdir()}, {p.name for p in (self.home / u).iterdir()})
            for f in (self.home / u).iterdir():
                self.assertEqual((out / u / f.name).read_bytes(), f.read_bytes(), f)

    def assert_clean(self, r):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertGreater(self.drops, 0)
        for bad in ("unit_fail", "verify_fail", "run_fail", "run_interrupted"):
            self.assertEqual(self.events(bad), [], r.stdout)
        self.assertTrue(all(u["verify_ok"] for u in self.index()["units"].values()))
        self.assertEqual([p for p in (self.vol / "MacBackup").rglob("*") if p.name.endswith((".part", ".tsv.tmp"))], [])
        self.assertFalse((self.data / "state/staging").exists())

    def test_backup_survives_dropouts(self):
        self.assert_clean(self.shaking("run", "--mode", "auto"))
        self.assertGreater(len(self.events("disk_lost")), 0)
        self.assert_restores()
        # nothing changed: a dropout while comparing must not make the engine rebuild parts
        made = {k: u["created_at"] for k, u in self.index()["units"].items() if k.startswith("projects/")}
        time.sleep(1.1)
        self.assert_clean(self.shaking("run", "--mode", "auto"))
        self.assertEqual({k: u["created_at"] for k, u in self.index()["units"].items() if k.startswith("projects/")}, made)
        self.assert_clean(self.shaking("verify", "--all"))

    def test_replacing_archives_survives_dropouts(self):
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)
        for i in range(6):      # most of each part is gone: the old version must end up in kept/, whole
            (self.home / f"big{i}/0.bin").unlink()
        self.assert_clean(self.shaking("run", "--mode", "auto"))
        self.assert_restores()
        for i in range(6):
            kept = list((self.vol / "MacBackup/kept/projects").glob(f"big{i}.*.tar.zst"))
            self.assertEqual(len(kept), 1)
            self.assertTrue(kept[0].with_name(kept[0].name.replace(".tar.zst", ".files.tsv")).exists())

    def test_changes_survive_dropouts(self):
        # parts big enough to be updated with changes; the disk image has room for two of them
        for i in range(6):
            if i > 1:
                shutil.rmtree(self.home / f"big{i}")
                (self.home / f"big{i}").mkdir()
            else:
                (self.home / f"big{i}/large.bin").write_bytes(os.urandom(20 * MB))
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)
        main = {i: (self.vol / f"MacBackup/archives/projects/big{i}.tar.zst").read_bytes() for i in (0, 1)}
        for i in (0, 1):
            (self.home / f"big{i}/0.bin").write_bytes(os.urandom(6 * MB))
            (self.home / f"big{i}/small.txt").write_text("new")
        for i in (2, 3):
            (self.home / f"big{i}/new.bin").write_bytes(os.urandom(4 * MB))
        self.assert_clean(self.shaking("run", "--mode", "auto"))
        for i in (0, 1):
            self.assertEqual((self.vol / f"MacBackup/archives/projects/big{i}.tar.zst").read_bytes(), main[i])
            self.assertTrue((self.vol / f"MacBackup/archives/projects/big{i}+changes.tar.zst").exists())
        self.assert_restores()
        self.assert_clean(self.shaking("verify", "--all"))

    def test_without_staging_on_the_mac(self):
        self.config(stage_on_mac=False)
        self.assert_clean(self.shaking("run", "--mode", "auto", on=(2, 4)))
        self.assert_restores()

    def test_plain_folder_copies(self):
        self.config(mirror_folders=[{"id": "media/v", "source": str(self.home / "big0"), "dest": "v"}],
                    home_skip=[f"big{i}" for i in range(1, 6)])
        self.assert_clean(self.shaking("run", "--mode", "auto"))
        for f in (self.home / "big0").iterdir():
            self.assertEqual((self.vol / "v" / f.name).read_bytes(), f.read_bytes())

    def test_damaged_file_in_a_plain_copy_is_copied_again(self):
        """After a dropout the size and the date may be right and the contents not: rsync skips such a file for ever."""
        self.config(mirror_folders=[{"id": "media/v", "source": str(self.home / "big0"), "dest": "v"}],
                    home_skip=[f"big{i}" for i in range(6)])
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)
        src = self.home / "big0/0.bin"
        copy, st = self.vol / "v/0.bin", src.stat()
        copy.write_bytes(bytes(st.st_size))
        os.utime(copy, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)
        self.assertEqual(copy.read_bytes(), src.read_bytes())
        self.assertEqual(copy.stat().st_mtime, st.st_mtime)
        self.assertTrue(self.index()["units"]["media/v"]["verify_ok"])
        self.assertEqual({p.name for p in (self.vol / "v").iterdir()}, {p.name for p in (self.home / "big0").iterdir()})

    def test_restore_survives_dropouts(self):
        """restore.sh waits for the disk and starts the same part again; the script itself lies on that disk."""
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)
        for i in range(6):
            (self.home / f"big{i}/0.bin").write_bytes(os.urandom(1000 + i))
        (self.home / "proj/gone.txt").write_text("x")
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)
        (self.home / "proj/gone.txt").unlink()
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)
        out = self.t / "restore"
        p = subprocess.Popen(["/bin/bash", str(self.vol / "MacBackup/restore.sh"), "projects", str(out)], cwd=self.vol / "MacBackup",
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             env={"HOME": str(self.home), "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"})
        for part in ("big1", "big4"):                  # pull the disk out while this part is being unpacked
            end = time.time() + 60
            while not (out / part).exists() and time.time() < end:
                time.sleep(0.005)
            self.detach()
            time.sleep(1.5)
            self.attach()
        said = p.communicate(timeout=120)[0]
        self.assertEqual(p.returncode, 0, said)
        self.assertIn(said.count("The drive was disconnected"), (1, 2), said)
        for u in ("proj", *(f"big{i}" for i in range(6))):
            self.assertEqual({f.name for f in (out / u).iterdir()}, {f.name for f in (self.home / u).iterdir()})
            for f in (self.home / u).iterdir():
                self.assertEqual((out / u / f.name).read_bytes(), f.read_bytes(), f)
        r = subprocess.run(["/bin/bash", str(self.vol / "MacBackup/restore.sh"), "all", str(self.t / "calm")], capture_output=True, text=True,
                           env={"HOME": str(self.home), "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin"})
        self.assertEqual((r.returncode, r.stderr), (0, ""), "no false alarms")

    def test_long_absence_pauses_then_resumes(self):
        self.config(disk_wait_minutes=0.05)
        threading.Timer(1.5, self.detach).start()
        r = self.run_engine("run", "--mode", "auto")
        if r.returncode == 0:
            self.skipTest("the backup was faster than the unplugging")
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        self.assertEqual(self.events("unit_fail"), [])
        self.assertFalse((self.data / "state/staging").exists())
        self.attach()
        self.assertEqual(self.run_engine("auto").returncode, 0)
        self.assert_restores()


if __name__ == "__main__":
    unittest.main()
