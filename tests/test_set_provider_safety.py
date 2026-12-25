"""会话文件被占用时，切换 provider 必须保持原始数据不变。"""
import json
import shutil
import sqlite3
import sys
import unittest
from contextlib import closing

from test_sessions import CodexFixture, SID
from sessions import codex


class TestSetProviderSafety(CodexFixture):
    def setUp(self):
        super().setUp()
        self.state = self.codex_home / 'state_5.sqlite'
        self.catalog = self.codex_home / 'sqlite' / 'codex.db'
        (self.catalog.parent / 'codex-dev.db').rename(self.catalog)
        with closing(sqlite3.connect(self.state)) as c:
            c.execute("ALTER TABLE threads ADD COLUMN model_provider TEXT DEFAULT 'old'")
        with closing(sqlite3.connect(self.catalog)) as c:
            c.execute("ALTER TABLE local_thread_catalog ADD COLUMN model_provider TEXT DEFAULT 'old'")
        self.rollout = codex._find_rollout(self.codex_home, SID)
        head, _, rest = self.rollout.read_bytes().partition(b'\n')
        record = json.loads(head)
        record['payload']['model_provider'] = 'old'
        self.rollout.write_bytes(json.dumps(record).encode() + b'\n' + rest)

    def assert_unchanged(self, original):
        for db, table, key in [(self.state, 'threads', 'id'), (self.catalog, 'local_thread_catalog', 'thread_id')]:
            with closing(sqlite3.connect(db)) as c:
                self.assertEqual(c.execute(f'SELECT model_provider FROM {table} WHERE {key}=?', (SID,)).fetchone()[0], 'old')
        self.assertEqual(self.rollout.read_bytes(), original)

    @unittest.skipUnless(sys.platform.startswith('linux') or shutil.which('lsof'), 'requires /proc or lsof for a real open-file regression')
    def test_open_rollout_is_rejected_without_replacing_writer_file(self):
        original = self.rollout.read_bytes()
        with self.rollout.open('a') as writer:
            with self.assertRaisesRegex(RuntimeError, 'target rollout is open'):
                codex.set_provider([SID], note=lambda *_: None)
            self.assert_unchanged(original)
            writer.write('{"after_rejection":true}\n')
            writer.flush()
            self.assertTrue(self.rollout.read_bytes().endswith(b'{"after_rejection":true}\n'))
