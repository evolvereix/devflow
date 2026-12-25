"""Three-surface Antigravity fixtures. All paths and app/process control are isolated."""
import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from sessions import antigravity, gc as gc_domain, safety

PARENT = "00000000-1010-4000-8000-000000000001"


def truth(root, cid):
    db = root / "conversations" / (cid + ".db")
    db.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript("""
            CREATE TABLE trajectory_meta (trajectory_id TEXT PRIMARY KEY, cascade_id TEXT,
                trajectory_type INTEGER, source INTEGER);
            CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER,
                has_subtrajectory NUMERIC, metadata BLOB);
            CREATE TABLE parent_references (idx INTEGER PRIMARY KEY, data BLOB);
            CREATE TABLE trajectory_metadata_blob (id TEXT PRIMARY KEY DEFAULT 'main', data BLOB);
        """)
        conn.execute("INSERT INTO trajectory_meta VALUES (?, ?, 1, 1)", (cid, cid))
        # Protobuf field 6 holds the root conversation UUID.
        meta = bytes([6 << 3 | 2, len(cid)]) + cid.encode()
        conn.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (meta,))
    return db


class AntigravitySessions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        gemini = base / "gemini"
        desktop = gemini / "antigravity"
        ide = gemini / "antigravity-ide"
        self.cli = gemini / "antigravity-cli"
        overrides = {
            "HOME": base / "home",
            "ANTIGRAVITY_GEMINI_DIR": gemini,
            "ANTIGRAVITY_APP_DATA_DIR": self.cli,
            "ANTIGRAVITY_DESKTOP_SUPPORT_DIR": base / "support-desktop",
            "ANTIGRAVITY_IDE_SUPPORT_DIR": base / "support-ide",
            "ANTIGRAVITY_LOG_DIR": base / "log-desktop",
            "ANTIGRAVITY_IDE_LOG_DIR": base / "log-ide",
            "ANTIGRAVITY_TMP_DIR": base / "scratch",
        }
        env = patch.dict(os.environ, {k: str(v) for k, v in overrides.items()})
        env.start()
        self.addCleanup(env.stop)
        conversations = [root / "conversations" for root in (desktop, ide, self.cli)]
        for path in (*overrides.values(), *conversations):
            path.mkdir(parents=True, exist_ok=True)
        self.mock_safety("app_running", return_value=False)
        self.mock_safety("quit_app", return_value=True)
        self.mock_safety("open_app", return_value=True)
        self.holders = self.mock_safety("find_holders", return_value=[])
        self.notes = []

    def mock_safety(self, name, **kwargs):
        patcher = patch.object(safety, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_purge_refuses_holders_and_does_not_terminate_ancestor(self):
        source = truth(self.cli, PARENT)
        self.holders.return_value = [12001]
        self.mock_safety("describe_pid", return_value="test-holder")
        self.mock_safety("is_ancestor_pid", return_value=True)
        terminate = self.mock_safety("terminate_pids")
        with self.assertRaisesRegex(RuntimeError, "12001"):
            antigravity.purge([PARENT], note=self.notes.append)
        with self.assertRaises(RuntimeError):
            antigravity.purge([PARENT], terminate_holders=True, note=self.notes.append)
        terminate.assert_not_called()
        self.assertTrue(source.exists())

    def test_gc_older_than_prunes_history_jsonl_and_implicit_cache(self):
        now = time.time()
        cutoff = now - 7 * 86400
        old_ts = now - 20 * 86400
        fresh_ts = now - 3600

        imp_dir = self.cli / "implicit"
        imp_dir.mkdir(parents=True)
        old_pb = imp_dir / "035f47fd-0747-4878-adf8-33d5ae8d07ee.pb"
        fresh_pb = imp_dir / "04d9f8fb-89aa-462a-905f-358413335607.pb"
        non_uuid_pb = imp_dir / "keep.pb"
        for path, mtime in ((old_pb, old_ts), (fresh_pb, fresh_ts), (non_uuid_pb, old_ts)):
            path.write_bytes(b"pb")
            os.utime(path, (mtime, mtime))

        history = self.cli / "history.jsonl"
        old_line = json.dumps({"display": "old prompt", "timestamp": int(old_ts * 1000), "workspace": "/tmp"})
        fresh_line = json.dumps({"display": "fresh prompt", "timestamp": int(fresh_ts * 1000), "workspace": "/tmp"})
        no_ts_line = json.dumps({"display": "no ts"})
        history.write_text("\n".join([old_line, fresh_line, no_ts_line]) + "\n", encoding="utf-8")

        # 默认 A 档不碰时效性的 history.jsonl 与 implicit/
        self.assertEqual(gc_domain.run(["antigravity"], note=self.notes.append), 0)
        self.assertTrue(old_pb.is_file())
        self.assertEqual(len(history.read_text(encoding="utf-8").splitlines()), 3)

        # B 档按行级 timestamp 裁 history.jsonl、按 mtime 裁 implicit/<uuid>.pb
        notes = []
        self.assertEqual(gc_domain.run(["antigravity"], older_than=cutoff, note=notes.append), 0)
        self.assertFalse(old_pb.exists())
        self.assertTrue(fresh_pb.is_file())
        self.assertTrue(non_uuid_pb.is_file())
        remaining = history.read_text(encoding="utf-8").splitlines()
        self.assertEqual(remaining, [fresh_line, no_ts_line])
        joined = "\n".join(notes)
        self.assertIn("gc antigravity: implicit removed=1", joined)
        self.assertIn("gc antigravity: history.jsonl removed=1", joined)

        # 所有行均过期时自动移除空 history.jsonl
        history.write_text(old_line + "\n", encoding="utf-8")
        self.assertEqual(gc_domain.run(["antigravity"], older_than=cutoff, note=lambda *_: None), 0)
        self.assertFalse(history.exists())


if __name__ == "__main__":
    unittest.main()
