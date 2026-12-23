#!/usr/bin/env python3
"""Tests of the pace: when the backup speeds up, slows down and pauses, and that a pause breaks nothing.
The rules get invented sensor readings and an invented clock. The rest runs the real engine with replaced sensors.
Run: python3 tests/test_pace.py"""
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True
import test_engine  # noqa: E402

sys.path.insert(0, str(test_engine.ENGINE.parent))
import macbackup as m  # noqa: E402

FREE = dict(battery=False, charge=80, drain_w=0.0, load_w=40.0, adapter_w=100, heat=0, memory=1, cpu=10.0, cpu_app="x", gpu=20.0, disk=1.0, disk_app="x")
MB = 1024 * 1024


class RulesTest(unittest.TestCase):
    def setUp(self):
        self.rules, self.now = m.PaceRules(dict(m.DEFAULTS)), 0.0

    def feed(self, seconds, on_disk=False, **what):
        """The sensors say this for so many seconds. Returns the modes seen."""
        seen = []
        for _ in range(int(seconds / 2)):
            self.now += 2
            self.rules.update(m.Sample(**{**FREE, **what}), self.now, on_disk)
            seen.append(self.rules.mode)
        return seen

    def fast(self):
        self.feed(60)
        self.assertEqual(self.rules.mode, m.FAST)

    def why(self):
        return self.rules.reason[0]

    def test_starts_quiet_then_speeds_up(self):
        self.assertEqual(self.feed(8), [m.QUIET] * 4)
        self.fast()
        self.assertEqual(self.why(), "p_free")

    def test_slows_down_quickly_and_speeds_up_after_calm(self):
        self.fast()
        self.assertEqual(self.feed(2, cpu=95), [m.FAST])        # one jump proves nothing
        self.feed(2)
        self.assertEqual(self.feed(4, cpu=60), [m.FAST, m.QUIET])
        self.assertEqual(self.why(), "p_cpu")
        self.assertEqual(set(self.feed(40)), {m.QUIET})
        self.assertEqual(self.feed(10)[-1], m.FAST)

    def test_leaves_a_pause_one_step_at_a_time(self):
        self.fast()
        self.assertEqual(self.feed(4, cpu=95)[-1], m.PAUSE)
        self.assertEqual(set(self.feed(18)), {m.PAUSE})
        self.assertEqual(self.feed(6)[-1], m.QUIET)
        self.assertEqual(set(self.feed(40)), {m.QUIET})
        self.assertEqual(self.feed(10)[-1], m.FAST)

    def test_no_jitter(self):
        self.fast()
        modes = []
        for _ in range(60):                                      # 20 minutes of bursts
            modes += self.feed(8, cpu=65) + self.feed(12)
        self.assertEqual(sum(a != b for a, b in zip(modes, modes[1:])), 1)
        self.setUp()
        self.fast()
        modes = [x for i in range(300) for x in self.feed(2, cpu=(52, 57)[i % 2])]      # around the limit
        self.assertLessEqual(sum(a != b for a, b in zip(modes, modes[1:])), 1)

    def test_battery(self):
        self.fast()
        self.assertEqual(self.feed(2, battery=True, charge=79), [m.QUIET])
        self.assertEqual(set(self.feed(3600, battery=True, charge=60)), {m.QUIET})      # never fast
        self.assertEqual(self.feed(2, battery=True, charge=49), [m.PAUSE])
        self.assertEqual(self.why(), "p_low")
        self.assertEqual(set(self.feed(60, battery=True, charge=54)), {m.PAUSE})
        self.assertEqual(self.feed(60, battery=True, charge=56)[-1], m.QUIET)

    def test_weak_charger(self):
        self.fast()
        self.assertEqual(self.feed(4, drain_w=6.0)[-1], m.QUIET)
        self.assertEqual(set(self.feed(280)), {m.QUIET})         # our own work may be the reason: a long wait
        self.fast()
        self.assertEqual(self.feed(4, load_w=90.0)[-1], m.QUIET)

    def test_heat_render_memory(self):
        for what, mode in ((dict(heat=1), m.QUIET), (dict(heat=2), m.PAUSE), (dict(render="Blender"), m.PAUSE),
                           (dict(memory=2), m.QUIET), (dict(memory=4), m.PAUSE)):
            with self.subTest(what):
                self.setUp()
                self.fast()
                self.assertEqual(self.feed(2, **what), [mode])
        self.setUp()
        self.fast()
        self.assertEqual(self.feed(4, gpu=90.0)[-1], m.PAUSE)

    def test_film_owns_the_disk(self):
        self.fast()
        self.assertEqual(self.feed(2, media="Plex Media Server"), [m.QUIET])            # we work on the Mac only
        self.assertEqual(self.feed(2, on_disk=True, media="Plex Media Server"), [m.PAUSE])

    def test_long_hold_after_heat_survives_other_reasons(self):
        for what in (dict(heat=1), dict(drain_w=9.0)):
            with self.subTest(what):
                self.setUp()
                self.fast()
                self.feed(4, **what)
                self.feed(20, cpu=95)
                self.assertNotIn(m.FAST, self.feed(270))
                self.assertEqual(self.feed(60)[-1], m.FAST)

    def test_sure_reasons_do_not_wait_for_doubtful_ones(self):
        for what in (dict(battery=True), dict(heat=1), dict(blind=["power"])):
            with self.subTest(what):
                self.setUp()
                self.fast()
                self.assertEqual(self.feed(4, cpu=95, **what), [m.QUIET, m.PAUSE])

    def test_one_jump_is_never_counted_twice(self):
        self.fast()
        self.assertEqual(self.feed(2, cpu=95), [m.FAST])
        self.assertEqual(self.feed(10, cpu=95, fresh=False), [m.FAST] * 5)
        self.fast()
        self.feed(4, cpu=60)
        for _ in range(5):                                       # one jump of the power every minute holds nothing back
            self.feed(2, load_w=95.0)
            self.feed(58)
        self.assertEqual(self.rules.mode, m.FAST)
        self.feed(2, load_w=95.0)
        self.now += 3600                                         # asleep between the two jumps
        self.feed(2, load_w=95.0)
        self.feed(60)
        self.assertEqual(self.rules.mode, m.FAST)

    def test_disk_limit_is_lower_while_we_use_the_disk(self):
        self.fast()
        self.assertEqual(self.feed(2, disk=105.0), [m.FAST])
        self.assertEqual(self.feed(2, on_disk=True, disk=105.0, fresh=False), [m.QUIET])

    def test_blind_is_never_faster(self):
        self.assertEqual(set(self.feed(600, blind=["power"], battery=None, drain_w=None)), {m.QUIET})
        self.fast()
        self.assertEqual(self.feed(2, blind=["programs"], cpu=None), [m.QUIET])
        self.feed(4, cpu=95)
        self.assertEqual(set(self.feed(600, blind=["programs"], cpu=None)), {m.PAUSE})

    def test_sleep_starts_the_calm_anew(self):
        self.fast()
        self.feed(4, cpu=60)
        self.feed(30)
        self.now += 3600
        self.assertEqual(set(self.feed(40)), {m.QUIET})

    def test_settings(self):
        self.rules.cfg["pace"] = "quiet"
        self.assertEqual(set(self.feed(600)), {m.QUIET})
        self.assertEqual(self.feed(4, cpu=95)[-1], m.PAUSE)      # "quiet" still gives way to a render

    def test_every_reason_has_words(self):
        for key in ("start free calm cpu gpu disk media render heat battery low charger memory blind set pinned").split():
            for lang in ("en", "ru"):
                self.assertTrue(m.T("p_" + key, lang, n=5, app="x"))


class SensorsTest(unittest.TestCase):
    def test_real_sensors(self):
        s = m.Sensors()
        s.read()
        time.sleep(1)
        r = s.read()
        self.assertEqual(r.blind, [])
        for v, top in ((r.cpu, 100), (r.gpu, 100), (r.heat, 60), (r.memory, 4)):
            self.assertTrue(0 <= v <= top, r)

    def test_own_work_is_not_foreign(self):
        """Four busy children of ours: we do not count them, an outsider looking at the same moment does."""
        outsider = subprocess.Popen(["sleep", "30"])
        kids = [subprocess.Popen([sys.executable, "-c", "while True: pass"]) for _ in range(4)]
        ours, theirs = m.Sensors(), m.Sensors()
        theirs.pid = outsider.pid
        used = lambda: sum(ours.before["table"][k.pid][2] for k in kids)  # noqa: E731
        try:
            time.sleep(0.5)
            ours.read()
            theirs.read()
            before, at = used(), ours.before["at"]
            time.sleep(3)
            a, b = ours.read(), theirs.read()
            share = 100 * (used() - before) / (ours.before["at"] - at) / ours.cores      # what the children took, in %
            self.assertTrue({k.pid for k in kids} <= set(a.children))
            self.assertGreater(share, 3)
            self.assertGreater(b.cpu - a.cpu, share / 2, (a, b))
        finally:
            for k in (*kids, outsider):
                k.kill()
                k.wait()

    def test_frequent_looks_do_not_blind(self):
        s = m.Sensors()
        s.read()
        time.sleep(1.2)
        self.assertIsNotNone(s.read().cpu)
        for _ in range(8):
            time.sleep(0.15)
            self.assertIsNotNone(s.read().cpu)

    def test_one_burst_of_the_disk_is_nothing(self):
        s = m.Sensors()
        s.out = lambda *a: b"%d 0 31 0:00.00 x\n77777 0 31 0:00.00 torrent\n" % s.pid
        seen, moved = [], 0
        for step in (0, 900, 0, 900, 900):
            moved += step * MB
            s.bytes_moved = lambda pid: (moved, 0)  # noqa: B023
            r = m.Sample()
            s.programs(r)
            seen.append((r.disk or 0) > 100)
            time.sleep(1.05)
        self.assertEqual(seen, [False] * 4 + [True])

    def test_player_that_only_writes_is_not_playing(self):
        s = m.Sensors()
        s.media_apps = {"python-player"}
        for got, put, playing in ((0, 40 * MB, ""), (40 * MB, 0, "python-player")):
            with self.subTest(got=got):
                s.before, s.latest = {}, {}
                s.played.clear()
                table = lambda: b"%d 0 31 0:00.00 x\n77777 0 31 0:00.00 python-player\n" % s.pid  # noqa: B023
                s.out = lambda *a: table()
                s.bytes_moved = lambda pid: (0, 0)
                s.programs(m.Sample())
                time.sleep(1.1)
                s.bytes_moved = lambda pid: (got, put)  # noqa: B023
                r = m.Sample()
                s.programs(r)
                self.assertEqual(r.media, playing)


class FilesTest(unittest.TestCase):
    """What is read for the archive is one version of the file, whatever its program does meanwhile."""

    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="macbackup-files-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.t)]))
        self.addCleanup(setattr, m, "FILE_COPY", m.FILE_COPY)
        m.FILE_COPY = self.t / "copy"

    def writing(self, f, size):
        stop = threading.Event()

        def go():
            i = 0
            while not stop.is_set():
                i = (i + 1) % 250
                with open(f, "r+b") as w:
                    w.write(bytes([i]) * size)

        t = threading.Thread(target=go)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(stop.set)

    def test_no_clone_and_never_still(self):
        """Not on APFS: a quiet file is copied, a restless one is refused instead of archived as a mix."""
        self.addCleanup(setattr, m, "clone_file", m.clone_file)
        m.FILE_COPY.mkdir()
        m.clone_file = lambda *a: None
        f = self.t / "f"
        f.write_bytes(b"x" * (8 * MB))
        r, size, copy = m.open_steady(str(f))
        with r:
            self.assertEqual((size, r.read()), (8 * MB, f.read_bytes()))
        self.writing(f, 8 * MB)
        time.sleep(0.05)
        with self.assertRaises(OSError):
            for _ in range(20):
                m.open_steady(str(f))[0].close()

    def test_no_clone_and_replaced_by_a_longer_file(self):
        self.addCleanup(setattr, m, "clone_file", m.clone_file)
        self.addCleanup(setattr, m.shutil, "copyfileobj", m.shutil.copyfileobj)
        m.FILE_COPY.mkdir()
        m.clone_file = lambda *a: None
        f, real = self.t / "f", m.shutil.copyfileobj
        f.write_bytes(b"1" * (5 * MB))

        def swap(a, b, n=0):
            (self.t / "new").write_bytes(b"2" * (7 * MB))
            os.replace(self.t / "new", f)
            real(a, b, n)
        m.shutil.copyfileobj = swap
        r, size, copy = m.open_steady(str(f))
        with r:
            data = r.read()
        self.assertIn((size, data), ((5 * MB, b"1" * (5 * MB)), (7 * MB, b"2" * (7 * MB))))

    def test_damaged_database_and_failed_snapshot(self):
        db, c = self.database("d.db")
        c.execute("insert into t select randomblob(900) from (with recursive n(i) as (select 1 union all select i+1 from n where i<200) select i from n)")
        c.execute("pragma wal_checkpoint(truncate)")
        with self.assertRaises(OSError):                         # nowhere to write: an error, not "a damaged database"
            m.locked_sqlite_snapshot(str(db), self.t / "no such folder/snap")
        real = os.stat
        self.addCleanup(setattr, os, "stat", real)

        def broken(p, *a, **k):
            if str(p).endswith("-wal"):
                raise OSError(5, "Input/output error", p)
            return real(p, *a, **k)
        os.stat = broken
        with self.assertRaises(OSError):                         # an unreadable journal is not "no journal"
            m.locked_sqlite_snapshot(str(db), self.t / "snap")
        os.stat = real
        bad = self.t / "bad.db"
        bad.write_bytes(b"SQLite format 3\x00" + b"\x07" * 9000)
        self.assertFalse(m.locked_sqlite_snapshot(str(bad), self.t / "snap"))

    def database(self, name):
        db = self.t / name
        c = sqlite3.connect(db, isolation_level=None)
        self.addCleanup(c.close)
        c.execute("pragma journal_mode=wal")
        c.execute("pragma locking_mode=exclusive")
        c.execute("create table t(x)")
        c.execute("insert into t values(1)")
        return db, c

    def test_locked_database_keeps_its_last_records(self):
        """Its program never lets go, and the last record is only in the journal."""
        db, c = self.database("a.db")
        c.execute("pragma wal_checkpoint(truncate)")
        c.execute("insert into t values(2)")
        self.assertTrue(m.locked_sqlite_snapshot(str(db), self.t / "snap"))
        got = sqlite3.connect(self.t / "snap")
        self.assertEqual([r[0] for r in got.execute("select x from t order by x")], [1, 2])
        self.assertEqual(got.execute("pragma integrity_check").fetchone()[0], "ok")
        got.close()
        self.assertEqual(list(m.FILE_COPY.iterdir()), [])

    def test_locked_database_that_keeps_changing(self):
        db, c = self.database("b.db")
        stop = time.time() + 3
        n = 2
        seen = 0
        while time.time() < stop:
            for _ in range(20):
                c.execute("insert into t values(?)", (n,))
                n += 1
            if n % 200 < 20:
                c.execute("pragma wal_checkpoint(truncate)")
            self.assertTrue(m.locked_sqlite_snapshot(str(db), self.t / "snap"))
            got = sqlite3.connect(self.t / "snap")
            self.assertEqual(got.execute("select count(*) from t").fetchone()[0], n - 1)
            got.close()
            (self.t / "snap").unlink()
            seen += 1
        self.assertGreater(seen, 3)

    def test_databases_without_an_extension(self):
        db, c = self.database("History")
        self.assertTrue(m.is_sqlite(str(db)))
        (self.t / "Notes").write_text("x")
        self.assertFalse(m.is_sqlite(str(self.t / "Notes")))

    def test_signal_inside_a_wait(self):
        """SIGTERM while the engine waits: must end the wait, not block it for ever."""
        code = (f"import sys, signal; sys.path.insert(0, {str(test_engine.ENGINE.parent)!r}); import macbackup as m\n"
                "signal.signal(signal.SIGTERM, m.ask_to_stop); print('ready', flush=True)\n"
                "while not m.CANCEL.wait(0.0001): pass\nprint('stopped')")
        for _ in range(8):
            p = subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE, text=True)
            p.stdout.readline()
            p.send_signal(signal.SIGTERM)
            self.assertIn("stopped", p.communicate(timeout=10)[0])

    def test_replacement_is_finished_when_the_disk_drops_and_someone_cancels(self):
        class S:
            d = {"message": ""}
            set = event = say = lambda self, *a, **k: None
        self.addCleanup(setattr, m, "disk_ok", m.disk_ok)
        self.addCleanup(setattr, m.CANCEL, "on", False)
        there = iter([True, False, False, True])
        m.disk_ok = lambda: next(there, True)
        m.CANCEL.on = True
        steps = []

        def step():
            steps.append(1)
            if len(steps) == 1:
                raise OSError(5, "gone")
            return "done"
        self.assertEqual(m.DiskGuard(S(), S()).run(step, finish=True), "done")
        with self.assertRaises(m.Cancelled):
            m.DiskGuard(S(), S()).run(step)


# On a Mac busy with other work the engine, in background priority, needs longer: TEST_PATIENCE=5 python3 tests/test_pace.py
PATIENCE = float(os.environ.get("TEST_PATIENCE", 1))

# The engine with replaced sensors: "busy" while the file `busy` exists. pause_at(name) creates it when a function is entered
# (at its n-th call) and waits until the pause has really begun.
FAKE = r'''
import os, threading, time
from pathlib import Path
BUSY = Path(os.environ["BUSY"])
PATIENCE = float(os.environ.get("TEST_PATIENCE", 1))
m.PACE_TICK, m.PACE_CALM_PAUSE, m.PACE_CALM_START = 0.05, 0.2, 0.2
m.CFG = {**m.CFG, "pace": "auto", "pace_calm_seconds": 0.2}
real_read = m.Sensors.read
def read(self):
    s = m.Sample(battery=False, charge=80, drain_w=0.0, heat=0, memory=1, gpu=1.0, disk=0.0, cpu=95.0 if BUSY.exists() else 1.0, cpu_app="Render")
    s.children = [int(p) for p in m.subprocess.run(["pgrep", "-P", str(os.getpid())], capture_output=True, text=True).stdout.split()]
    return s
m.Sensors.read = read
def pause_at(name, nth=1, obj=m, before=lambda: None):
    real, calls = getattr(obj, name), [0]
    def f(*a, **k):
        calls[0] += 1
        if calls[0] == nth:
            before(); BUSY.touch()
            t = time.time()
            while m.PACE.mode != m.PAUSE and time.time() < t + 20 * PATIENCE: time.sleep(0.01)
        return real(*a, **k)
    setattr(obj, name, f)
'''


class PausedEngineTest(unittest.TestCase):
    tearDown, attach, detach, config, index = (
        getattr(test_engine.EngineTest, n) for n in ("tearDown", "attach", "detach", "config", "index"))

    def setUp(self):
        test_engine.EngineTest.setUp(self)
        self.busy = self.t / "busy"
        (self.home / "big").mkdir()
        for i in range(3):
            (self.home / f"big/{i}.bin").write_bytes(os.urandom(12 * MB))

    def start(self, patch, *args):
        code = (f"import sys; sys.path.insert(0, {str(test_engine.ENGINE.parent)!r}); import macbackup as m\n{FAKE}\n{patch}\n"
                f"sys.argv = ['macbackup.py', *{list(args)!r}]; sys.exit(m.main())")
        env = {**os.environ, "HOME": str(self.home), "PATH": f"{self.bin}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
               "PYTHONDONTWRITEBYTECODE": "1", "BUSY": str(self.busy)}
        env.pop("MACBACKUP_DATA", None)
        self.p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        self.addCleanup(lambda: self.p.poll() is None and self.p.kill())
        return self.p

    def status(self):
        return json.loads((self.data / "state/status.json").read_text())

    def wait_paused(self):
        t = time.time()
        while time.time() < t + 40 * PATIENCE:
            try:
                if self.status().get("waiting_since"):
                    return self.status()
            except (OSError, ValueError):
                pass
            if self.p.poll() is not None:
                self.fail("ended without a pause:\n" + self.p.stdout.read())
            time.sleep(0.1)
        self.fail("no pause")

    def finish(self, code=0):
        out = self.p.communicate(timeout=60 * PATIENCE)[0]
        self.assertEqual(self.p.returncode, code, out)
        return out

    def children(self):
        return subprocess.run(["pgrep", "-P", str(self.p.pid)], capture_output=True, text=True).stdout.split()

    def assert_restores(self, unit="big"):
        out = self.t / "restore"
        out.mkdir()
        subprocess.run(f'zstd -dc --long=27 "{self.vol}/MacBackup/archives/projects/{unit}.tar.zst" | tar -xf - -C "{out}"',
                       shell=True, check=True, env={**os.environ, "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"})
        for f in (self.home / unit).iterdir():
            self.assertEqual((out / unit / f.name).read_bytes(), f.read_bytes(), f)

    def test_pause_and_go_on_at_every_step(self):
        """Compressing, checking, copying to the disk: stop there, stay stopped, then finish with whole archives."""
        for step in ("archive_unit", "verify_archive", "copy_to_disk"):
            with self.subTest(step):
                self.start(f"pause_at({step!r})", "run", "--force", "--only", "projects/big")
                s = self.wait_paused()
                self.assertEqual((s["pace"], s["pace_reason"]), ("pause", "Other programs are working: 95% of the processor (Render)"))
                before = self.status()["bytes_done"]
                time.sleep(2.2)
                s = self.status()
                self.assertEqual((s["bytes_done"], s["speed_bps"], s["eta_seconds"]), (before, 0.0, None))
                self.busy.unlink()
                self.finish()
                self.assert_restores()
                subprocess.run(["rm", "-r", str(self.t / "restore")])
        self.assertIn('"event": "pace"', (self.data / "logs/runs.jsonl").read_text())

    def test_stop_during_a_pause(self):
        for step in ("archive_unit", "verify_archive", "copy_to_disk"):
            for how in ("cancel", "SIGTERM"):
                with self.subTest(step=step, how=how):
                    self.start(f"pause_at({step!r})", "run", "--force", "--only", "projects/big")
                    self.wait_paused()
                    kids = self.children()
                    if how == "cancel":
                        (self.data / "state/cancel").touch()
                    else:
                        self.p.send_signal(signal.SIGTERM)
                    self.finish(4)
                    alive = [k for k in kids if subprocess.run(["ps", "-o", "comm=", "-p", k], capture_output=True, text=True).stdout.strip().endswith("zstd")]
                    self.assertEqual(alive, [])
                    self.assertFalse((self.data / "state/lock").exists())
                    self.assertFalse((self.data / "state/file-copy").exists())
                    self.busy.unlink()

    def test_stopped_by_a_person_is_not_started_again(self):
        """The scheduler wakes up with every disk that is mounted. It goes on after a shutdown, not after "Stop"."""
        def runs():
            return (self.data / "logs/runs.jsonl").read_text().count('"event": "run_start"')

        def stop(how, *args):
            self.start("pause_at('archive_unit')", *args)
            self.wait_paused()
            (self.data / "state/cancel").touch() if how == "person" else self.p.send_signal(signal.SIGTERM)
            self.finish(4)
            self.busy.unlink()

        def auto():
            before = runs()
            self.start("", "auto")
            self.finish()
            return runs() - before
        stop("shutdown", "run", "--mode", "auto")
        self.assertTrue((self.data / "state/pending.json").exists())
        stop("person", "auto")                                          # goes on by itself, then somebody presses the button
        self.assertFalse((self.data / "state/pending.json").exists())
        self.assertEqual(auto(), 0)
        (self.data / "state/stopped").write_text(str(time.time() - 3.1 * 3600))
        self.assertEqual(auto(), 1, "there is still no backup: after retry_hours it tries again")
        stop("person", "run", "--force")                                # there is a fresh one now
        (self.data / "state/stopped").unlink()
        self.assertEqual(auto(), 0, "nothing is left to finish")

    def test_sigterm_never_splits_the_replacement(self):
        """The signal arrives between the archive and its list of files: both are replaced before the engine stops."""
        self.start("", "run", "--only", "projects/big")
        self.finish()
        (self.home / "big/0.bin").write_bytes(os.urandom(12 * MB))
        self.start("""
real = os.replace
def replace(a, b, **k):
    real(a, b, **k)
    if str(b).endswith("big.tar.zst"): os.kill(os.getpid(), 15); time.sleep(0.2)
os.replace = replace
real2 = m.Path.replace
def replace2(self, b):
    r = real2(self, b)
    if str(b).endswith("big.tar.zst"): os.kill(os.getpid(), 15); time.sleep(0.2)
    return r
m.Path.replace = replace2""", "run", "--only", "projects/big")
        self.p.communicate(timeout=60 * PATIENCE)
        self.start("", "verify", "--all")
        self.finish()
        self.assert_restores()

    def test_file_rewritten_during_a_pause(self):
        """Half of the old version plus half of the new one must never be archived."""
        f = self.home / "big/0.bin"
        f.write_bytes(b"A" * (40 * MB))
        self.start("""
real = m.HashingReader.read
reads = [0]
def read(self, n=-1):
    reads[0] += 1
    if reads[0] == 5:
        BUSY.touch()
        while m.PACE.mode != m.PAUSE: time.sleep(0.01)
    return real(self, n)
m.HashingReader.read = read""", "run", "--only", "projects/big")
        self.wait_paused()
        with open(f, "r+b") as w:
            w.write(b"B" * (40 * MB))
        self.busy.unlink()
        self.finish()
        with subprocess.Popen(["/opt/homebrew/bin/zstd" if os.path.exists("/opt/homebrew/bin/zstd") else "zstd", "-dc", "--long=27",
                               str(self.vol / "MacBackup/archives/projects/big.tar.zst")], stdout=subprocess.PIPE) as z, \
                tarfile.open(fileobj=z.stdout, mode="r|") as tar:
            data = next(tar.extractfile(x).read() for x in tar if x.name == "big/0.bin")
        self.assertEqual((len(data), len(set(data))), (40 * MB, 1))

    def test_unreadable_file_keeps_the_old_archive(self):
        """A read error must not turn into an archive without the file."""
        self.start("", "run", "--only", "projects/big")
        self.finish()
        old = self.index()["units"]["projects/big"]["archive_sha256"]
        self.start("""
real = m.open_steady
def f(path):
    if path.endswith("1.bin"): raise OSError(5, "Input/output error", path)
    return real(path)
m.open_steady = f""", "run", "--force", "--only", "projects/big")
        self.finish(1)
        self.assertEqual(self.index()["units"]["projects/big"]["archive_sha256"], old)
        self.assert_restores()

    def test_database_with_a_long_name(self):
        """The journal appears after the folder was listed; the last record is only there, and the name is as long as it gets."""
        db = self.home / "big" / ("n" * 243 + ".db")
        c = sqlite3.connect(db, isolation_level=None)
        self.addCleanup(c.close)
        for q in ("pragma journal_mode=wal", "create table t(x)", "pragma wal_checkpoint(truncate)", "insert into t values(1)"):
            c.execute(q)
        self.start("""
real = m.archive_unit
def f(u, *a):
    u.entries = [e for e in u.entries if not e.path.endswith(("-wal", "-shm"))]
    return real(u, *a)
m.archive_unit = f""", "run", "--only", "projects/big")
        self.finish()
        out = self.t / "restore"
        out.mkdir()
        subprocess.run(f'zstd -dc --long=27 "{self.vol}/MacBackup/archives/projects/big.tar.zst" | tar -xf - -C "{out}"',
                       shell=True, check=True, env={**os.environ, "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"})
        got = sqlite3.connect(out / "big" / db.name)
        self.assertEqual(got.execute("select count(*) from t").fetchone()[0], 1)
        got.close()

    def test_disk_lost_during_a_pause(self):
        self.start("pause_at('copy_to_disk')", "run", "--force", "--only", "projects/big")
        self.wait_paused()
        self.detach()
        time.sleep(1.5)
        self.busy.unlink()
        self.attach()
        self.finish()
        self.assertIn('"event": "disk_back"', (self.data / "logs/runs.jsonl").read_text())
        self.assert_restores()

    def test_folder_copy_freezes(self):
        """rsync knows nothing about the pace: it does not start during a pause, and is frozen by a later one."""
        (self.home / "Films").mkdir()
        (self.home / "Films/a.bin").write_bytes(os.urandom(8 * MB))
        self.config(mirror_folders=[{"id": "media/films", "title": "Films", "source": str(self.home / "Films"), "dest": "Films"}])
        started, copy = self.t / "started", self.vol / "Films/a.bin"
        for patch, script, starts in (("pause_at('run_pausable')", "", False), ("", 'touch "$BUSY"; sleep 2', True)):
            with self.subTest(starts=starts):
                started.unlink(missing_ok=True)
                copy.unlink(missing_ok=True)
                (self.bin / "rsync").write_text(f'#!/bin/bash\nif [ ! -e "{started}" ]; then touch "{started}"; {script or ":"}; fi\nexec /usr/bin/rsync "$@"\n')
                (self.bin / "rsync").chmod(0o755)
                self.start(patch, "run", "--only", "media/")
                self.wait_paused()
                time.sleep(4)
                self.assertEqual((started.exists(), copy.exists()), (starts, False))
                self.busy.unlink()
                self.finish()
                self.assertEqual(copy.read_bytes(), (self.home / "Films/a.bin").read_bytes())

    def test_nothing_stays_frozen_when_the_engine_is_killed(self):
        (self.home / "Films").mkdir()
        (self.home / "Films/a.bin").write_bytes(b"x")
        self.config(mirror_folders=[{"id": "media/films", "title": "Films", "source": str(self.home / "Films"), "dest": "Films"}])
        (self.bin / "rsync").write_text('#!/bin/bash\necho $$ > "$BUSY"\nsleep 60\n')
        (self.bin / "rsync").chmod(0o755)
        self.start("", "run", "--only", "media/")
        self.wait_paused()
        time.sleep(1)
        pid = self.busy.read_text().strip()
        state = lambda: subprocess.run(["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True).stdout.strip()  # noqa: E731
        self.assertTrue(state().startswith("T"), state())
        self.p.kill()
        self.p.communicate(timeout=20 * PATIENCE)
        time.sleep(1)
        self.assertFalse(state().startswith("T"), state())

    def test_children_follow_the_pace(self):
        """A running zstd goes to background priority and comes back: the thing that did not work from inside launchd's Background."""
        self.start("pause_at('verify_archive')", "run", "--only", "projects/big")
        self.wait_paused()
        pri = lambda pid: int(subprocess.run(["ps", "-o", "pri=", "-p", str(pid)], capture_output=True, text=True).stdout or 0)  # noqa: E731
        time.sleep(0.5)
        kids = self.children()
        self.assertTrue(kids)
        # 0: gone since the list was made (the sensors start `ps` all the time)
        self.assertEqual({pri(self.p.pid), *map(pri, kids)} - {0}, {4})
        self.busy.unlink()
        self.finish()
        self.start("m.verify_archive = lambda *a, real=m.verify_archive: (time.sleep(1.5), print('PRI', m.PACE.mode, m.run_cmd(['ps', '-o', 'pri=', '-p', str(os.getpid())]).strip(), flush=True), real(*a))[-1]",
                   "run", "--force", "--only", "projects/big")
        out = self.finish()
        mode, pri_ = next(x for x in out.splitlines() if x.startswith("PRI")).split()[1:]
        self.assertEqual(mode, "0")
        self.assertGreater(int(pri_), 4)

    def test_watchdog_names_the_pause(self):
        self.start("pause_at('archive_unit')", "run", "--only", "projects/big")
        self.wait_paused()
        r = subprocess.run([sys.executable, "-c", f"import sys; sys.path.insert(0, {str(test_engine.ENGINE.parent)!r}); import macbackup as m; print(m.waiting_reason())"],
                           capture_output=True, text=True, env={**os.environ, "HOME": str(self.home), "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertIn("95%", r.stdout + r.stderr)
        self.busy.unlink()
        self.finish()


if __name__ == "__main__":
    unittest.main()
