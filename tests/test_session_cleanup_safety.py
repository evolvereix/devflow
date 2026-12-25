"""清理会话时拒绝跨越存储目录的符号链接。"""
import shutil
from unittest import mock

from test_sessions import CodexFixture, SessionsFixture, SID
from sessions import claude, codex, safety

CLAUDE_SID = "00000000-0000-4000-8000-000000abcdef"


def ignore(*_args):
    pass


class CodexCleanupSafety(CodexFixture):
    def test_external_and_broken_store_links_are_refused_before_purge(self):
        rollout = codex._find_rollout(self.codex_home, SID)
        outside = self.codex_home.parent / "external.sqlite"
        for name in (
            "state_5.sqlite", "sqlite/codex.db", "sqlite/codex-dev.db", "memories_1.sqlite",
            "memories_v2_1.sqlite", ".codex-global-state.sqlite", "thread_history_1.sqlite",
            "goals_1.sqlite", "queue_1.sqlite", "logs_2.sqlite", "sqlite/codex-thread-summaries-dev.db",
            "state_5.sqlite.bak-test", "sqlite/codex.db.bak-test", "sqlite/codex-dev.db.bak-test",
            "state_5.sqlite-wal", "sqlite/codex-dev.db-shm",
        ):
            db = self.codex_home / name
            exists = db.exists()
            if exists:
                db.rename(outside)
            else:
                shutil.copyfile(self.codex_home / "state_5.sqlite", outside)
            original = outside.read_bytes()
            for target in (outside, outside.with_name("missing")):
                with self.subTest(name=name, target=target.name), mock.patch.object(codex, "_official_delete") as delete:
                    db.symlink_to(target)
                    with self.assertRaisesRegex(RuntimeError, "symlink"):
                        codex.purge([SID], note=ignore)
                    if name.startswith(("sqlite/codex.db", "sqlite/codex-dev.db")):
                        with self.assertRaisesRegex(RuntimeError, "symlink"):
                            codex.refresh_chatgpt(note=ignore)
                    if name in ("state_5.sqlite", "sqlite/codex.db", "sqlite/codex-dev.db"):
                        with self.assertRaisesRegex(RuntimeError, "symlink"):
                            codex.set_provider([SID], note=ignore)
                    delete.assert_not_called()
                    self.assertTrue(rollout.is_file())
                    self.assertEqual(outside.read_bytes(), original)
                    db.unlink()
            if exists:
                outside.rename(db)
            else:
                outside.unlink()


class ClaudeCleanupSafety(SessionsFixture):
    def setUp(self):
        super().setUp()
        project = self.claude_home / "projects" / "-tmp-proj"
        project.mkdir(parents=True)
        (project / f"{CLAUDE_SID}.jsonl").write_text("{}")

    def test_external_transcripts_cannot_authorize_terminating_a_holder(self):
        projects = self.claude_home / "projects"
        outside = self.claude_home.parent / "elsewhere"
        outside.mkdir()
        transcript = outside / f"{CLAUDE_SID}.jsonl"
        transcript.write_text("{}")
        (projects / "external").symlink_to(outside, target_is_directory=True)
        (projects / "alias").mkdir()
        (projects / "alias" / transcript.name).symlink_to(transcript)

        def holders(paths):
            return [12345] if any(p.resolve() == transcript.resolve() for p in paths) else []

        with mock.patch.object(safety, "find_holders", side_effect=holders) as find, \
                mock.patch.object(safety, "terminate_pids") as terminate:
            self.assertEqual(claude.purge([CLAUDE_SID], terminate_holders=True, note=ignore), 2)
        terminate.assert_not_called()
        self.assertTrue(find.call_args.args[0])
        self.assertEqual(transcript.read_text(), "{}")
