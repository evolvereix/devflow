"""验证 SQLite 计数和线程 ID 收集能读取尚未写回主库的 WAL。"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from sessions import sqlite_util


SID = "01a00000-1111-7222-8333-444455556666"
OTHER = "01a09999-1111-7222-8333-444455559999"
ABSENT = "01a08888-1111-7222-8333-444455558888"


class TestSqliteThreadCounts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "state.sqlite"

    def test_uncheckpointed_wal_counts_rows_and_collects_exact_ids(self):
        writer = sqlite3.connect(self.db)
        self.addCleanup(writer.close)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE history (thread_id TEXT)")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.executemany("INSERT INTO history VALUES (?)", [(SID,), (SID,), (OTHER,)])
        writer.commit()
        self.assertGreater(Path(f"{self.db}-wal").stat().st_size, 0)
        snapshot = sqlite_util.connect(self.db, readonly=True, immutable=True)
        try:
            self.assertEqual(snapshot.execute("SELECT COUNT(*) FROM history").fetchone()[0], 0)
        finally:
            snapshot.close()
        owned = {"already-collected"}
        traced = []
        original_connect = sqlite_util.connect_readonly_retry

        def trace_connect(db):
            conn = original_connect(db)
            conn.set_trace_callback(traced.append)
            return conn

        with mock.patch.object(sqlite_util, "connect_readonly_retry", side_effect=trace_connect):
            count = sqlite_util.count_thread_rows(self.db, "history", "thread_id", [SID, ABSENT], owned)
        self.assertEqual(count, "2")
        self.assertEqual(owned, {"already-collected", SID})
        self.assertEqual(len(traced), 1)
        self.assertIn("GROUP BY", traced[0])


if __name__ == "__main__":
    unittest.main()
