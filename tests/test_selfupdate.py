"""`devflow-cli update`（lib/selfupdate.py）与 install.sh 的离线单测。

全部在临时目录里造一套 bare origin + clone，用真实的 git 跑真实的 fetch/快进；
不联网、不碰用户的 ~/.devflow。fixture 仓库的内容直接从**当前工作副本**拷贝
（bin/ + lib/），所以里面的 bin/devflow-cli 是真 CLI，自检与 install.sh
走的 update 路径都是真的在跑；同时不依赖当前改动是否已经 commit。

所有 git 调用都跑在 GIT_CONFIG_GLOBAL=/dev/null + 显式身份的环境里（setUpModule
注入进 os.environ，被测代码 fork 出去的 git 也继承），避免机器全局配置干扰。
"""
from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import selfupdate  # noqa: E402

GIT_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "devflow-cli test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "devflow-cli test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_TERMINAL_PROMPT": "0",
}

_SAVED_ENV: dict = {}


def setUpModule() -> None:
    for key in selfupdate.plugins_mod._GIT_LOCATION_VARS:
        _SAVED_ENV[key] = os.environ.pop(key, None)
    for key, value in GIT_ENV.items():
        _SAVED_ENV[key] = os.environ.get(key)
        os.environ[key] = value


def tearDownModule() -> None:
    for key, old in _SAVED_ENV.items():
        if old is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = old


def git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=str(cwd), text=True, capture_output=True, check=True
    )
    return completed.stdout.strip()


def seed_worktree(dest: Path) -> None:
    """把真 CLI 的最小可运行子集拷进 fixture 仓库。"""
    # 不拷 __pycache__：被测 CLI 运行时会重写 .pyc，提交进 fixture 就会被判成未提交改动。
    skip = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copytree(ROOT / "bin", dest / "bin", ignore=skip)
    shutil.copytree(ROOT / "lib", dest / "lib", ignore=skip)
    (dest / "lib/_version.py").write_text('VERSION = "1.0.0"\n', encoding="utf-8")


class UpdateRefusals(unittest.TestCase):
    """origin.git（bare）+ upstream（推送用工作副本）+ .devflow/source（被测 clone）。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.origin = self.base / "origin.git"
        self.upstream = self.base / "upstream"
        self.home = self.base / ".devflow"
        self.clone = self.home / "source"

        git(self.base, "init", "--bare", str(self.origin))
        git(self.origin, "symbolic-ref", "HEAD", "refs/heads/master")

        self.upstream.mkdir()
        git(self.upstream, "init")
        git(self.upstream, "symbolic-ref", "HEAD", "refs/heads/master")
        seed_worktree(self.upstream)
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-m", "seed")
        git(self.upstream, "remote", "add", "origin", str(self.origin))
        git(self.upstream, "push", "-u", "origin", "master")

        self.home.mkdir(parents=True, exist_ok=True)
        git(self.base, "clone", str(self.origin), str(self.clone))

    def tearDown(self):
        self.temp.cleanup()

    def head(self, repo: Path) -> str:
        return git(repo, "rev-parse", "HEAD")

    def update(self, **kwargs) -> None:
        kwargs.setdefault("home", self.home)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            selfupdate.perform_update(self.clone, **kwargs)

    def test_self_check_rollback_restores_original_checkout(self):
        self.clone = self.clone.rename(self.home / "source 'with spaces'")
        before = self.head(self.clone)
        git(self.upstream, "checkout", "-b", "broken")
        (self.upstream / "bin/devflow-cli").write_text("raise SystemExit(1)\n", encoding="utf-8")
        git(self.upstream, "commit", "-am", "break self check")
        git(self.upstream, "push", "origin", "broken")
        git(self.clone, "checkout", "-b", "topic'branch")
        for branch in ("topic'branch", "HEAD"):
            if branch == "HEAD":
                git(self.clone, "checkout", "--detach", before)
            with self.subTest(branch=branch), self.assertRaisesRegex(RuntimeError, "自检") as caught:
                self.update(ref="broken")
            rollback = str(caught.exception).split("回滚：")[-1]
            subprocess.run(["bash", "-c", rollback], cwd=self.base, check=True, capture_output=True)
            self.assertEqual(selfupdate.current_branch(self.clone), branch)
            self.assertEqual(self.head(self.clone), before)
            self.assertEqual(git(self.clone, "rev-parse", "broken"), self.head(self.upstream))


class InstallScript(unittest.TestCase):
    """install.sh 的端到端：首次安装 → 幂等重跑（走 update 路径）。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.fake_home = self.base / "home"
        self.fake_home.mkdir()
        self.origin = self.base / "origin.git"
        self.upstream = self.base / "upstream"
        self.install_root = self.fake_home / ".devflow"
        self.profile = self.fake_home / "profile"

        git(self.base, "init", "--bare", str(self.origin))
        git(self.origin, "symbolic-ref", "HEAD", "refs/heads/master")
        self.upstream.mkdir()
        git(self.upstream, "init")
        git(self.upstream, "symbolic-ref", "HEAD", "refs/heads/master")
        seed_worktree(self.upstream)
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-m", "seed")
        git(self.upstream, "remote", "add", "origin", str(self.origin))
        git(self.upstream, "push", "-u", "origin", "master")

    def tearDown(self):
        self.temp.cleanup()

    def run_install(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env.update(
            HOME=str(self.fake_home),
            DEVFLOW_HOME=str(self.install_root),
            DEVFLOW_REPO_URL=f"file://{self.origin}",
            DEVFLOW_PROFILE=str(self.profile),
            SHELL="/bin/zsh",
            DEVFLOW_NO_PLUGIN="1",
        )
        return subprocess.run(
            ["bash", str(ROOT / "install.sh"), *args],
            cwd=str(self.base),
            text=True,
            capture_output=True,
            env=env,
        )

    def path_lines(self) -> list:
        if not self.profile.exists():
            return []
        return [
            line
            for line in self.profile.read_text(encoding="utf-8").splitlines()
            if ".devflow/bin" in line and not line.strip().startswith("#")
        ]

    def test_install_then_reinstall_is_idempotent(self):
        first = self.run_install("--ref", "master")
        self.assertEqual(first.returncode, 0, first.stderr)

        source = self.install_root / "source"
        link = self.install_root / "bin" / "devflow-cli"
        self.assertTrue((source / ".git").exists())
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), "../source/bin/devflow-cli")
        self.assertEqual(link.resolve(), (source / "bin" / "devflow-cli").resolve())
        self.assertIn("devflow-cli 1.0.0", first.stdout)
        self.assertEqual(len(self.path_lines()), 1, self.profile.read_text(encoding="utf-8"))

        # 第二次：不重新克隆，改走 devflow-cli update；PATH 行不重复追加。
        second = self.run_install("--ref", "master")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("devflow-cli update", second.stdout)
        self.assertIn("已是最新", second.stdout)
        self.assertEqual(len(self.path_lines()), 1, self.profile.read_text(encoding="utf-8"))

    def test_origin_mismatch_does_not_print_credentials(self):
        self.assertEqual(self.run_install("--ref", "master", "--no-modify-path").returncode, 0)
        source = self.install_root / "source"
        git(source, "remote", "set-url", "origin", "https://bob:hunter2@example.invalid/x.git")
        result = self.run_install("--repo", f"file://{self.origin}", "--no-modify-path")
        self.assertEqual(result.returncode, 1)
        self.assertIn("不一致", result.stderr)
        for secret in ("bob", "hunter2", "example.invalid"):
            self.assertNotIn(secret, result.stdout + result.stderr)

        git(source, "remote", "remove", "origin")
        result = self.run_install("--repo", f"file://{self.origin}", "--no-modify-path")
        self.assertEqual(result.returncode, 1)
        self.assertIn("没有配置 origin", result.stderr)


if __name__ == "__main__":
    unittest.main()
