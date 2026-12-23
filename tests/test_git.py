#!/usr/bin/env python3
"""Git repositories must arrive in the archive whole, even when git repacks them during the backup.
Run: python3 tests/test_git.py"""
import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_engine  # noqa: E402

ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
       "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null",
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(repo, *args, check=True):
    r = subprocess.run(["git", "-c", "protocol.file.allow=always", "-c", "gc.auto=0", "-C", str(repo), *args],
                       capture_output=True, text=True, env=ENV)
    if check and r.returncode:
        raise AssertionError(f"git {' '.join(args)}: {r.stdout}{r.stderr}")
    return r.stdout.strip()


class GitTest(unittest.TestCase):
    tearDown, attach, detach, config, run_engine, index = (
        getattr(test_engine.EngineTest, n) for n in ("tearDown", "attach", "detach", "config", "run_engine", "index"))
    age, alerts = test_engine.EngineTest.age, test_engine.EngineTest.alerts

    def setUp(self):
        test_engine.EngineTest.setUp(self)
        self.repo = self.home / "repo"
        self.make_repo(self.repo)
        self.n = 0

    def make_repo(self, path, commits=4):
        path.mkdir(parents=True)
        git(path, "init", "-q", "-b", "main")
        for i in range(commits):
            self.commit(path, f"f{i}")

    def commit(self, repo, name):
        (repo / f"{name}.txt").write_text(f"{name}\n" * 100)
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", name)

    def on_compress(self, script):
        """A zstd that first runs `script` once: something happens between listing the files and copying them."""
        real = next(p for p in ("/opt/homebrew/bin/zstd", "/usr/local/bin/zstd") if os.path.exists(p))
        (self.bin / "zstd").write_text(f'#!/bin/bash\nif [[ "$*" != *-dc* && ! -e "{self.t}/once" ]]; then touch "{self.t}/once"\n'
                                       f'( {script} ) >/dev/null 2>&1 </dev/null; fi\nexec {real} "$@"\n')
        (self.bin / "zstd").chmod(0o755)

    def run_patched(self, patch, *args):
        """Run the engine with some of its functions replaced."""
        code = (f"import sys; sys.path.insert(0, {str(test_engine.ENGINE.parent)!r}); import macbackup as m\n{patch}\n"
                f"sys.argv = ['macbackup.py', *{list(args)!r}]; sys.exit(m.main())")
        env = {**ENV, "HOME": str(self.home), "PATH": f"{self.bin}:{ENV['PATH']}", "PYTHONDONTWRITEBYTECODE": "1"}
        env.pop("MACBACKUP_DATA", None)
        return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=400)

    def restore(self, unit="projects/repo"):
        self.n += 1
        out = self.t / f"restore{self.n}"
        out.mkdir()
        subprocess.run(f'zstd -dc --long=27 "{self.vol}/MacBackup/archives/{unit}.tar.zst" | tar -xf - -C "{out}"',
                       shell=True, check=True, env=ENV)
        return out

    def assert_whole(self, repo):
        self.assertEqual(git(repo, "fsck", "--full", "--strict"), "")
        git(repo, "log", "--all", "--stat")
        return repo

    def refs(self, repo):
        return git(repo, "for-each-ref", "--format=%(objectname) %(refname)")

    def warnings(self):
        lines = (self.data / "logs/runs.jsonl").read_text().splitlines()
        return [e for e in map(json.loads, lines) if e["event"] == "warn"]

    def test_repack_between_listing_and_copying(self):
        self.on_compress(f'export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t; cd "{self.repo}"; '
                         'git commit -q --allow-empty -m late; git repack -adq; git prune-packed')
        r = self.run_engine("run", "--only", "projects/repo")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.t / "once").exists())
        self.assertEqual(list(self.repo.glob(".git/objects/??")), [], "the repack did not happen")
        got = self.assert_whole(self.restore() / "repo")
        self.assertEqual(git(got, "status", "--porcelain"), "")
        # the next run looks at the repacked repository, and that archive is whole too
        self.assertEqual(self.run_engine("run", "--only", "projects/repo").returncode, 0)
        got = self.assert_whole(self.restore() / "repo")
        self.assertEqual(git(got, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "HEAD"))

    def test_repack_while_the_copy_is_taken(self):
        # first attempt: half of .git is copied, then git repacks; the second attempt is left alone
        r = self.run_patched(f"""
import subprocess, shutil, os
real, calls = m.clone_tree, []
def clone(src, dst):
    calls.append(1)
    if len(calls) == 1:
        shutil.copytree(src, dst, ignore=lambda d, names: ["objects"] if d == str(src) else [])
        subprocess.run(["git", "-C", {str(self.repo)!r}, "repack", "-adq"], check=True)
    else:
        real(src, dst)
m.clone_tree = clone
import atexit; atexit.register(lambda: print("CALLS", len(calls)))""", "run", "--only", "projects/repo")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("CALLS 2", r.stdout)
        self.assert_whole(self.restore() / "repo")
        self.assertEqual(self.warnings(), [])

    def test_repository_that_never_stops_changing(self):
        stop = threading.Event()

        def work():
            i = 0
            while not stop.is_set():
                i += 1
                self.commit(self.repo, f"w{i % 7}-{i}")
                git(self.repo, "repack", "-adq")

        t = threading.Thread(target=work)
        t.start()
        try:
            for _ in range(4):
                r = self.run_engine("run", "--only", "projects/repo")
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assert_whole(self.restore() / "repo")
        finally:
            stop.set()
            t.join()

    def test_broken_copy_never_replaces_a_good_one(self):
        self.make_repo(self.t / "lib")
        git(self.repo, "submodule", "--quiet", "add", str(self.t / "lib"), "lib")
        self.commit(self.repo, "lib")
        self.assertEqual(self.run_engine("run", "--only", "projects/repo").returncode, 0)
        arc = self.vol / "MacBackup/archives/projects/repo.tar.zst"
        before, rec = arc.read_bytes(), self.index()["units"]["projects/repo"]
        git(self.repo, "repack", "-adq")
        self.commit(self.repo, "new")
        git(self.repo, "repack", "-dq")
        for damage in ("[p.unlink() for p in dst.glob('objects/pack/*')]", "(dst / 'HEAD').unlink()",
                       "(dst / 'refs/heads/main').unlink()", "m.shutil.rmtree(dst / 'modules')"):
            with self.subTest(damage):
                self.broken_copy(damage, arc, before, rec)
        self.assertEqual(self.run_engine("run", "--only", "projects/repo").returncode, 0, "must be repeated by the next run")
        self.assertNotEqual(arc.read_bytes(), before)

    def broken_copy(self, damage, arc, before, rec):
        r = self.run_patched("""
real = m.clone_tree
def clone(src, dst):
    real(src, dst)
    %s
m.clone_tree = clone
m.time.sleep = lambda s: None""" % damage, "run", "--only", "projects/repo")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(arc.read_bytes(), before)
        self.assertEqual(self.index()["units"]["projects/repo"], rec)
        self.assertFalse((self.data / "state/git-copy").exists())

    def test_person_learns_which_project_failed(self):
        self.config(notification_language="ru")
        self.make_repo(self.home / "Documents/fresh")
        self.assertEqual(self.run_engine("run", "--only", "projects/repo").returncode, 0)
        self.commit(self.repo, "new")
        broken = """
real = m.clone_tree
def clone(src, dst):
    real(src, dst)
    if any(n in str(src) for n in %r):
        (dst / "HEAD").unlink()
m.clone_tree = clone
m.time.sleep = lambda s: None"""
        self.assertEqual(self.run_patched(broken % (["repo"],), "run", "--mode", "auto").returncode, 1)
        self.assertEqual(self.alerts(), "", "the first failure is retried silently")
        self.age(2.2)
        self.run_engine("check")
        self.run_engine("check")
        self.assertEqual(self.alerts().count("Проект не сохраняется уже 2 дня"), 1, self.alerts())
        self.assertIn("repo: историю git не удалось скопировать целиком. Прошлая хорошая копия на месте", self.alerts())
        # everything else is saved in the same run; a project without an earlier copy is named honestly
        self.assertTrue(self.index()["units"]["projects/Documents/fresh"]["verify_ok"])
        (self.home / "Documents/fresh").rename(self.home / "Documents/other")
        self.assertEqual(self.run_patched(broken % (["other"],), "run", "--mode", "auto").returncode, 1)
        problem = json.loads((self.data / "state/problem.json").read_text())
        self.assertIn("Documents/other: историю git не удалось скопировать целиком, а прошлой копии ещё нет", problem["reason"])
        self.assertEqual(self.run_engine("run", "--mode", "auto").returncode, 0)
        self.assertIn("Копии снова делаются", self.alerts())

    def test_worktrees_and_branch_names(self):
        names = ["build/x", "dist/y", "target", "Cache/z", "worktrees/w", "node_modules/a", "venv", "foo-shm", "clip.f32"]
        for n in names:
            git(self.repo, "branch", n)
        git(self.repo, "worktree", "add", "-q", "-b", "inner", str(self.repo / ".claude/worktrees/inner"))
        git(self.repo, "worktree", "add", "-q", "-b", "side", str(self.home / "repo-side"))
        for d in ("build", "dist", "target", "Cache", "node_modules"):
            (self.repo / d).mkdir()
            (self.repo / d / "junk").write_text("junk")
        r = self.run_engine("run", "--only", "projects/repo")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        got = self.assert_whole(self.restore() / "repo")
        self.assertEqual(self.refs(got), self.refs(self.repo))
        self.assertEqual({p.name for p in (got / ".git/worktrees").iterdir()}, {"inner", "repo-side"})
        for d in (".claude/worktrees", "build", "dist", "target", "Cache", "node_modules"):
            self.assertFalse((got / d).exists(), f"{d} must stay out of the archive")
        # the linked copy opens after a restore to the same place
        self.repo.rename(self.t / "old-repo")
        got.rename(self.repo)
        side = self.home / "repo-side"
        self.assertEqual(git(side, "branch", "--show-current"), "side")
        self.assertEqual(git(side, "status", "--porcelain"), "")

    def test_unusual_repositories(self):
        repos = self.home / "many"
        (repos / "empty").mkdir(parents=True)
        git(repos / "empty", "init", "-q")
        git(self.home, "clone", "-q", "--bare", str(self.repo), str(repos / "bare.git"))
        git(repos / "bare.git", "branch", "build/x")
        git(self.home, "clone", "-q", "--depth", "1", f"file://{self.repo}", str(repos / "shallow"))
        git(self.home, "clone", "-q", "--shared", str(self.repo), str(repos / "shared"))
        self.make_repo(repos / "super")
        git(repos / "super", "submodule", "--quiet", "add", str(self.repo), "sub")
        git(repos / "super", "commit", "-q", "-m", "sub")
        (repos / "detached").mkdir()
        git(self.home, "clone", "-q", str(self.repo), str(repos / "detached"))
        git(repos / "detached", "checkout", "-q", "--detach", "HEAD~1")
        (repos / "detached/.git/index.lock").write_text("")      # git is working right now: must not come back on restore
        r = self.run_engine("run", "--only", "projects/many")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.warnings(), [])
        got = self.restore("projects/many") / "many"
        for n in ("bare.git", "shallow", "shared", "super", "super/sub", "detached"):
            self.assert_whole(got / n)
            self.assertEqual(self.refs(got / n), self.refs(repos / n))
        self.assertFalse((got / "detached/.git/index.lock").exists())

    def test_repository_already_damaged_on_the_mac(self):
        """Not the copy's fault: the work is still saved, but the last good archive is set aside, once."""
        self.assertEqual(self.run_engine("run", "--only", "projects/repo").returncode, 0)
        kept = lambda: list((self.vol / "MacBackup/kept").rglob("*.tar.zst"))  # noqa: E731
        git(self.repo, "update-ref", "refs/t3/snap", git(self.repo, "commit-tree", "-m", "snap", "HEAD^{tree}"))
        snap = git(self.repo, "rev-parse", "refs/t3/snap")
        (self.repo / ".git/objects" / snap[:2] / snap[2:]).unlink()
        self.assertEqual(self.run_engine("run", "--only", "projects/repo").returncode, 0)
        self.assertIn("refs/t3/snap", self.warnings()[-1]["message"])
        self.assertEqual(kept(), [], "branches are fine: nothing to set aside")
        blob = git(self.repo, "rev-parse", "HEAD~2:f1.txt")
        (self.repo / ".git/objects" / blob[:2] / blob[2:]).unlink()
        for i in range(2):
            (self.repo / "note.txt").write_text(f"today's work {i}")
            r = self.run_engine("run", "--only", "projects/repo")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(len(kept()), 1)
            self.config(notification_language="ru")
            self.run_engine("check")
            self.assertEqual(self.alerts().count("Git-проект повреждён на самом Mac"), 1, self.alerts())
        self.assertIn("repo: git не может прочитать ветки. Копия, сделанная до этого, хранится на диске 90 дней", self.alerts())
        self.assertEqual((self.restore() / "repo/note.txt").read_text(), "today's work 1")


if __name__ == "__main__":
    unittest.main()
