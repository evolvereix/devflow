"""主会话与 subagent 区分、展开展示及级联清理测试（全部写入临时目录）。"""
from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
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

from sessions import antigravity, claude, codex, render, safety  # noqa: E402
from sessions import cli as session_cli  # noqa: E402
from sessions.model import SessionInfo  # noqa: E402
from test_antigravity_sessions import truth as agy_truth  # noqa: E402
from test_sessions import SessionsFixture  # noqa: E402

MAIN_ID = "01a20000-0000-7000-8000-000000000001"
SUB1_ID = "01a20000-0000-7000-8000-000000000011"
SUB2_ID = "01a20000-0000-7000-8000-000000000012"
GRAND_ID = "01a20000-0000-7000-8000-000000000021"
FORK_ID = "01a20000-0000-7000-8000-000000000031"
ORPHAN_ID = "01a20000-0000-7000-8000-000000000041"
GONE_PARENT = "01a20000-0000-7000-8000-000000000099"
OTHER_MAIN = "01a20000-0000-7000-8000-000000000002"
CLAUDE_MAIN = "00000000-0000-4000-8000-000000000101"
CLAUDE_PRIOR_1 = "00000000-0000-4000-8000-000000000102"
CLAUDE_PRIOR_2 = "00000000-0000-4000-8000-000000000103"
CLAUDE_PRIOR_GONE = "00000000-0000-4000-8000-000000000199"


def _load_cli():
    name = "devflow_subagent_cli"
    if name in sys.modules:
        return sys.modules[name]
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / "bin/devflow-cli"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


def _write_rollout(base: Path, sid: str, payload: dict, extra_lines=()) -> Path:
    day = base / "sessions" / "2026" / "12" / "30"
    day.mkdir(parents=True, exist_ok=True)
    path = day / f"rollout-2026-12-30T10-00-00-{sid}.jsonl"
    lines = [json.dumps({"type": "session_meta", "payload": payload}, ensure_ascii=False)]
    lines.extend(json.dumps(line, ensure_ascii=False) for line in extra_lines)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class _CodexSubagentsFixture(SessionsFixture):
    def setUp(self):
        super().setUp()
        (self.codex_home / "sqlite").mkdir(parents=True)
        self.workdir = self.projectless / "2026-12-30" / "demo"
        (self.workdir / "outputs").mkdir(parents=True)
        (self.workdir / "outputs" / "report.md").write_text("ok", encoding="utf-8")
        (self.codex_home / "config.toml").write_text(
            'model_provider = "openai"\n\n'
            '[model_providers.custom]\nbase_url = "https://example.invalid"\n\n'
            f'[projects."{self.workdir}"]\ntrust_level = "trusted"\n',
            encoding="utf-8",
        )

        self.main_rollout = _write_rollout(
            self.codex_home,
            MAIN_ID,
            {
                "id": MAIN_ID,
                "session_id": MAIN_ID,
                "cwd": str(self.workdir),
                "model_provider": "custom",
                "source": "vscode",
                "thread_source": "user",
            },
        )
        self.sub1_rollout = _write_rollout(
            self.codex_home,
            SUB1_ID,
            {
                "id": SUB1_ID,
                "session_id": MAIN_ID,
                "parent_thread_id": MAIN_ID,
                "cwd": str(self.workdir),
                "model_provider": "custom",
                "thread_source": "subagent",
                "agent_nickname": "Copernicus",
                "agent_path": "/root/arch",
                "source": {
                    "subagent": {
                        "thread_spawn": {
                            "parent_thread_id": MAIN_ID,
                            "depth": 1,
                            "agent_nickname": "Copernicus",
                            "agent_path": "/root/arch",
                        }
                    }
                },
            },
            extra_lines=[
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "# AGENTS.md instructions <INSTRUCTIONS> ..."}],
                    },
                }
            ],
        )
        self.grand_rollout = _write_rollout(
            self.codex_home,
            GRAND_ID,
            {
                "id": GRAND_ID,
                "session_id": SUB1_ID,
                "parent_thread_id": SUB1_ID,
                "cwd": str(self.workdir),
                "model_provider": "custom",
                "thread_source": "subagent",
                "agent_nickname": "Zeno",
                "agent_path": "/root/arch/detail",
                "source": {
                    "subagent": {
                        "thread_spawn": {
                            "parent_thread_id": SUB1_ID,
                            "depth": 2,
                            "agent_nickname": "Zeno",
                            "agent_path": "/root/arch/detail",
                        }
                    }
                },
            },
        )
        self.fork_rollout = _write_rollout(
            self.codex_home,
            FORK_ID,
            {
                "id": FORK_ID,
                "session_id": FORK_ID,
                "forked_from_id": MAIN_ID,
                "cwd": "/tmp/other",
                "model_provider": "custom",
                "source": "vscode",
                "thread_source": "user",
            },
        )
        self.orphan_rollout = _write_rollout(
            self.codex_home,
            ORPHAN_ID,
            {
                "id": ORPHAN_ID,
                "session_id": GONE_PARENT,
                "parent_thread_id": GONE_PARENT,
                "cwd": "/tmp/other",
                "model_provider": "custom",
                "thread_source": "subagent",
                "agent_nickname": "Bohr",
                "agent_path": "/root/orphan",
                "source": {
                    "subagent": {
                        "thread_spawn": {
                            "parent_thread_id": GONE_PARENT,
                            "depth": 1,
                            "agent_nickname": "Bohr",
                            "agent_path": "/root/orphan",
                        }
                    }
                },
            },
        )

        with contextlib.closing(sqlite3.connect(self.codex_home / "state_5.sqlite")) as conn:
            conn.executescript("""
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY,
                    updated_at INTEGER,
                    cwd TEXT,
                    title TEXT,
                    archived INTEGER DEFAULT 0,
                    first_user_message TEXT,
                    rollout_path TEXT,
                    model_provider TEXT,
                    source TEXT,
                    thread_source TEXT,
                    agent_nickname TEXT,
                    agent_role TEXT,
                    agent_path TEXT,
                    attached_thread_parent_id TEXT
                );
                CREATE TABLE thread_spawn_edges (
                    parent_thread_id TEXT,
                    child_thread_id TEXT,
                    status TEXT
                );
            """)
            rows = [
                (MAIN_ID, 1798600500, str(self.workdir), "Main task", 0, "main prompt", str(self.main_rollout),
                 "custom", "vscode", "user", None, None, None, None),
                (SUB1_ID, 1798600400, str(self.workdir), "", 0, "", str(self.sub1_rollout),
                 "custom", json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": MAIN_ID, "depth": 1}}}),
                 "subagent", "Copernicus", None, "/root/arch", None),
                (GRAND_ID, 1798600300, str(self.workdir), "", 0, "", str(self.grand_rollout),
                 "custom", json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": SUB1_ID, "depth": 2}}}),
                 "subagent", "Zeno", None, "/root/arch/detail", None),
                (FORK_ID, 1798600200, "/tmp/other", "Selected text fork", 0, "# Selected text", str(self.fork_rollout),
                 "custom", "vscode", "user", None, None, None, MAIN_ID),
                (ORPHAN_ID, 1798600100, "/tmp/other", "", 0, "", str(self.orphan_rollout),
                 "custom", json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": GONE_PARENT, "depth": 1}}}),
                 "subagent", "Bohr", None, "/root/orphan", None),
            ]
            conn.executemany(
                "INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows
            )
            conn.executemany(
                "INSERT INTO thread_spawn_edges VALUES (?, ?, 'open')",
                [(MAIN_ID, SUB1_ID), (SUB1_ID, GRAND_ID), (GONE_PARENT, ORPHAN_ID)],
            )
            conn.commit()

        with contextlib.closing(sqlite3.connect(self.codex_home / "sqlite" / "codex.db")) as conn:
            conn.execute("""
                CREATE TABLE local_thread_catalog (
                    host_id TEXT, thread_id TEXT, display_title TEXT, source_kind TEXT, model_provider TEXT
                )
            """)
            conn.execute(
                "INSERT INTO local_thread_catalog VALUES ('vscode:1', ?, 'Main task', 'vscode', 'custom')",
                (MAIN_ID,),
            )
            conn.commit()


class CodexSubagentsTests(_CodexSubagentsFixture):
    def test_discover_folds_subagents_keeps_fork_and_orphan(self):
        folded = {s.session_id: s for s in codex.discover()}
        self.assertEqual(set(folded), {MAIN_ID, FORK_ID, ORPHAN_ID})

        main = folded[MAIN_ID]
        self.assertFalse(main.is_subagent)
        self.assertEqual(main.subagent_count, 2)
        self.assertEqual(main.subagent_ids, sorted([SUB1_ID, GRAND_ID]))
        expected_total = (
            self.main_rollout.stat().st_size
            + self.sub1_rollout.stat().st_size
            + self.grand_rollout.stat().st_size
        )
        self.assertEqual(main.size_bytes, expected_total)

        # attached_thread / forked_from_id 保持为独立主会话
        self.assertFalse(folded[FORK_ID].is_subagent)
        self.assertIsNone(folded[FORK_ID].parent_id)

        # 父会话已消失的孤儿 subagent 默认可见且带标注
        orphan = folded[ORPHAN_ID]
        self.assertTrue(orphan.is_subagent)
        self.assertEqual(orphan.parent_id, GONE_PARENT)
        self.assertEqual(orphan.title, "Bohr · /root/orphan")

    def test_discover_include_subagents_expands_without_double_counting_size(self):
        expanded = {s.session_id: s for s in codex.discover(include_subagents=True)}
        self.assertEqual(set(expanded), {MAIN_ID, SUB1_ID, GRAND_ID, FORK_ID, ORPHAN_ID})
        self.assertEqual(expanded[MAIN_ID].size_bytes, self.main_rollout.stat().st_size)
        self.assertEqual(expanded[SUB1_ID].size_bytes, self.sub1_rollout.stat().st_size)
        self.assertTrue(expanded[SUB1_ID].is_subagent)
        self.assertEqual(expanded[SUB1_ID].parent_id, MAIN_ID)
        self.assertEqual(expanded[SUB1_ID].title, "Copernicus · /root/arch")
        self.assertEqual(expanded[SUB1_ID].head, "")  # AGENTS.md 注入头被跳过
        self.assertEqual(expanded[SUB1_ID].tail, "")  # 结尾预览同样跳过 AGENTS.md 注入头
        self.assertEqual(expanded[GRAND_ID].parent_id, SUB1_ID)

    def test_archived_parent_hides_unarchived_child_without_include_archived(self):
        with contextlib.closing(sqlite3.connect(self.codex_home / "state_5.sqlite")) as conn:
            conn.execute("UPDATE threads SET archived = 1 WHERE id = ?", (MAIN_ID,))
            conn.commit()
        expanded = {s.session_id: s for s in codex.discover(include_subagents=True, include_archived=False)}
        self.assertNotIn(MAIN_ID, expanded)
        self.assertNotIn(SUB1_ID, expanded)
        self.assertNotIn(GRAND_ID, expanded)
        expanded_all = {s.session_id: s for s in codex.discover(include_subagents=True, include_archived=True)}
        self.assertIn(SUB1_ID, expanded_all)
        self.assertTrue(expanded_all[SUB1_ID].archived)

    def test_purge_main_cascades_subagents_removes_workdir_and_keeps_fork(self):
        self.assertEqual(codex.expand_purge_ids([MAIN_ID]), {MAIN_ID: sorted([SUB1_ID, GRAND_ID])})
        notes = []
        # FORK_ID 保留且其 rollout 里记录 forked_from_id=MAIN_ID，因此返回 2 但不删 FORK_ID
        code = codex.purge([MAIN_ID], note=notes.append)
        self.assertEqual(code, 2)
        self.assertFalse(self.main_rollout.exists())
        self.assertFalse(self.sub1_rollout.exists())
        self.assertFalse(self.grand_rollout.exists())
        self.assertFalse(self.workdir.exists())  # 子线程一并清理后无项目工作目录得以回收
        self.assertTrue(self.fork_rollout.exists())
        self.assertTrue(self.orphan_rollout.exists())
        joined = "\n".join(notes)
        self.assertIn("including 2 subagent(s)", joined)
        self.assertIn("attached/forked thread", joined)
        self.assertNotIn("child thread", joined)

    def test_purge_single_subagent_keeps_parent_and_shared_workdir(self):
        notes = []
        code = codex.purge([SUB1_ID], note=notes.append)
        self.assertEqual(code, 0)
        self.assertTrue(self.main_rollout.exists())
        self.assertFalse(self.sub1_rollout.exists())
        self.assertFalse(self.grand_rollout.exists())  # SUB1 的子孙 GRAND 一并清理
        self.assertTrue(self.workdir.exists())  # 父会话仍在用目录，必须保留
        self.assertTrue((self.workdir / "outputs" / "report.md").is_file())

    def test_set_provider_updates_spawned_subagents_together(self):
        notes = []
        code = codex.set_provider([MAIN_ID], provider="openai", note=notes.append)
        self.assertEqual(code, 0)
        with contextlib.closing(sqlite3.connect(self.codex_home / "state_5.sqlite")) as conn:
            providers = dict(conn.execute("SELECT id, model_provider FROM threads").fetchall())
        self.assertEqual(providers[MAIN_ID], "openai")
        self.assertEqual(providers[SUB1_ID], "openai")
        self.assertEqual(providers[GRAND_ID], "openai")
        self.assertEqual(providers[FORK_ID], "custom")  # attached/forked 独立保留
        for rollout in (self.main_rollout, self.sub1_rollout, self.grand_rollout):
            head = json.loads(rollout.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(head["payload"]["model_provider"], "openai")

    def test_rollout_fallback_without_state_db_still_detects_and_cascades_subagents(self):
        (self.codex_home / "state_5.sqlite").unlink()
        folded = {s.session_id: s for s in codex.discover()}
        self.assertEqual(set(folded), {MAIN_ID, FORK_ID, ORPHAN_ID})
        self.assertEqual(folded[MAIN_ID].subagent_ids, sorted([SUB1_ID, GRAND_ID]))
        self.assertEqual(codex.expand_purge_ids([MAIN_ID]), {MAIN_ID: sorted([SUB1_ID, GRAND_ID])})


class AntigravitySubagentsTests(unittest.TestCase):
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
        for path in (*overrides.values(), *(r / "conversations" for r in (desktop, ide, self.cli))):
            path.mkdir(parents=True, exist_ok=True)

        self.main_db = agy_truth(self.cli, MAIN_ID)
        self.sub_db = agy_truth(self.cli, SUB1_ID)
        self.orphan_db = agy_truth(self.cli, ORPHAN_ID)
        self.arch_main_db = agy_truth(self.cli, OTHER_MAIN)
        self.arch_sub_db = agy_truth(self.cli, SUB2_ID)

        with contextlib.closing(sqlite3.connect(self.cli / "conversation_summaries.db")) as conn:
            conn.executescript("""
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT,
                    preview TEXT,
                    last_modified_time TEXT,
                    workspace_uris TEXT,
                    parent_conversation_id TEXT,
                    nesting_depth INTEGER
                );
            """)
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?)",
                [
                    (MAIN_ID, "Main AGY", "hi", "2026-12-30T10:00:00Z", '["file:///tmp/p"]', None, 0),
                    (SUB1_ID, "Sub AGY", "sub", "2026-12-30T09:50:00Z", "", MAIN_ID, 1),
                    (ORPHAN_ID, "Orphan AGY", "orp", "2026-12-30T09:40:00Z", '["file:///tmp/p"]', GONE_PARENT, 1),
                    (OTHER_MAIN, "Archived Main", "old", "2026-12-29T10:00:00Z", '["file:///tmp/p"]', None, 0),
                    (SUB2_ID, "Archived Sub", "oldsub", "2026-12-29T09:50:00Z", "", OTHER_MAIN, 1),
                ],
            )
            conn.commit()

        ann_dir = self.cli / "annotations"
        ann_dir.mkdir(parents=True, exist_ok=True)
        (ann_dir / f"{OTHER_MAIN}.pbtxt").write_text('title: "Archived Main"\narchived: true\n', encoding="utf-8")

    def test_discover_default_and_include_subagents(self):
        folded = {s.session_id: s for s in antigravity.discover()}
        self.assertEqual(set(folded), {MAIN_ID, ORPHAN_ID})
        self.assertEqual(folded[MAIN_ID].subagent_count, 1)
        self.assertEqual(folded[MAIN_ID].subagent_ids, [SUB1_ID])
        self.assertEqual(folded[MAIN_ID].size_bytes, self.main_db.stat().st_size + self.sub_db.stat().st_size)
        self.assertTrue(folded[ORPHAN_ID].is_subagent)
        self.assertEqual(folded[ORPHAN_ID].parent_id, GONE_PARENT)

        expanded = {s.session_id: s for s in antigravity.discover(include_subagents=True)}
        # 已归档主会话的 subagent 在未指定 include_archived 时不能泄漏出来
        self.assertEqual(set(expanded), {MAIN_ID, SUB1_ID, ORPHAN_ID})
        self.assertEqual(expanded[MAIN_ID].size_bytes, self.main_db.stat().st_size)
        self.assertEqual(expanded[SUB1_ID].size_bytes, self.sub_db.stat().st_size)
        self.assertTrue(expanded[SUB1_ID].is_subagent)
        self.assertEqual(expanded[SUB1_ID].parent_id, MAIN_ID)
        self.assertEqual(expanded[SUB1_ID].cwd, "/tmp/p")


class ClaudeSubagentsTests(SessionsFixture):
    def setUp(self):
        super().setUp()
        proj = self.claude_home / "projects" / "-tmp-proj"
        proj.mkdir(parents=True)
        self.main_jsonl = proj / f"{CLAUDE_MAIN}.jsonl"
        self.main_jsonl.write_text(
            "\n".join([
                json.dumps({"type": "custom-title", "customTitle": "账单汇总", "sessionId": CLAUDE_MAIN}),
                json.dumps({"type": "user", "cwd": "/tmp/proj", "message": {"role": "user", "content": "继续整理"}}),
            ]) + "\n",
            encoding="utf-8",
        )
        sub_dir = proj / CLAUDE_MAIN / "subagents"
        sub_dir.mkdir(parents=True)
        self.sub_a = sub_dir / "agent-a1.jsonl"
        self.sub_a.write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "子任务 A"}}) + "\n",
            encoding="utf-8",
        )
        self.sub_b = sub_dir / "agent-b2.jsonl"
        self.sub_b.write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "子任务 B"}}) + "\n",
            encoding="utf-8",
        )

    def test_discover_and_expand_purge_ids(self):
        folded = claude.discover()
        self.assertEqual(len(folded), 1)
        main = folded[0]
        self.assertEqual(main.title, "账单汇总")
        self.assertEqual(main.subagent_count, 2)
        self.assertEqual(main.subagent_ids, ["agent-a1", "agent-b2"])
        expected_total = self.main_jsonl.stat().st_size + self.sub_a.stat().st_size + self.sub_b.stat().st_size
        self.assertEqual(main.size_bytes, expected_total)
        self.assertEqual(claude.expand_purge_ids([CLAUDE_MAIN]), {CLAUDE_MAIN: ["agent-a1", "agent-b2"]})

        expanded = {s.session_id: s for s in claude.discover(include_subagents=True)}
        self.assertEqual(set(expanded), {CLAUDE_MAIN, "agent-a1", "agent-b2"})
        self.assertEqual(expanded[CLAUDE_MAIN].size_bytes, self.main_jsonl.stat().st_size)
        self.assertTrue(expanded["agent-a1"].is_subagent)
        self.assertEqual(expanded["agent-a1"].parent_id, CLAUDE_MAIN)
        self.assertEqual(expanded["agent-a1"].cwd, "/tmp/proj")

    def test_tail_custom_title_overrides_stale_head_title_and_ignores_symlinked_subagents(self):
        # 尾部追加的 /rename 标题应覆盖开头的旧标题
        with self.main_jsonl.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "custom-title", "customTitle": "最新账单汇总", "sessionId": CLAUDE_MAIN}) + "\n")
        # 指向外部的 subagents 符号链接必须忽略
        outside = self.claude_home.parent / "outside-subagents"
        outside.mkdir()
        (outside / "agent-evil.jsonl").write_text("{}\n", encoding="utf-8")
        sub_dir = self.main_jsonl.with_suffix("") / "subagents"
        for child in sub_dir.iterdir():
            child.unlink()
        sub_dir.rmdir()
        sub_dir.symlink_to(outside, target_is_directory=True)

        found = claude.discover(include_subagents=True)
        self.assertEqual([s.session_id for s in found], [CLAUDE_MAIN])
        self.assertEqual(found[0].title, "最新账单汇总")
        self.assertEqual(found[0].subagent_count, 0)

    def test_desktop_rewind_prior_sessions_fold_and_cascade_purge(self):
        proj = self.claude_home / "projects" / "-tmp-proj"
        prior1 = proj / f"{CLAUDE_PRIOR_1}.jsonl"
        prior1.write_text(
            json.dumps({"type": "user", "cwd": "/tmp/proj", "message": {"role": "user", "content": "第 1 版"}}) + "\n",
            encoding="utf-8",
        )
        prior1_sub_dir = proj / CLAUDE_PRIOR_1 / "subagents"
        prior1_sub_dir.mkdir(parents=True)
        prior1_sub = prior1_sub_dir / "agent-p1.jsonl"
        prior1_sub.write_text(
            json.dumps({"type": "user", "message": {"role": "user", "content": "旧版子任务"}}) + "\n",
            encoding="utf-8",
        )
        prior2 = proj / f"{CLAUDE_PRIOR_2}.jsonl"
        prior2.write_text(
            json.dumps({"type": "user", "cwd": "/tmp/proj", "message": {"role": "user", "content": "第 2 版"}}) + "\n",
            encoding="utf-8",
        )
        desk_dir = Path(os.environ["CLAUDE_DESKTOP_SESSIONS_DIR"]) / "org" / "ws"
        desk_dir.mkdir(parents=True)
        entry = desk_dir / "local_demo-desktop-id.json"
        entry.write_text(
            json.dumps({
                "sessionId": "local_demo-desktop-id",
                "cliSessionId": CLAUDE_MAIN,
                "title": "账单汇总",
                "priorCliSessionIds": [CLAUDE_PRIOR_1, CLAUDE_PRIOR_GONE],
                "rewindEdges": [
                    {"parent": CLAUDE_PRIOR_1, "child": CLAUDE_PRIOR_2},
                    {"parent": CLAUDE_PRIOR_2, "child": CLAUDE_MAIN},
                ],
            }),
            encoding="utf-8",
        )

        # 折叠到活跃主会话，合并体积与子代理，不包含已消失的 CLAUDE_PRIOR_GONE
        folded = claude.discover()
        self.assertEqual([s.session_id for s in folded], [CLAUDE_MAIN])
        main = folded[0]
        self.assertEqual(main.visibility, "desktop+local")
        self.assertEqual(main.prior_session_ids, [CLAUDE_PRIOR_1, CLAUDE_PRIOR_2])
        self.assertEqual(main.subagent_ids, ["agent-a1", "agent-b2", "agent-p1"])
        expected_size = (
            self.main_jsonl.stat().st_size + self.sub_a.stat().st_size + self.sub_b.stat().st_size
            + prior1.stat().st_size + prior1_sub.stat().st_size + prior2.stat().st_size
        )
        self.assertEqual(main.size_bytes, expected_size)
        self.assertEqual(claude.expand_prior_ids([CLAUDE_MAIN]), {CLAUDE_MAIN: [CLAUDE_PRIOR_1, CLAUDE_PRIOR_2]})

        # 若活跃主会话文件已丢失，历史快照不应被黑洞隐藏
        self.main_jsonl.rename(self.main_jsonl.with_suffix(".bak"))
        try:
            unfolded = {s.session_id for s in claude.discover()}
            self.assertEqual(unfolded, {CLAUDE_PRIOR_1, CLAUDE_PRIOR_2})
        finally:
            self.main_jsonl.with_suffix(".bak").rename(self.main_jsonl)

        # 删除主会话会连带清空所有历史快照与 Desktop 条目，退出码 0
        notes = []
        with patch.object(safety, "find_holders", return_value=[]), \
                patch.object(safety, "app_running", return_value=False):
            code = claude.purge([CLAUDE_MAIN], note=notes.append)
        self.assertEqual(code, 0)
        self.assertFalse(self.main_jsonl.exists())
        self.assertFalse(prior1.exists())
        self.assertFalse(prior2.exists())
        self.assertFalse((proj / CLAUDE_PRIOR_1).exists())
        self.assertFalse(entry.exists())
        self.assertIn("including 2 rewind history snapshot(s)", "\n".join(notes))


class SubagentCliUxTests(_CodexSubagentsFixture):
    def setUp(self):
        super().setUp()
        self.cli = _load_cli()
        self.parser = self.cli.build_parser()
        previous_error = session_cli._CLI_ERROR
        self.addCleanup(setattr, session_cli, "_CLI_ERROR", previous_error)
        self.mock_holders = patch.object(safety, "find_holders", return_value=[])
        self.mock_holders.start()
        self.addCleanup(self.mock_holders.stop)
        self.mock_app = patch.object(safety, "app_running", return_value=False)
        self.mock_app.start()
        self.addCleanup(self.mock_app.stop)

    def _run(self, *argv, isatty=False, answer=""):
        args = self.parser.parse_args(["session", *argv])
        output = io.StringIO()
        with patch.object(sys.stdin, "isatty", return_value=isatty), \
                patch("builtins.input", return_value=answer) as prompt, \
                contextlib.redirect_stdout(output):
            args.func(args)
        return output.getvalue(), prompt

    def test_list_default_include_subagents_and_json(self):
        out, _ = self._run("list", "--agent", "codex")
        self.assertIn("2 subagents", out)
        self.assertIn("已折叠 2 个 subagent，加 --include-subagents 展开", out)
        self.assertNotIn(SUB1_ID, out)
        self.assertIn(FORK_ID, out)
        self.assertIn(f"[subagent ← {GONE_PARENT[:8]}]", out)

        out_exp, _ = self._run("list", "--agent", "codex", "--include-subagents")
        self.assertIn("Copernicus · /root/arch", out_exp)
        self.assertIn("Zeno · /root/arch/detail", out_exp)
        self.assertIn("└─", out_exp)
        # 仅按 --agent 浏览时不盲目推按 Agent 批量全量删除（仅允许按 ID 预览删除模板）
        self.assertNotIn("session purge --agent", out_exp)

        # 实质性筛选后页脚建议的 purge 命令不得夹带 list 专用的 --include-subagents
        out_narrow, _ = self._run("list", "--agent", "codex", "--provider", "custom", "--include-subagents")
        purge_lines = [line for line in out_narrow.splitlines() if "session purge" in line]
        self.assertTrue(purge_lines)
        self.assertTrue(all("--include-subagents" not in line for line in purge_lines))

        out_lim, _ = self._run("list", "--agent", "codex", "--include-subagents", "--limit", "1")
        self.assertIn(MAIN_ID, out_lim)
        self.assertIn(SUB1_ID, out_lim)
        self.assertIn(GRAND_ID, out_lim)
        self.assertNotIn(FORK_ID, out_lim)

        out_json, _ = self._run("list", "--agent", "codex", "--json")
        data = {item["session_id"]: item for item in json.loads(out_json)}
        self.assertEqual(data[MAIN_ID]["subagent_count"], 2)
        self.assertEqual(data[MAIN_ID]["subagent_ids"], sorted([SUB1_ID, GRAND_ID]))
        self.assertFalse(data[MAIN_ID]["is_subagent"])
        self.assertTrue(data[ORPHAN_ID]["is_subagent"])
        self.assertEqual(data[ORPHAN_ID]["parent_id"], GONE_PARENT)

    def test_purge_dry_run_confirm_and_keep_subagent_guard(self):
        out, _ = self._run("purge", "--agent", "codex", "--dry-run")
        self.assertIn("would purge 3 session(s) (+ 2 subagent(s))", out)
        self.assertIn(f"└─ subagent: {SUB1_ID}", out)
        self.assertIn(f"└─ subagent: {GRAND_ID}", out)

        with self.assertRaisesRegex(self.cli.CliError, r"\(\+ 2 subagent\(s\)\)"):
            self._run("purge", "--agent", "codex", isatty=False)

        out_abort, prompt = self._run("purge", "--agent", "codex", isatty=True, answer="n")
        self.assertIn("aborted", out_abort)
        self.assertIn("含 2 个关联 subagent", prompt.call_args.args[0])

        # --keep 主会话会连带保护它的 subagent
        out_keep_main, _ = self._run("purge", "--agent", "codex", "--keep", MAIN_ID, "--dry-run")
        self.assertNotIn(MAIN_ID, out_keep_main)
        self.assertNotIn(SUB1_ID, out_keep_main)
        self.assertNotIn(GRAND_ID, out_keep_main)
        self.assertIn(FORK_ID, out_keep_main)

        # --keep 传子会话 ID 时明确报错并指向主会话
        with self.assertRaisesRegex(self.cli.CliError, f"subagent of {MAIN_ID}"):
            self._run("purge", "--agent", "codex", "--keep", SUB1_ID, "--dry-run")

    def test_claude_purge_dry_run_lists_subagents(self):
        proj = self.claude_home / "projects" / "-tmp-proj"
        sub_dir = proj / CLAUDE_MAIN / "subagents"
        sub_dir.mkdir(parents=True)
        (proj / f"{CLAUDE_MAIN}.jsonl").write_text(
            json.dumps({"type": "user", "cwd": "/tmp/proj", "message": {"role": "user", "content": "hi"}}) + "\n",
            encoding="utf-8",
        )
        (proj / f"{CLAUDE_PRIOR_1}.jsonl").write_text(
            json.dumps({"type": "user", "cwd": "/tmp/proj", "message": {"role": "user", "content": "v0"}}) + "\n",
            encoding="utf-8",
        )
        (sub_dir / "agent-x1.jsonl").write_text("{}\n", encoding="utf-8")
        desk_dir = Path(os.environ["CLAUDE_DESKTOP_SESSIONS_DIR"]) / "org" / "ws"
        desk_dir.mkdir(parents=True)
        (desk_dir / "local_c1.json").write_text(
            json.dumps({
                "sessionId": "local_c1",
                "cliSessionId": CLAUDE_MAIN,
                "title": "账单汇总",
                "priorCliSessionIds": [CLAUDE_PRIOR_1],
            }),
            encoding="utf-8",
        )

        # local-only 筛选不会误选桌面活跃会话的历史快照
        out_local, _ = self._run("list", "--agent", "claude", "--visibility", "local-only")
        self.assertIn("no sessions found", out_local)

        out_list, _ = self._run("list", "--agent", "claude", "--verbose")
        self.assertIn("1 个历史快照", out_list)
        self.assertIn(f"历史快照  {CLAUDE_PRIOR_1}", out_list)

        out_dry, _ = self._run("purge", "--agent", "claude", "--dry-run")
        self.assertIn("would purge 1 session(s) (+ 1 subagent(s), 1 history snapshot(s))", out_dry)
        self.assertIn(f"└─ history: {CLAUDE_PRIOR_1}", out_dry)
        self.assertIn("└─ subagent: agent-x1", out_dry)

        with self.assertRaisesRegex(self.cli.CliError, f"rewind history snapshot of {CLAUDE_MAIN}"):
            self._run("purge", "--agent", "claude", "--keep", CLAUDE_PRIOR_1, "--dry-run")

        out_abort, prompt = self._run("purge", "--agent", "claude", isatty=True, answer="n")
        self.assertIn("aborted", out_abort)
        self.assertIn("1 个关联 subagent、1 个历史快照", prompt.call_args.args[0])

    def test_render_and_limit_handle_cycles_and_duplicate_ids_safely(self):
        a = SessionInfo("codex", MAIN_ID, 20, title="A", cwd="/tmp/p", is_subagent=True, parent_id=SUB1_ID)
        b = SessionInfo("codex", SUB1_ID, 10, title="B", cwd="/tmp/p", is_subagent=True, parent_id=MAIN_ID)
        text = render.render_text([a, b], color=False, width=80, include_subagents=True)
        self.assertIn(MAIN_ID, text)
        self.assertIn(SUB1_ID, text)

        filtered = session_cli._filter_sessions([a, b], limit=1)
        self.assertEqual({s.session_id for s in filtered}, {MAIN_ID, SUB1_ID})

        # 同 UUID 多份转录时，limit=1 不重复占用多个名额
        dup1 = SessionInfo("claude", CLAUDE_MAIN, 30, title="P1", cwd="/tmp/p1")
        dup2 = SessionInfo("claude", CLAUDE_MAIN, 20, title="P2", cwd="/tmp/p2")
        sub = SessionInfo("claude", "agent-1", 25, title="Sub", cwd="/tmp/p1", is_subagent=True, parent_id=CLAUDE_MAIN)
        other = SessionInfo("claude", OTHER_MAIN, 10, title="Other", cwd="/tmp/p3")
        kept = session_cli._filter_sessions([dup1, dup2, sub, other], limit=2)
        self.assertIn(OTHER_MAIN, {s.session_id for s in kept})


if __name__ == "__main__":
    unittest.main()
