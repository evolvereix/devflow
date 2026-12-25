"""会话安全回归测试，所有数据均写入临时目录。"""
import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from sessions import codex as codex_provider  # noqa: E402
from sessions import sqlite_util  # noqa: E402

SID = "01a00000-1111-7222-8333-444455556666"
SID_PL_PURGE = "01a04444-1111-7222-8333-444455554444"


class SessionsFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.codex_home = base / "codex"
        self.claude_home = base / "claude"
        self.projectless = base / "documents-codex"
        env = patch.dict(os.environ, {
            "HOME": str(base),
            "CODEX_HOME": str(self.codex_home),
            "CODEX_DESKTOP_LOG_DIR": str(base / "codex-logs"),
            "CODEX_PROJECTLESS_ROOT": str(self.projectless),
            "CODEX_PURGE_SKIP_OFFICIAL": "1",
            "CLAUDE_CONFIG_DIR": str(self.claude_home),
            "CLAUDE_DESKTOP_SESSIONS_DIR": str(base / "claude-desktop-sessions"),
            "CLAUDE_SCRATCHPAD_ROOT": str(base / "scratch"),
        })
        env.start()
        self.addCleanup(env.stop)


class CodexFixture(SessionsFixture):
    def setUp(self):
        super().setUp()
        (self.codex_home / "sqlite").mkdir(parents=True)
        rollout_dir = self.codex_home / "sessions" / "2026" / "09" / "01"
        rollout_dir.mkdir(parents=True)
        rollout = rollout_dir / f"rollout-2026-09-01T10-00-00-{SID}.jsonl"
        rollout.write_text(
            json.dumps({"type": "session_meta", "payload": {"id": SID, "cwd": "/tmp/proj"}})
            + "\n", encoding="utf-8",
        )
        with contextlib.closing(sqlite3.connect(self.codex_home / "state_5.sqlite")) as conn:
            conn.execute("""
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY, updated_at INTEGER, cwd TEXT, title TEXT,
                    archived INTEGER DEFAULT 0, first_user_message TEXT, rollout_path TEXT
                )
            """)
            conn.execute(
                "INSERT INTO threads VALUES (?, 1788300000, '/tmp/proj', ?, 0, 'fix', ?)",
                (SID, "Login bug fix\nlong second line", str(rollout)),
            )
            conn.commit()
        with contextlib.closing(sqlite3.connect(self.codex_home / "sqlite" / "codex-dev.db")) as conn:
            conn.execute("""
                CREATE TABLE local_thread_catalog (
                    host_id TEXT, thread_id TEXT, display_title TEXT, source_kind TEXT
                )
            """)
            conn.execute(
                "INSERT INTO local_thread_catalog VALUES ('vscode:1', ?, 'Login bug fix', 'vscode')",
                (SID,),
            )
            conn.commit()


class TestDiscover(CodexFixture):
    def test_codex_discover_survives_missing_wal_sidecars(self):
        """codex / ChatGPT 都没在跑时 state_5 是「WAL 模式、无 -wal/-shm」：list 仍要读到 threads 行。"""
        db = self.codex_home / "state_5.sqlite"
        conn = sqlite3.connect(str(db))
        conn.execute("PRAGMA journal_mode=wal")
        conn.execute("UPDATE threads SET archived=0 WHERE id=?", (SID,))
        conn.commit()
        conn.close()  # 最后一个连接关闭：checkpoint 后带走侧文件，正是 codex 干净退出后的状态
        for suffix in ("-wal", "-shm"):
            Path(f"{db}{suffix}").unlink(missing_ok=True)

        info = {s.session_id: s for s in codex_provider.discover()}[SID]
        self.assertEqual(info.title, "Login bug fix")
        self.assertTrue(codex_provider.owns_session(SID))
        for suffix in ("-wal", "-shm"):
            self.assertFalse(Path(f"{db}{suffix}").exists())  # 只读探测不能自己造出侧文件


class TestCodexPurge(CodexFixture):
    def setUp(self):
        super().setUp()
        doomed = self.projectless / "2026-09-05" / "purge-me"
        (doomed / "outputs").mkdir(parents=True)
        (doomed / "work").mkdir()
        (doomed / "outputs" / "draft.md").write_text("待删产出", encoding="utf-8")
        (self.codex_home / "config.toml").write_text(
            f'[projects."{doomed}"]\ntrust_level = "trusted"\n', encoding="utf-8",
        )
        with contextlib.closing(sqlite3.connect(self.codex_home / "state_5.sqlite")) as conn:
            conn.execute(
                "INSERT INTO threads VALUES (?, 1788500000, ?, 'Projectless doomed', 0, 'hi', NULL)",
                (SID_PL_PURGE, str(doomed)),
            )
            conn.commit()

    def test_purge_keeps_a_workdir_still_used_by_a_sibling_thread(self):
        """子线程的 cwd 继承父对话的目录：purge 子线程不能把父对话的目录删了。"""
        doomed = self.projectless / "2026-09-05" / "purge-me"
        parent = "01a02222-1111-7222-8333-444455552222"
        conn = sqlite3.connect(str(self.codex_home / "state_5.sqlite"))
        conn.execute(
            "INSERT INTO threads VALUES (?, 1788500001, ?, 'Parent chat', 0, 'hi', NULL)",
            (parent, str(doomed)),
        )
        conn.commit()
        conn.close()

        notes = []
        self.assertEqual(codex_provider.purge([SID_PL_PURGE], note=notes.append), 0)
        self.assertIn(
            f"projectless_dir={doomed} kept — still used by 1 other thread(s): {parent}",
            notes,
        )
        # 目录、产出、trust 条目都还在；被 purge 的子线程自己的行照删
        self.assertEqual((doomed / "outputs" / "draft.md").read_text(), "待删产出")
        config = (self.codex_home / "config.toml").read_text(encoding="utf-8")
        self.assertIn(f'{self.projectless}/2026-09-05/purge-me', config)
        conn = sqlite3.connect(str(self.codex_home / "state_5.sqlite"))
        self.assertEqual(
            [r[0] for r in conn.execute("SELECT id FROM threads WHERE cwd = ?", (str(doomed),))],
            [parent],
        )
        conn.close()


class TestSqliteReadonlyFallback(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "state.sqlite"
        conn = sqlite3.connect(str(self.db))
        conn.execute("PRAGMA journal_mode=wal")
        conn.execute("CREATE TABLE threads (id TEXT)")
        conn.execute("INSERT INTO threads VALUES (?)", (SID,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        for suffix in ("-wal", "-shm"):
            Path(f"{self.db}{suffix}").unlink(missing_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_quiescent_wal_is_read_only_without_creating_sidecars(self):
        # 不同 SQLite 实现下，普通 mode=ro 可能报错，也可能在可写目录创建侧文件。
        with patch.object(sqlite_util, "_probe", wraps=sqlite_util._probe) as probe:
            with contextlib.closing(sqlite_util.connect_readonly_retry(self.db)) as conn:
                self.assertEqual(conn.execute("SELECT id FROM threads").fetchone()[0], SID)
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute("DELETE FROM threads")
            probe.assert_called_once_with(self.db.resolve(), immutable=True)
        self.assertEqual(sqlite_util.count(self.db, "SELECT count(*) FROM threads"), "1")
        for suffix in ("-wal", "-shm"):
            self.assertFalse(Path(f"{self.db}{suffix}").exists())
