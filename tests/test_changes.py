#!/usr/bin/env python3
"""Small changes go to <part>+changes.tar.zst next to the main archive; big files get parts of their own.
Whatever the engine chooses, restore.sh must bring back exactly what was on the Mac.
Run: python3 tests/test_changes.py"""
import datetime as dt
import getpass
import hashlib
import itertools
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import unittest
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine  # noqa: E402
import test_git  # noqa: E402

MB = 1024**2
Base = test_engine.EngineTest
git = test_git.git
ODD = ["-rf", "tab\there", "line\nbreak", "100%d \\n", "it's \"q\" $HOME `x`", "и\u0306ога.txt", "* ?[a]", " space ", "back\\slash"]


class ChangesTest(unittest.TestCase):
    tearDown, attach, detach, config, index, run_engine = (
        getattr(Base, n) for n in ("tearDown", "attach", "detach", "config", "index", "run_engine"))
    run_patched = test_git.GitTest.run_patched

    def setUp(self):
        Base.setUp(self)
        self.n = 0
        self.app = self.home / "app"
        (self.app / "src/deep/er").mkdir(parents=True)
        for i in range(3):
            (self.app / f"asset{i}.bin").write_bytes(os.urandom(8 * MB))     # more than SMALL_ARCHIVE in all
        for i in range(40):
            (self.app / f"src/f{i}.txt").write_text(f"file {i}\n" * 20)
        (self.app / "src/deep/er/x.txt").write_text("x")
        (self.app / "link").symlink_to("src/f1.txt")

    # ---- helpers
    def backup(self, *args, code=0):
        r = self.run_engine("run", "--mode", "auto", *args)
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        return r.stdout

    def rec(self, unit="projects/app"):
        return self.index()["units"][unit]

    def arc(self, unit="projects/app", suffix=""):
        return self.vol / f"MacBackup/archives/{unit}{suffix}.tar.zst"

    def edit_index(self, fn):
        for p in (self.vol / "MacBackup/index.json", self.data / "state/index.json"):
            i = json.loads(p.read_text())
            fn(i["units"])
            p.write_text(json.dumps(i))

    def age_part(self, unit, days):
        then = (dt.datetime.now().astimezone() - dt.timedelta(days=days)).isoformat()
        self.edit_index(lambda u: u[unit].update(created_at=then, verified_at=then))

    def restore(self, what="projects/app", into=None, code=0):
        self.n += 1
        out = into or self.t / f"restore{self.n}"
        r = subprocess.run(["/bin/bash", str(self.vol / "MacBackup/restore.sh"), what, str(out)], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                           env={"HOME": str(self.home), "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"})
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        self.said = r.stdout
        return out

    @staticmethod
    def tree(root, skip=()):
        out = {}
        for top, dirs, files in os.walk(root):
            for n in dirs + files:
                p = Path(top) / n
                st = p.lstat()
                name = unicodedata.normalize("NFC", str(p.relative_to(root)))
                if name.endswith(tuple(skip) or ("\0",)):
                    continue
                if p.is_symlink():
                    out[name] = os.readlink(p)
                elif p.is_dir():
                    out[name] = "dir"
                else:
                    out[name] = (hashlib.sha256(p.read_bytes()).hexdigest(), stat.S_IMODE(st.st_mode), int(st.st_mtime))
        return out

    def assert_same(self, name="app", what=None):
        got, want = self.tree(self.restore(what or f"projects/{name}") / name), self.tree(self.home / name)
        self.assertEqual(got, want)

    # ---- tests
    def test_only_changes_are_written(self):
        self.backup()
        main = self.arc().read_bytes()
        self.assertFalse(self.arc(suffix="+changes").exists())
        a = self.app
        (a / "src/f1.txt").write_text("edited")
        (a / "src/f2.txt").unlink()
        for n in ODD:
            (a / "src" / n).write_text(n)
        shutil.rmtree(a / "src/deep")                       # folder -> file, file -> folder
        (a / "src/deep").write_text("now a file")
        (a / "src/f3.txt").unlink()
        (a / "src/f3.txt").mkdir()
        (a / "src/f3.txt/inner").write_text("in")
        (a / "empty").mkdir()
        (a / "link").unlink()
        (a / "link").symlink_to("src/f5.txt")
        (a / "src/f6.txt").rename(a / "src/F6.txt")
        self.backup()
        self.assertEqual(self.arc().read_bytes(), main, "the main archive must not be rewritten")
        self.assertLess(self.arc(suffix="+changes").stat().st_size, MB)
        rec = self.rec()
        self.assertEqual(rec["bytes_archive"], len(main) + rec["changes"]["bytes_archive"])
        self.assert_same()
        # the odd names are deleted again and must not come back; everything still counts from the main archive
        for n in ODD:
            (a / "src" / n).unlink()
        (a / "src/f7.txt").write_text("second day")
        self.backup()
        self.assertEqual(self.arc().read_bytes(), main)
        self.assert_same()
        made = self.rec()["created_at"]
        self.backup()
        self.assertEqual(self.rec()["created_at"], made, "nothing changed, nothing to write")
        r = self.run_engine("verify", "--all")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.run_engine("run", "--force", "--only", "projects/app").returncode, 0)
        self.assertFalse(self.arc(suffix="+changes").exists(), "a new main archive makes the old changes useless")
        self.assert_same()

    def test_odd_names_are_deleted(self):
        for n in ODD:
            (self.app / "src" / n).write_text(n)
        self.backup()
        for n in ODD[:-1]:
            (self.app / "src" / n).unlink()
        self.backup()
        self.assertTrue(self.arc(suffix="+changes").exists())
        self.assert_same()

    def test_restore_leaves_other_files_alone(self):
        self.backup()
        (self.app / "src/f2.txt").unlink()
        self.backup()
        out = self.t / "used"
        (out / "app/src").mkdir(parents=True)
        (out / "app/src/mine.txt").write_text("mine")
        self.restore(into=out)
        self.assertEqual((out / "app/src/mine.txt").read_text(), "mine")
        self.assertFalse((out / "app/src/f2.txt").exists())

    def test_git_history_through_changes(self):
        test_git.GitTest.make_repo(self, self.app / "repo")
        repo = self.app / "repo"
        git(repo, "branch", "old")
        self.backup()
        main = self.arc().read_bytes()
        # loose references move into packed-refs, a branch goes away, everything is repacked
        test_git.GitTest.commit(self, repo, "new")
        git(repo, "branch", "-D", "old")
        git(repo, "branch", "build/x")
        git(repo, "pack-refs", "--all")
        git(repo, "gc", "-q", "--prune=now")
        self.backup()
        self.assertEqual(self.arc().read_bytes(), main)
        self.assert_same()                 # first: `git status` below touches the index
        got = self.restore() / "app/repo"
        self.assertEqual(git(got, "fsck", "--full", "--strict"), "")
        for q in (["for-each-ref"], ["rev-parse", "HEAD"], ["status", "--short"], ["log", "--all", "--format=%H"]):
            self.assertEqual(git(got, *q), git(repo, *q))

    commit = test_git.GitTest.commit

    def rows(self, db):
        c = sqlite3.connect(db)
        try:
            self.assertEqual(c.execute("pragma integrity_check").fetchone()[0], "ok")
            return c.execute("select count(*), max(n) from t").fetchone()
        finally:
            c.close()

    def test_database_whose_news_is_only_in_the_wal(self):
        db = self.app / "a.db"
        c = sqlite3.connect(db, isolation_level=None)
        c.execute("pragma journal_mode=wal")
        c.execute("pragma wal_autocheckpoint=0")
        c.execute("create table t(n)")
        c.execute("insert into t values(1)")
        self.backup()
        made = self.rec()["created_at"]
        subprocess.run(["sleep", "1.1"])
        self.backup()
        self.assertEqual(self.rec()["created_at"], made, "the same -wal is not a change")
        (self.app / "src/f1.txt").write_text("edited")
        self.backup()
        self.assertEqual(self.rec()["changes"]["files"], 1, "an unchanged database is not saved again")
        before = db.stat().st_mtime_ns
        c.execute("insert into t values(2)")
        self.assertEqual(db.stat().st_mtime_ns, before, "the test needs the change to be in the -wal only")
        self.backup()
        self.assertEqual(self.rows(self.restore() / "app/a.db"), (2, 2))
        c.close()

    def test_stale_wal_does_not_return(self):
        db = self.app / "a.db"
        c = sqlite3.connect(db, isolation_level=None)
        c.execute("pragma journal_mode=wal")
        c.execute("create table t(n)")
        c.execute("insert into t values(1)")
        # the app holds a lock: the database is copied as it is, together with its -wal
        r = self.run_patched("m.sqlite_snapshot = lambda *a: False", "run", "--mode", "auto")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.restore() / "app/a.db-wal").exists())
        c.execute("insert into t values(2)")
        c.execute("pragma wal_checkpoint(truncate)")
        c.execute("insert into t values(3)")
        self.backup()
        self.assertTrue(self.arc(suffix="+changes").exists())
        out = self.restore()
        self.assertFalse((out / "app/a.db-wal").exists())
        self.assertEqual(self.rows(out / "app/a.db"), (3, 3))
        c.close()

    def test_restore_over_a_live_database(self):
        db = self.app / "a.db"
        c = sqlite3.connect(db, isolation_level=None)
        c.execute("pragma journal_mode=wal")
        c.execute("create table t(n)")
        c.execute("insert into t values(1)")
        self.backup()
        out = self.t / "used"
        (out / "app").mkdir(parents=True)
        c.executemany("insert into t values(?)", [(i,) for i in range(2, 500)])
        for x in ("", "-wal", "-shm"):
            shutil.copy(f"{db}{x}", out / f"app/a.db{x}")
        self.restore(into=out)
        self.assertEqual(self.rows(out / "app/a.db"), (1, 1))
        c.close()

    def test_folder_that_cannot_be_read_is_not_deleted(self):
        self.backup()
        (self.app / "src/f1.txt").write_text("edited")
        (self.app / "src/f2.txt").unlink()
        deep = self.app / "src/deep/er"
        deep.chmod(0)
        try:
            self.backup()
        finally:
            deep.chmod(0o755)
        self.assertEqual(self.rec()["changes"]["deleted"], 1)
        out = self.restore()
        self.assertEqual((out / "app/src/deep/er/x.txt").read_text(), "x")
        self.assertFalse((out / "app/src/f2.txt").exists())

    def test_when_the_part_is_written_whole_again(self):
        self.backup()
        (self.app / "more.bin").write_bytes(os.urandom(4 * MB))
        self.backup()                                          # 4 of 24 MB: changes
        self.assertTrue(self.arc(suffix="+changes").exists())
        self.edit_index(lambda u: u["projects/app"].update(changes_written=21 * MB))
        (self.app / "src/f1.txt").write_text("edited")
        self.backup()                                          # the changes have cost as much as a main archive by now
        self.assertFalse(self.arc(suffix="+changes").exists())
        self.assertNotIn("changes", self.rec())
        self.assert_same()
        (self.app / "more.bin").write_bytes(os.urandom(10 * MB))
        self.backup()                                          # more than a quarter
        self.assertFalse(self.arc(suffix="+changes").exists())
        self.assert_same()

    def test_mass_deletion_keeps_both_archives(self):
        self.backup()
        (self.app / "work").mkdir()
        for i in range(60):
            (self.app / f"work/{i}.txt").write_text(f"a week of work {i}")
        self.backup()
        before = self.tree(self.app)
        shutil.rmtree(self.app / "work")
        self.backup()
        self.assert_same()
        kept = [p.name for p in (self.vol / "MacBackup/kept/projects").iterdir()]
        self.assertEqual(len(kept), 4, kept)
        name = next(n for n in kept if n.endswith("+changes.tar.zst")).replace("+changes.tar.zst", "")
        self.assertEqual(self.tree(self.restore(f"kept/projects/{name}") / "app"), before)

    def test_long_padding_is_not_a_broken_archive(self):
        self.backup()
        arc, long = self.arc(), self.t / "long.tar.zst"
        subprocess.run(f'(zstd -dcq --long=27 "{arc}"; head -c 9000000 /dev/zero) | zstd -q --long=27 > "{long}"', shell=True, check=True, env=test_git.ENV)
        code = (f"import sys; sys.path.insert(0, {str(test_engine.ENGINE.parent)!r}); import macbackup as m; from pathlib import Path\n"
                f"print(m.verify_archive(Path({str(long)!r}), Path({str(arc.with_name('app.files.tsv'))!r}), None, 0)[:2])")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**test_git.ENV, "HOME": str(self.home), "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertTrue(r.stdout.startswith("(True,"), r.stdout + r.stderr)

    def test_changes_of_a_replaced_main_archive_are_ignored(self):
        self.backup()
        (self.app / "src/f1.txt").write_text("older")
        self.backup()
        ch, man = self.arc(suffix="+changes"), self.arc(suffix="+changes").with_name("app+changes.files.tsv")
        saved = ch.read_bytes(), man.read_bytes()
        (self.app / "src/f1.txt").write_text("newer, written whole")
        self.assertEqual(self.run_engine("run", "--force", "--only", "projects/app").returncode, 0)
        ch.write_bytes(saved[0])                # as if the run had died before removing them
        man.write_bytes(saved[1])
        self.assert_same()
        self.assertIn("skipped", self.said)

    def make_history(self):
        c = sqlite3.connect(self.app / "history.db")
        c.execute("create table t(n, b)")
        c.executemany("insert into t values(?, ?)", [(i, os.urandom(MB)) for i in range(10)])
        c.commit()
        self.addCleanup(c.close)
        self.db = c

    def add_row(self, n):
        self.db.execute("insert into t values(?, 'x')", (n,))
        self.db.commit()

    def big_parts(self):
        return [u for u in self.index()["units"] if "+" in u]

    def test_big_file_leaves_an_existing_archive(self):
        self.config(big_file_gb=0)              # the way it was before: everything in one archive
        self.make_history()
        self.backup()
        main = self.arc().read_bytes()
        self.config(big_file_gb=9.5 / 1024)
        self.backup()
        self.assertEqual(self.big_parts(), [], "a big file that does not change stays where it is")
        self.add_row(10)
        # the new part cannot be saved: then the old one must keep the file
        r = self.run_patched("real = m.archive_unit\ndef broken(u, *a):\n    if u.big_of: raise RuntimeError('boom')\n    return real(u, *a)\n"
                             "m.archive_unit = broken", "run", "--mode", "auto")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.arc().read_bytes(), main)
        self.assertFalse(self.arc(suffix="+changes").exists())
        self.assertEqual(self.rows(self.restore() / "app/history.db"), (10, 9))
        self.backup()
        self.assertEqual(len(self.big_parts()), 1)
        self.assertEqual(self.arc().read_bytes(), main)
        self.assertEqual(self.rows(self.restore() / "app/history.db"), (11, 10))

    def test_big_file_is_restored_after_its_part(self):
        """The part has an old copy of the file and lists it as deleted: unpacked last it would destroy the restored one."""
        self.config(big_file_gb=0)
        self.make_history()
        self.backup()
        self.config(big_file_gb=9.5 / 1024)
        self.add_row(10)
        self.backup()
        big, = self.big_parts()
        self.assertIn("app/history.db\t0\t0\t-\tx", self.arc(suffix="+changes").with_name("app+changes.files.tsv").read_text())
        for big_age, changes_age, main_age in itertools.permutations((100, 200, 300)):
            for path, age in ((self.vol / f"MacBackup/archives/{big}.tar.zst", big_age), (self.arc(suffix="+changes"), changes_age),
                              (self.arc(), main_age)):
                os.utime(path, (time.time() - age,) * 2)
            for what in ("projects/app", "projects", "all"):
                self.assertEqual(self.rows(self.restore(what) / "app/history.db"), (11, 10), (what, big_age, changes_age, main_age))

    def test_room_on_the_disk(self):
        """A database snapshot stays on the Mac, so it needs no room on the disk; the real size is checked before the copy."""
        self.make_history()
        free = ("real = m.shutil.disk_usage\n"
                "def usage(p):\n    u = real(p)\n"
                "    if str(p) != str(m.DISK): return u\n"
                "    built = (m.STAGING / 'part.tar.zst').exists()\n"
                "    return type(u)(u.total, u.used, (%d if built else %d) * 1024**2 + m.MIN_FREE_BYTES)\n"
                "m.shutil.disk_usage = usage")
        args = "run", "--only", "projects/app"
        for after, before in ((3, 3), (3, 40)):             # too little at once; others filled the disk during the build
            r = self.run_patched(free % (after, before), *args)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn("Not enough space", r.stdout + r.stderr)
            self.assertFalse(self.arc().exists())
            self.assertEqual(list(self.arc().parent.glob("*.part")), [])
        r = self.run_patched(free % (40, 40), *args)        # the archive needs 34 MB, with the snapshot it would be 44
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.rows(self.restore() / "app/history.db"), (10, 9))

    def test_big_file_is_saved_every_three_days(self):
        self.config(big_file_gb=9.5 / 1024)
        self.make_history()
        self.backup()
        big, = self.big_parts()
        self.add_row(10)
        (self.app / "src/f1.txt").write_text("edited")
        self.age_part(big, 1)
        self.backup()                           # the next day: only the rest of the part
        out = self.restore()
        self.assertEqual((out / "app/src/f1.txt").read_text(), "edited")
        self.assertEqual(self.rows(out / "app/history.db"), (10, 9))
        self.age_part(big, 2.6)
        self.backup()
        self.assertEqual(self.rows(self.restore() / "app/history.db"), (11, 10))

    def test_big_file_when_a_person_asks_and_when_it_shrinks(self):
        self.config(big_file_gb=9.5 / 1024)
        self.make_history()
        self.backup()
        self.add_row(10)
        self.assertEqual(self.run_engine("run").returncode, 0)      # by hand: nothing waits
        self.assertEqual(self.rows(self.restore("all") / "app/history.db"), (11, 10))
        self.db.execute("delete from t where n < 9")
        self.db.commit()
        self.db.execute("vacuum")
        self.db.commit()
        self.assertEqual(self.run_engine("run").returncode, 0)
        # still a part of its own, so an old copy can never overwrite a newer one
        self.assertEqual(len(self.big_parts()), 1)
        self.assertEqual(self.rows(self.restore() / "app/history.db"), (2, 10))

    def test_damage_on_the_disk_is_found_and_repaired(self):
        self.backup()
        with open(self.arc(), "r+b") as f:
            f.seek(9 * MB)
            b = f.read(1)
            f.seek(9 * MB)
            f.write(bytes([b[0] ^ 1]))
        self.config(recheck_days=1)
        self.backup("--no-keychain")
        self.assertTrue(self.rec()["verify_ok"], "checked a moment ago: not read again")
        self.age_part("projects/app", 8)
        self.assertIn("with problems", self.backup(code=1))
        self.assertFalse(self.rec()["verify_ok"])
        self.backup()
        self.assertTrue(self.rec()["verify_ok"])
        self.assert_same()

    def test_changed_with_size_and_date_kept(self):
        """Rights, the target of a link, contents with the date put back: none of it shows in the size and the date."""
        cur = self.app / "cur"
        old_date = lambda p: os.utime(p, ns=(10**18, 10**18), follow_symlinks=False)  # noqa: E731
        cur.symlink_to("src/f1.txt")
        old_date(cur)
        for i in range(400):
            (self.app / f"src/g{i}.txt").write_text(f"file {i}\n" * 20)
        self.backup()
        (self.app / "src/f1.txt").chmod(0o600)
        (self.app / "src/f2.txt").chmod(0o755)
        cur.unlink()
        cur.symlink_to("src/f2.txt")
        old_date(cur)
        p = self.app / "src/g7.txt"
        st = p.stat()
        p.write_text(p.read_text().replace("file", "FILE"))
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
        (self.app / "new.txt").write_text("a reason to look at this part")
        self.backup()
        self.assertEqual(self.rec()["changes"]["files"], 5)
        self.assert_same()
        (self.app / "new.txt").write_text("the next day they are still different from the main archive")
        self.backup()
        self.assert_same()

    # ---- a restore over files that are in use
    def test_folder_moved_away_with_a_link_left(self):
        """What lies behind the link is not ours: not to be deleted, and its databases keep their journals."""
        d = self.app / "data"
        (d / "sub/empty").mkdir(parents=True)
        (d / "a.txt").write_text("precious")
        c = sqlite3.connect(d / "a.db", isolation_level=None)
        c.execute("pragma journal_mode=wal")
        c.execute("create table t(n)")
        c.execute("insert into t values(1)")
        self.backup()
        c.close()
        (self.t / "external").mkdir()
        there = self.t / "external/data"
        shutil.move(d, there)
        d.symlink_to(there)
        c = sqlite3.connect(there / "a.db", isolation_level=None)
        c.execute("pragma wal_autocheckpoint=0")
        c.executemany("insert into t values(?)", [(i,) for i in range(2, 50)])
        want = self.tree(there)
        used = self.t / "used"
        (used / "app").mkdir(parents=True)
        (used / "app/data").symlink_to(there)
        self.restore(into=used, code=1)                 # only the main archive: tar refuses to write through a link
        self.assertEqual(self.tree(there), want)
        self.backup()
        self.assertTrue(self.arc(suffix="+changes").exists())
        self.restore(into=used, code=1)
        self.assertEqual(self.tree(there), want)
        self.assertEqual(self.rows(there / "a.db"), (49, 49))
        c.close()
        self.assert_same()                              # and in an empty folder the link takes the place of the folder

    def test_no_longer_backed_up_is_not_deleted(self):
        clip, private = self.app / "clip.mov", self.app / "private/p.txt"
        clip.write_bytes(os.urandom(2 * MB))
        private.parent.mkdir()
        private.write_text("first")
        self.config(video_skip_mb=3)
        self.backup()
        clip.write_bytes(os.urandom(4 * MB))
        self.backup()
        self.config(video_skip_mb=3, exclude_paths=["app/private"])
        private.write_text("newer, only on the Mac")
        self.backup()
        want = self.tree(self.app)
        self.restore(into=self.home)
        self.assertEqual(self.tree(self.app), want)

    def test_relative_folder(self):
        self.backup()
        work = self.t / "work"
        work.mkdir()
        r = subprocess.run(["/bin/bash", str(self.vol / "MacBackup/restore.sh"), "projects/app", "out"], cwd=work, capture_output=True, text=True,
                           env={"HOME": str(self.home), "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.tree(work / "out/app"), self.tree(self.app))
        self.assertFalse((self.vol / "MacBackup/archives/out").exists())

    def test_read_only_folders_and_a_git_folder_that_became_a_file(self):
        ro, gone, repo = self.app / "ro", self.app / "mod@v1", self.app / "repo"
        for i in range(400):                                    # so that a lost .git is not "much of the part"
            (self.app / f"src/g{i}.txt").write_text(f"file {i}\n" * 20)
        for d in (ro, gone):
            d.mkdir()
            (d / "a.txt").write_text("old")
            (d / "b.txt").write_text("b")
            d.chmod(0o555)
        self.addCleanup(lambda: [p.chmod(0o755) for p in self.t.rglob("ro") if p.is_dir()] and None)
        test_git.GitTest.make_repo(self, repo)
        self.backup()
        ro.chmod(0o755)
        (ro / "b.txt").unlink()
        (ro / "a.txt").write_text("new")
        ro.chmod(0o555)
        gone.chmod(0o755)
        shutil.rmtree(gone)
        git(repo, "init", "-q", "--separate-git-dir", str(self.app / "gd"))
        self.assertTrue((repo / ".git").is_file())
        self.backup()
        self.assertTrue(self.arc(suffix="+changes").exists())
        self.assert_same()

    def test_files_that_look_like_attributes(self):
        """tar takes "._name" for attributes and gives them to the next file, which then fails."""
        (self.app / "src/._f1.txt").write_text("junk from another disk")
        (self.app / "src/f2.txt").chmod(0o666)          # and rights must arrive whatever the umask is
        self.backup()
        self.assertEqual((self.restore() / "app/src/f1.txt").read_text(), (self.app / "src/f1.txt").read_text())
        self.assert_rights()

    def assert_rights(self):
        self.assertEqual(stat.S_IMODE((self.t / f"restore{self.n}/app/src/f2.txt").stat().st_mode), 0o666)

    def test_names_that_clash_with_our_own(self):
        (self.home / "#todo.txt").write_text("not a remark")
        for name in ("my app", "my_app"):
            (self.home / name).mkdir()
            (self.home / name / "x.txt").write_text(name)
        self.backup()
        out = self.restore("all")
        self.assertEqual((out / "#todo.txt").read_text(), "not a remark")
        for name in ("my app", "my_app"):
            self.assertEqual((out / name / "x.txt").read_text(), name)
        (self.home / "#todo.txt").unlink()
        (self.home / "other.txt").write_text("x")
        self.backup()
        self.assertFalse((self.restore("all") / "#todo.txt").exists())

    # ---- files that cannot be read
    def closed(self, path, code):
        """A backup while `path` cannot be read."""
        mode = stat.S_IMODE(path.stat().st_mode)
        path.chmod(0)
        try:
            return self.backup(code=code)
        finally:
            path.chmod(mode)

    def test_unreadable_file_never_replaces_its_copy(self):
        f, lfs = self.app / "src/f1.txt", self.app / "repo/.git/lfs/objects/ab"
        test_git.GitTest.make_repo(self, self.app / "repo")
        lfs.mkdir(parents=True)
        (lfs / "obj").write_text("the only copy")
        self.backup()
        want = f.read_text()
        (self.app / "asset0.bin").write_bytes(os.urandom(8 * MB))      # a third of the part: normally written whole
        self.closed(self.app / "src/deep/er", 0)
        self.assertEqual((self.restore() / "app/src/deep/er/x.txt").read_text(), "x")
        (self.app / "src/f3.txt").write_text("edited")
        self.closed(lfs, 0)
        self.assertEqual((self.restore() / "app/repo/.git/lfs/objects/ab/obj").read_text(), "the only copy")
        f.write_text("newer")
        self.closed(f, 0)
        self.assertEqual((self.restore() / "app/src/f1.txt").read_text(), want)
        self.backup()                                                  # only its rights changed since: it must be noticed
        self.assertEqual((self.restore() / "app/src/f1.txt").read_text(), "newer")
        # now the newest copy is in the changes, and they are written anew every time
        self.assertFalse(self.arc(suffix="+changes").exists())
        f.write_text("newer still")
        self.backup()
        self.assertTrue(self.arc(suffix="+changes").exists())
        f.write_text("newest")
        (self.app / "src/f3.txt").write_text("edited again")
        self.assertIn("no access to app/src/f1.txt", self.closed(f, 1))
        self.assertEqual((self.restore() / "app/src/f1.txt").read_text(), "newer still")
        self.backup()
        self.assert_same()

    def test_unreadable_file_that_was_never_saved(self):
        secret = self.app / "root-only"
        secret.write_text("x")
        self.assertNotIn("root-only", " ".join(self.said_by(self.closed(secret, 0))))
        secret.chmod(0)
        made = self.rec()["created_at"]
        self.backup()
        self.assertEqual(self.rec()["created_at"], made, "it must not make the part look changed every day")
        secret.chmod(0o644)
        self.backup()
        self.assert_same()

    @staticmethod
    def said_by(out):
        return [line[20:] for line in out.splitlines() if line[20:].startswith(("ERROR", "FAILED", "VERIFY"))]

    def test_unreadable_big_file(self):
        big = self.app / "big.bin"
        big.write_bytes(os.urandom(6 * MB))
        self.config(big_file_gb=0)
        self.backup()
        self.config(big_file_gb=5.5 / 1024, big_file_days=0)
        old = big.read_bytes()
        with open(big, "r+b") as f:
            f.write(b"new")
        self.closed(big, 1)                                            # still inside the main archive
        self.assertEqual((self.restore() / "app/big.bin").read_bytes(), old)
        self.backup()
        old = big.read_bytes()
        with open(big, "r+b") as f:
            f.write(b"NEW")
        self.closed(big, 1)                                            # a part of its own by now
        self.assertEqual((self.restore() / "app/big.bin").read_bytes(), old)
        self.backup()
        self.assert_same()

    # ---- big files that are no longer parts of their own
    def test_old_copies_of_big_files_do_not_return(self):
        self.config(big_file_gb=3 / 1024, big_file_days=0)
        loose = self.home / "data.bin"
        a, b, c = (self.app / n for n in ("a.bin", "b.bin", "c.bin"))
        for p in (loose, a, b, c):
            p.write_bytes(b"1" + os.urandom(4 * MB))
        self.backup()
        home = "projects/_home-files"
        self.assertEqual(self.rec(home)["bytes_raw"], 0)
        made = self.rec(home)["created_at"]
        loose.write_bytes(b"2" + os.urandom(4 * MB))
        a.unlink()
        b.unlink()
        (self.t / "ext.bin").write_text("elsewhere")
        b.symlink_to(self.t / "ext.bin")
        subprocess.run(["sleep", "1.1"])
        self.backup()
        self.assertEqual((self.restore(home) / "data.bin").read_bytes(), loose.read_bytes())
        self.assertEqual(self.rec(home)["created_at"], made, "the rest of the part did not change")
        self.assert_same()
        kept = sorted(p.name.split("-")[0] for p in (self.vol / "MacBackup/kept/projects").glob("*.tar.zst"))
        self.assertEqual(kept, ["app+a.bin", "app+b.bin"])
        self.config(big_file_gb=0)
        c.write_bytes(b"2" + os.urandom(4 * MB))
        self.backup()
        self.assertEqual(self.big_parts(), [])
        self.assert_same()

    # ---- power lost at the worst moment
    CRASH = "import os\nreal, left = os.replace, [%d]\ndef rep(a, b):\n    real(a, b)\n    if '/MacBackup/' in str(b) and 'projects/app' in str(b):\n" \
            "        left[0] -= 1\n        if not left[0]: os._exit(9)\nm.os.replace = rep"

    def crash_after(self, n):
        r = self.run_patched(self.CRASH % n, "run", "--mode", "auto")
        self.assertEqual(r.returncode, 9, r.stdout + r.stderr)

    def test_power_loss_and_changes_of_the_same_size(self):
        self.backup()
        (self.app / "src/f1.txt").write_text("day 1")
        self.backup()
        before = self.tree(self.app)
        ch = self.arc(suffix="+changes")
        man, tmp, part = ch.with_name("app+changes.files.tsv"), ch.with_name("app+changes.files.tsv.tmp"), ch.with_name(ch.name + ".part")
        old_archive, old_list = ch.read_bytes(), man.read_text()
        (self.app / "src/f2.txt").unlink()
        self.crash_after(1)
        self.assertTrue(tmp.exists() and not part.exists())

        def same_size(text, archive):
            return re.sub(r"(?m)^# this archive\t\d+", f"# this archive\t{len(archive)}", text)
        man.write_text(same_size(old_list, ch.read_bytes()))
        self.assert_same()                                             # the archive is new already, its list is still .tmp
        new_archive = ch.read_bytes()
        part.write_bytes(new_archive)                                  # a moment earlier: the archive is still the old one
        ch.write_bytes(old_archive)
        man.write_text(old_list)
        tmp.write_text(same_size(tmp.read_text(), old_archive))
        self.assertEqual(self.tree(self.restore() / "app"), before)

    def test_power_loss_while_changes_are_replaced(self):
        self.backup()
        (self.app / "src/f1.txt").write_text("day 1")
        self.backup()
        for n in (1, 2):                                               # after the archive, after its list
            (self.app / f"src/f{n + 1}.txt").unlink()
            (self.app / "src/f9.txt").write_text(f"day {n + 1}")
            self.crash_after(n)
            self.assert_same()
        self.backup()
        self.assert_same()
        self.assertEqual(self.rec()["changes"]["bytes_archive"], self.arc(suffix="+changes").stat().st_size)

    def test_power_loss_while_a_version_is_set_aside(self):
        self.backup()
        (self.app / "work").mkdir()
        for i in range(60):
            (self.app / f"work/{i}.txt").write_text(f"a week of work {i}")
        self.backup()
        before = self.tree(self.app)
        shutil.rmtree(self.app / "work")
        saved = ((self.vol / "MacBackup", self.t / "saved-disk"), (self.data / "state", self.t / "saved-state"))
        for a, b in saved:
            shutil.copytree(a, b)
        for n in (1, 2, 3, 4, 5, 6):       # changes, their list, main archive, its list to kept/; then the new archive, its list
            with self.subTest(n):
                for a, b in saved:
                    shutil.rmtree(a)
                    shutil.copytree(b, a)
                self.crash_after(n)
                self.backup()
                self.assert_same()
                name = next((self.vol / "MacBackup/kept/projects").glob("*+changes.tar.zst")).name.replace("+changes.tar.zst", "")
                self.assertEqual(self.tree(self.restore(f"kept/projects/{name}") / "app"), before)

    def test_stopped_before_the_index_knew(self):
        """The changes are in place but not in the index: then nobody would check them or miss them."""
        self.backup()
        (self.app / "src/f1.txt").write_text("edited")
        r = self.run_patched("import os\nreal = m.publish\ndef p(u, *a):\n    out = real(u, *a)\n    if u.id == 'projects/app': os._exit(9)\n    return out\n"
                             "m.publish = p", "run", "--mode", "auto")
        self.assertEqual(r.returncode, 9)
        self.assertNotIn("changes", self.rec())
        self.backup()
        self.assertIn("changes", self.rec())
        self.arc(suffix="+changes").unlink()                           # lost later: noticed at once
        self.backup()
        self.assert_same()

    def test_stop_waits_for_the_index(self):
        self.backup()
        (self.app / "src/f1.txt").write_text("edited")
        r = self.run_patched("real = m.publish\ndef p(u, *a):\n    out = real(u, *a)\n    if u.id == 'projects/app': m.ask_to_stop()\n    return out\n"
                             "m.publish = p", "run", "--mode", "auto")
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("changes", self.rec())

    def test_damaged_list_is_found_and_repaired(self):
        self.backup()
        man = self.arc().with_name("app.files.tsv")
        man.write_bytes(man.read_bytes()[:-20])
        self.age_part("projects/app", 8)
        self.config(recheck_days=1)
        self.assertIn("list of files is damaged", self.backup(code=1))
        self.backup()
        self.assertEqual(self.run_engine("verify", "--all").returncode, 0)
        self.assert_same()


    # ---- found by a second independent review
    def small_files(self, n=400):
        for i in range(n):
            (self.app / f"src/g{i}.txt").write_text(f"file {i}\n" * 20)

    def touch_with_old_date(self, p, text):
        st = p.stat()
        self.assertEqual(len(text), st.st_size)
        p.write_text(text)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))

    def acl(self, p, sign):
        """No access without a trace in the rights or the date."""
        subprocess.run(["chmod", f"{sign}a", f"user:{getpass.getuser()} deny read", str(p)], check=True)

    def test_mass_deletion_next_to_an_unreadable_file(self):
        self.backup()
        (self.app / "work").mkdir()
        for i in range(60):
            (self.app / f"work/{i}.txt").write_text(f"a week of work {i}")
        self.backup()
        before = self.tree(self.app)
        shutil.rmtree(self.app / "work")
        self.closed(self.app / "src/f1.txt", 1)                        # loud, and nothing is touched
        self.assertEqual(self.tree(self.restore() / "app"), before)
        self.backup()
        self.assert_same()
        name = next((self.vol / "MacBackup/kept/projects").glob("*+changes.tar.zst")).name.replace("+changes.tar.zst", "")
        self.assertEqual(self.tree(self.restore(f"kept/projects/{name}") / "app"), before)

    def test_deleted_and_there_again_but_not_backed_up(self):
        self.config(video_skip_mb=3, big_file_gb=0)
        clip, big = self.app / "clip.mov", self.app / "big.bin"
        clip.write_bytes(os.urandom(2 * MB))
        big.write_bytes(os.urandom(4 * MB))
        self.backup()
        clip.unlink()
        self.config(video_skip_mb=3, big_file_gb=3.5 / 1024)
        with open(big, "r+b") as f:
            f.write(b"new")
        self.backup()
        self.assertEqual(self.rec()["changes"]["deleted"], 2)
        clip.write_bytes(os.urandom(5 * MB))                           # a new export with the same name, too large for the backup
        self.config(video_skip_mb=3, big_file_gb=3.5 / 1024, exclude_paths=["app/big.bin"])
        self.backup()                                                  # nothing in the part has changed otherwise
        want = self.tree(self.app)
        self.restore(into=self.home)
        self.assertEqual(self.tree(self.app), want)

    def test_file_away_for_a_moment(self):
        self.small_files()
        f, g = self.app / "src/f1.txt", self.app / "src/f2.txt"
        self.backup()
        f.write_text("edited")
        g.write_text("edited too")
        r = self.run_patched("""
import os
real = m.archive_unit
def a(u, *x):
    if u.id != 'projects/app': return real(u, *x)
    f, away = m.HOME / 'app/src/f1.txt', m.HOME / 'app.away'
    st = os.stat(f.parent)
    os.rename(f, away)
    try: return real(u, *x)
    finally:
        os.rename(away, f)
        os.utime(f.parent, ns=(st.st_atime_ns, st.st_mtime_ns))
m.archive_unit = a""", "run", "--mode", "auto")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.restore() / "app/src/f1.txt").read_text(), "file 1\n" * 20)      # the older copy, not none
        self.backup()
        self.assert_same()
        f.unlink()
        self.backup()
        self.assert_same()

    def test_part_that_changes_its_id(self):
        for name in ("my app", "my_app"):
            (self.home / name).mkdir()
            (self.home / name / "x.txt").write_text(f"{name}, day 1")
        self.backup()
        self.assertEqual(sum("my_app" in u for u in self.index()["units"]), 2)
        shutil.rmtree(self.home / "my app")
        (self.home / "my_app/x.txt").write_text("my_app, day 2")
        self.backup()
        self.assertEqual((self.restore("projects") / "my_app/x.txt").read_text(), "my_app, day 2")
        self.assertEqual(sum("my_app" in u for u in self.index()["units"]), 1)
        shutil.rmtree(self.home / "my_app")
        self.backup()
        self.assertEqual((self.restore("projects") / "my_app/x.txt").read_text(), "my_app, day 2", "a deleted folder stays in the backup")

    def test_folder_moved_to_another_disk(self):
        """A link in its place, or an exclusion: the archive may be the last copy and stays where it is."""
        for name in ("moved", "gone", "left"):
            (self.home / name).mkdir()
            (self.home / name / "x.txt").write_text(name)
        self.backup()
        for name in ("moved", "gone"):
            shutil.move(self.home / name, self.t / f"elsewhere-{name}")
            (self.home / name).symlink_to(self.t / f"elsewhere-{name}")
        shutil.rmtree(self.t / "elsewhere-gone")                       # that disk is not connected
        self.config(exclude_paths=["left"])
        self.backup()
        for name in ("moved", "gone", "left"):
            self.assertTrue((self.vol / f"MacBackup/archives/projects/{name}.tar.zst").exists(), name)
        self.assertFalse((self.vol / "MacBackup/kept").exists())

    def test_folder_that_is_split_later(self):
        for name in ("a", "b"):
            (self.home / "many" / name).mkdir(parents=True)
            (self.home / "many" / name / "x.txt").write_text("day 1")
        self.backup()
        self.config(split_dirs=["many"])
        (self.home / "many/a/x.txt").write_text("day 2")
        self.closed(self.home / "many/b/x.txt", 0)                     # its only good copy is in the old archive
        self.assertTrue((self.vol / "MacBackup/archives/projects/many.tar.zst").exists())
        self.backup()
        self.assertEqual((self.restore("projects") / "many/a/x.txt").read_text(), "day 2")
        self.assertEqual(len(list((self.vol / "MacBackup/kept/projects").glob("many.*.tar.zst"))), 1)
        self.assertNotIn("projects/many", self.index()["units"])

    def in_archives(self, name, sub="archives"):
        return sum(subprocess.run(["tar", "-tf", str(a)], capture_output=True, text=True).stdout.count(name)
                   for a in (self.vol / "MacBackup" / sub).rglob("*.tar.zst"))

    def test_parts_joined_later(self):
        """split_dirs is switched off: the old parts go away, but not one with a file that is in no other part."""
        (self.app / "build").mkdir()
        (self.app / "build/main.c").write_text("left out by its name as soon as it is not a part of its own")
        (self.app / "README.md").write_text("OLD text")
        self.config(split_dirs=["app"])
        self.backup()
        self.config()
        (self.app / "README.md").write_text("NEW text")
        self.backup()
        self.backup()
        self.assertEqual((self.restore("all") / "app/README.md").read_text(), "NEW text")
        self.assertEqual([self.in_archives("app/README.md"), self.in_archives("app/README.md", "kept")], [1, 1])
        self.assertEqual(self.in_archives("app/build/main.c"), 1)

    def test_newer_copy_wins(self):
        """An archive stays because of one skipped video. Its other files are old and must not replace newer ones."""
        self.config(system_folders=["app"], video_skip_mb=3)
        (self.app / "film.mov").write_bytes(os.urandom(4 * MB))
        self.backup()
        time.sleep(1.1)
        self.config(video_skip_mb=3)
        (self.app / "src/f1.txt").write_text("NEW text")
        self.backup()
        self.assertEqual(self.in_archives("app/film.mov"), 1)
        self.assertEqual(self.tree(self.restore("all") / "app"), self.tree(self.app))

    def test_excluded_project_with_a_secret_that_is_not(self):
        (self.app / "token.txt").write_text("t")
        self.config(secret_extra_paths=["app/token.txt"])
        self.backup()
        self.config(secret_extra_paths=["app/token.txt"], home_skip=["app"])
        self.backup()
        self.assertEqual(self.in_archives("app/asset0.bin"), 1)

    def test_loose_files_deleted_while_split(self):
        (self.app / "README.md").write_text("last copy")
        self.config(split_dirs=["app"])
        self.backup()
        for p in self.app.iterdir():
            if p.is_file() or p.is_symlink():
                p.unlink()
        self.backup()
        self.assertEqual(self.in_archives("app/README.md"), 1)

    def test_closed_folder_and_a_file_that_vanishes(self):
        self.backup()
        (self.app / "x.tmp").write_text("1")
        (self.app / "note.txt").write_text("new")
        (self.app / "src").chmod(0)
        try:
            r = self.run_patched("real = m.archive_unit\ndef a(u, *x):\n    if u.id == 'projects/app': (m.HOME / 'app/x.tmp').unlink()\n"
                                 "    return real(u, *x)\nm.archive_unit = a", "run", "--mode", "auto")
        finally:
            (self.app / "src").chmod(0o755)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assert_same()

    def test_new_name_differs_in_case_only(self):
        self.config(big_file_gb=4 / 1024)
        (self.app / "big.bin").write_bytes(os.urandom(5 * MB))
        self.backup()
        (self.app / "src/f1.txt").write_text("edited")
        self.backup()
        before = self.tree(self.app)
        os.rename(self.app, self.home / "between")
        os.rename(self.home / "between", self.home / "App")
        r = self.run_patched("import time\nreal = m.superseded\ndef s(*a):\n    time.sleep(1.2)\n    return real(*a)\nm.superseded = s", "run", "--mode", "auto")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        ids = [u for u in self.index()["units"] if u.lower().startswith("projects/app")]
        self.assertEqual([u for u in ids if not u.startswith("projects/App")], [])
        out = self.restore("projects")
        self.assertEqual(self.tree(out / "App"), before)
        self.backup()
        self.assertEqual(self.run_engine("verify", "--all").returncode, 0)

    def gone_while_saving(self, code):
        r = self.run_patched("""
import shutil
real = m.archive_unit
def a(u, *x):
    if u.id == 'projects/app': shutil.rmtree(m.HOME / 'app/work', ignore_errors=True)
    return real(u, *x)
m.archive_unit = a""", "run", "--mode", "auto")
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)

    def test_mass_deletion_while_the_part_is_being_saved(self):
        for whole in (False, True):
            with self.subTest(whole=whole):
                if not whole:
                    self.backup()
                (self.app / "work").mkdir()
                for i in range(60):
                    (self.app / f"work/{i}.txt").write_text(f"a week of work {i}")
                self.backup()
                before = self.tree(self.app)
                (self.app / "src/f2.txt").write_text("edited")
                if whole:
                    (self.app / "asset0.bin").write_bytes(os.urandom(8 * MB))
                self.gone_while_saving(1)
                self.assertEqual(self.tree(self.restore() / "app"), before)
                shutil.rmtree(self.vol / "MacBackup/kept", ignore_errors=True)
                self.backup()
                self.assert_same()
                name = next(p for p in (self.vol / "MacBackup/kept/projects").glob("app.*.tar.zst") if "+changes" not in p.name).name.removesuffix(".tar.zst")
                self.assertEqual(self.tree(self.restore(f"kept/projects/{name}") / "app"), before)

    def test_never_readable_file_does_not_cost_a_full_read_each_time(self):
        self.small_files()
        (self.app / "secret").write_text("x")
        (self.app / "secret").chmod(0)
        self.backup()
        for p in (self.app / "src").glob("g*.txt"):
            p.chmod(0o600)
            p.chmod(0o644)                                             # touched: contents, size and date as before
        count = """
real, n = m.same_content, []
def s(p, h):
    n.append(p)
    return real(p, h)
m.same_content = s
import atexit
atexit.register(lambda: print('READ', len(n)))"""
        read = []
        for i in range(3):
            (self.app / "src/f2.txt").write_text(f"edit {i}")
            r = self.run_patched(count, "run", "--mode", "auto")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            read.append(int(r.stdout.split("READ ")[1].split()[0]))
        self.assertGreaterEqual(read[0], 400)
        self.assertLess(max(read[1:]), 10)
        (self.app / "secret").chmod(0o644)
        self.backup()
        self.assert_same()

    def test_unreadable_for_one_run_only(self):
        """No access is over without a new date: only our own note makes the next run look again."""
        self.small_files(1500)
        test_git.GitTest.make_repo(self, self.app / "repo")
        self.backup()
        lfs, f, x = self.app / "repo/.git/lfs/objects/ab/obj", self.app / "src/f1.txt", self.app / "src/deep/er/x.txt"
        lfs.parent.mkdir(parents=True)
        lfs.write_text("the only copy")
        self.touch_with_old_date(f, "FILE 1\n" * 20)
        self.touch_with_old_date(x, "Y")
        self.acl(lfs, "+")
        self.acl(f, "+")
        (self.app / "src/f2.txt").write_text("edited")
        self.closed(x.parent, 0)
        self.acl(lfs, "-")
        self.acl(f, "-")
        self.backup()
        for i in range(2):
            (self.app / "src/f3.txt").write_text(f"edited {i}")
            self.backup()
        self.assert_same()

    def test_disk_drops_off_while_a_big_part_is_set_aside(self):
        self.config(big_file_gb=4 / 1024)
        for p in self.app.glob("asset*.bin"):
            p.unlink()
        big = self.app / "big.bin"
        big.write_bytes(os.urandom(5 * MB))
        self.backup()
        big.unlink()
        r = self.run_patched("import os, time\nreal, once = os.replace, []\ndef rep(a, b):\n    real(a, b)\n    if '/kept/' in str(b) and not once:\n"
                             "        once.append(1)\n        time.sleep(1.1)\n        raise OSError(5, 'dropout')\nm.os.replace = rep", "run", "--mode", "auto")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        kept = sorted(p.name for p in (self.vol / "MacBackup/kept/projects").iterdir())
        self.assertEqual(len(kept), 2, kept)
        self.assertEqual(kept[0].replace(".files.tsv", ""), kept[1].replace(".tar.zst", ""))

    def test_restore_with_other_tools_first_in_path(self):
        """GNU stat, find or tar understand other options."""
        db = self.app / "a.db"
        c = sqlite3.connect(db, isolation_level=None)
        c.execute("pragma journal_mode=wal")
        c.execute("create table t(n)")
        c.execute("insert into t values(1)")
        self.backup()
        c.executemany("insert into t values(?)", [(i,) for i in range(2, 500)])
        out, tools = self.t / "used", self.t / "gnu"
        tools.mkdir()
        for t in ("stat", "find", "tar", "awk", "xargs", "sed", "sort", "wc"):
            (tools / t).write_text("#!/bin/sh\nexit 1\n")
            (tools / t).chmod(0o755)
        (out / "app").mkdir(parents=True)
        for x in ("", "-wal", "-shm"):
            shutil.copy(f"{db}{x}", out / f"app/a.db{x}")
        r = subprocess.run(["/bin/bash", str(self.vol / "MacBackup/restore.sh"), "projects/app", str(out)], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                           env={"HOME": str(self.home), "PATH": f"{tools}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.rows(out / "app/a.db"), (1, 1))
        c.close()


if __name__ == "__main__":
    unittest.main()
