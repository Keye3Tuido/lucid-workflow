import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "lucid-workflow" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from coordination.core import UNKNOWN_KNOWLEDGE_BASELINE, CoordinationError, Coordinator, LeaseLost


class FakeClock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class CoordinationExperiments(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.project_root = self.base / "project"
        self.project_root.mkdir()
        self.database = self.base / "state" / "coordination.sqlite"
        self.clock = FakeClock()
        self.coordinator = Coordinator(self.database, lease_seconds=30, clock=self.clock)
        self.project = "project"
        self.agents = [("A", "session-a"), ("B", "session-b"), ("C", "session-c")]

    def tearDown(self):
        self.temporary.cleanup()

    def test_default_lease_survives_long_checks_and_still_expires(self):
        self.coordinator = Coordinator(self.database, clock=self.clock)
        task = self.add_task("long build")
        self.assertEqual(self.claim(0), task)
        self.clock.advance(237)
        self.coordinator.heartbeat(self.project, "A", task, "session-a")
        self.clock.advance(299)
        self.assertIsNone(self.claim(1))
        self.clock.advance(2)
        self.assertEqual(self.claim(1), task)
        with self.assertRaises(LeaseLost):
            self.complete(0, task)

    def task(self, task_id):
        return next(item for item in self.coordinator.tasks(self.project) if item["id"] == task_id)

    def claim(self, agent_index, task_id=None):
        agent, session = self.agents[agent_index]
        if task_id is not None:
            return self.coordinator.claim(self.project, task_id, agent, session)
        return self.coordinator.claim_next(self.project, agent, session)

    def complete(self, agent_index, task_id):
        agent, session = self.agents[agent_index]
        self.coordinator.complete(self.project, agent, task_id, "模拟验证通过", session)

    def add_task(self, title, dependencies=None, write_scope=""):
        return self.coordinator.add_task(
            self.project,
            title,
            acceptance_criteria=["模拟验收条件"],
            dependencies=dependencies,
            write_scope=write_scope,
        )

    def test_task_metadata_blocking_and_id_monotonicity(self):
        first = self.add_task("完整任务字段")
        self.assertEqual(self.task(first)["acceptance_criteria"], ["模拟验收条件"])
        self.assertIsNotNone(self.task(first)["created_at"])
        self.assertEqual(self.claim(0), first)
        self.assertIsNotNone(self.task(first)["started_at"])
        self.coordinator.set_blocked(self.project, first, "等待外部事实")
        self.assertEqual(self.task(first)["blocked_reason"], "等待外部事实")
        self.coordinator.set_blocked(self.project, first, None)
        self.assertIsNone(self.task(first)["blocked_reason"])
        self.complete(0, first)
        self.assertIsNotNone(self.task(first)["completed_at"])
        self.coordinator.accept(self.project, [first], "用户明确肯定成果")
        accepted = self.task(first)
        self.assertEqual(accepted["status"], "accepted")
        self.assertIsNotNone(accepted["accepted_at"])
        accepted_event = next(
            event for event in self.coordinator.events(self.project) if event["action"] == "accepted"
        )
        self.assertIsNone(accepted_event["detail"])
        self.assertEqual(self.coordinator.clean_accepted(self.project), [first])
        second = self.add_task("下一编号")
        self.assertEqual(second, "TASK-002")
        with self.assertRaises(CoordinationError):
            self.coordinator.add_task(self.project, "缺少验收条件", [])

    def test_three_agents_race_for_one_task(self):
        task_id = self.add_task("唯一任务")
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(self.claim, range(3)))
        self.assertEqual([value for value in results if value], [task_id])
        task = self.task(task_id)
        self.assertEqual(task["status"], "working")
        self.assertIn(task["executor"], {"A", "B", "C"})
        claims = [event for event in self.coordinator.events(self.project) if event["action"] == "claimed"]
        self.assertEqual(len(claims), 1)

    def test_claim_by_id_skips_earlier_tasks_and_keeps_one_active_task_per_agent(self):
        first = self.add_task("排在前面")
        target = self.add_task("指定任务")

        self.assertIsNone(self.claim(0, "TASK-999"))
        self.assertIsNone(self.coordinator.claim("other-project", target, "A", "session-a"))
        self.assertEqual(self.claim(0, target), target)
        self.assertEqual(self.task(first)["status"], "todo")
        self.assertEqual(self.task(target)["session_id"], "session-a")
        lease = self.task(target)["lease_until"]
        self.clock.advance(1)
        self.assertEqual(self.claim(0, target), target)
        self.assertEqual(self.task(target)["lease_until"], lease)
        self.assertIsNone(self.claim(0, first))
        self.assertEqual(self.claim(0), target)
        self.assertEqual(self.claim(1), first)
        self.complete(0, target)
        self.assertIsNone(self.claim(2, target))
        self.coordinator.accept(self.project, [target], "用户已验收")
        self.assertIsNone(self.claim(2, target))
        claims = [event["task_id"] for event in self.coordinator.events(self.project) if event["action"] == "claimed"]
        self.assertEqual(claims, [target, first])

    def test_claim_by_id_respects_dependencies_and_write_scope(self):
        prerequisite = self.add_task("前置任务")
        conflicting = self.add_task("同范围任务", write_scope="shared")
        target = self.add_task("指定任务", dependencies=[prerequisite], write_scope="shared")

        self.assertIsNone(self.claim(0, target))
        self.assertEqual(self.claim(1, prerequisite), prerequisite)
        self.assertEqual(self.claim(2, conflicting), conflicting)
        self.complete(1, prerequisite)
        self.assertIsNone(self.claim(0, target))
        self.complete(2, conflicting)
        self.assertEqual(self.claim(0, target), target)

    def test_claim_by_id_and_claim_next_race_for_one_task(self):
        target = self.add_task("唯一任务")
        with ThreadPoolExecutor(max_workers=3) as pool:
            attempts = [pool.submit(self.claim, index, task_id) for index, task_id in enumerate((target, target, None))]
            results = [attempt.result() for attempt in attempts]
        self.assertEqual([value for value in results if value], [target])
        self.assertEqual(self.task(target)["executor"], self.agents[results.index(target)][0])
        claims = [event for event in self.coordinator.events(self.project) if event["action"] == "claimed"]
        self.assertEqual(len(claims), 1)

    def test_claim_by_id_takes_over_only_the_requested_expired_task(self):
        first = self.add_task("其他过期任务", write_scope="shared")
        target = self.add_task("指定的过期任务")
        self.assertEqual(self.claim(0, first), first)
        self.assertEqual(self.claim(1, target), target)
        self.assertIsNone(self.claim(2, target))

        self.clock.advance(30)
        self.assertEqual(self.claim(2, target), target)
        with self.assertRaises(LeaseLost):
            self.complete(1, target)
        self.assertEqual(self.task(target)["executor"], "C")
        self.assertEqual(self.task(first)["executor"], "A")
        expired = [event["task_id"] for event in self.coordinator.events(self.project) if event["action"] == "lease_expired"]
        self.assertEqual(expired, [target])
        self.assertEqual(self.claim(0), first)

    def test_three_agents_respect_scope_and_unlock_dependency(self):
        first = self.add_task("支付恢复", write_scope="payment")
        second = self.add_task("支付退款", write_scope="payment")
        third = self.add_task("文档", write_scope="docs")
        dependent = self.add_task(
            "汇总报告", dependencies=[first, third], write_scope="reports"
        )
        self.assertEqual(self.claim(0), first)
        self.assertEqual(self.claim(1), third)
        self.assertIsNone(self.claim(2))
        self.complete(0, first)
        self.assertEqual(self.claim(2), second)
        self.assertIsNone(self.claim(0))
        self.complete(1, third)
        self.assertEqual(self.claim(0), dependent)
        self.complete(2, second)
        self.complete(0, dependent)
        self.assertTrue(all(task["status"] == "done" for task in self.coordinator.tasks(self.project)))

    def test_three_agents_race_for_unlocked_dependency(self):
        roots = [self.add_task(f"前置 {index}") for index in range(3)]
        dependent = self.add_task("汇合任务", dependencies=roots)
        with ThreadPoolExecutor(max_workers=3) as pool:
            claimed = list(pool.map(self.claim, range(3)))
        self.assertCountEqual(claimed, roots)
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(self.complete, index, task_id) for index, task_id in enumerate(claimed)]
            for future in futures:
                future.result()
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(self.claim, range(3)))
        self.assertEqual([value for value in results if value], [dependent])

    def test_lease_heartbeat_takeover_and_stale_writer_rejected(self):
        task_id = self.add_task("可恢复任务")
        self.assertEqual(self.claim(0), task_id)
        self.clock.advance(10)
        self.coordinator.heartbeat(self.project, "A", task_id, "session-a")
        self.clock.advance(20)
        self.assertIsNone(self.claim(1))
        self.clock.advance(11)
        self.assertEqual(self.claim(1), task_id)
        with self.assertRaises(LeaseLost):
            self.coordinator.complete(self.project, "A", task_id, "过期写入", "session-a")
        with self.assertRaises(LeaseLost):
            self.coordinator.heartbeat(self.project, "A", task_id, "session-a")
        self.complete(1, task_id)
        task = self.task(task_id)
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["executor"], "B")
        expired = [event for event in self.coordinator.events(self.project) if event["action"] == "lease_expired"]
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0]["agent"], "A")

    def test_questions_with_identical_text_are_separate_by_session(self):
        first = self.coordinator.ask_question(self.project, "session-a", "采用哪种存储？")
        second = self.coordinator.ask_question(self.project, "session-b", "采用哪种存储？")
        self.assertNotEqual(first, second)
        self.assertEqual(self.coordinator.ask_question(self.project, "session-a", "采用哪种存储？"), first)
        with self.assertRaises(CoordinationError):
            self.coordinator.answer_question(self.project, first, "项目外 SQLite", "session-b")
        self.coordinator.answer_question(self.project, first, "项目外 SQLite", "session-a")
        self.assertEqual(self.coordinator.questions(self.project, "session-a")[0]["answer"], "项目外 SQLite")
        self.assertIsNone(self.coordinator.questions(self.project, "session-b")[0]["answer"])
        self.assertEqual(self.coordinator.questions(self.project, "session-c"), [])

    def test_existing_question_database_preserves_answers_for_source_lookup(self):
        legacy = self.base / "legacy.sqlite"
        connection = sqlite3.connect(legacy)
        try:
            connection.executescript("""
                CREATE TABLE questions (
                    project TEXT NOT NULL, id TEXT NOT NULL, session_id TEXT NOT NULL,
                    scope TEXT NOT NULL, question TEXT NOT NULL, status TEXT NOT NULL, answer TEXT,
                    PRIMARY KEY (project, id)
                );
                INSERT INTO questions VALUES (
                    'project', 'Q-001', 'session-a', 'project', '是否共享？', 'answered', '共享'
                );
            """)
        finally:
            connection.close()

        for _ in range(2):
            upgraded = Coordinator(legacy)
            self.assertEqual(upgraded.questions(self.project, "session-b"), [])
            question = upgraded.source_question(self.project, "session-a", "Q-001")
            self.assertEqual(question["kind"], "context")
            self.assertEqual(question["answer"], "共享")
            with self.assertRaises(CoordinationError):
                upgraded.apply_question(self.project, "session-b", question["id"])

    def test_knowledge_queues_do_not_mix_legacy_and_canonical_keys(self):
        raw = self.base / "alias"
        try:
            raw.symlink_to(self.project_root, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        raw_key = str(raw)
        state_a = '{"entries":{},"paths":{},"incomplete":false}'
        with sqlite3.connect(self.database) as connection:
            connection.execute("INSERT INTO counters(project, kind, next_number) VALUES (?, 'tasks', 1)", (raw_key,))
        self.coordinator.add_task(raw_key, "旧键任务", ["验证"])
        self.coordinator.add_task(str(self.project_root), "规范任务", ["验证"], agent="A", session_id="session-a",
                                  knowledge_state=state_a)
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                """UPDATE tasks SET status='working', executor='B', session_id='session-b', lease_until=99,
                   knowledge_state=? WHERE project=?""", (state_a, raw_key),
            )
        baseline = self.coordinator.knowledge_baseline(str(self.project_root), "TASK-001", "session-a", "A")
        self.assertEqual(baseline["title"], "规范任务")
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "UPDATE tasks SET status='done', session_id='session-a', knowledge_state=? WHERE project=?",
                ('{"one": 1}', str(self.project_root.resolve())))
            connection.execute(
                """UPDATE tasks SET status='done', session_id='session-a', knowledge_state=?
                   WHERE project=? AND id='TASK-001'""",
                ('{"two": 2}', raw_key))
            connection.execute(
                """INSERT INTO tasks(project, id, title, status, write_scope, acceptance_criteria,
                   created_at, updated_at, knowledge_state, session_id)
                   VALUES (?, 'TASK-002', '旧键独有', 'done', '', '[]', 'now', 'now', '{"three": 3}', 'session-a')""",
                (raw_key,))
        self.assertEqual(self.coordinator.pending_knowledge(str(self.project_root), "session-a", []),
                         {"TASK-001": {"one": 1}, "TASK-002": {"three": 3}})
        with self.coordinator.knowledge_review(str(self.project_root),
                                               {"TASK-001": "resolved", "TASK-002": "resolved"}):
            pass
        with sqlite3.connect(self.database) as connection:
            rows = dict(connection.execute(
                "SELECT project || ':' || id, knowledge_state FROM tasks ORDER BY project, id").fetchall())
        self.assertIsNone(rows[str(self.project_root.resolve()) + ":TASK-001"])
        self.assertEqual(rows[raw_key + ":TASK-001"], '{"two": 2}')
        self.assertIsNone(rows[raw_key + ":TASK-002"])

    def test_acceptance_requires_knowledge_review_resolution(self):
        self.coordinator.add_task(self.project, "任务", ["验证"], agent="A", session_id="session-a",
                                  knowledge_state='{"entries":{},"paths":{},"incomplete":false}')
        claim = self.coordinator.claim_token(self.project, "TASK-001", "session-a")
        self.coordinator.complete(self.project, "A", "TASK-001", "验证", "session-a",
                                  knowledge_state='{"adr": "rev"}', claim=claim)
        with self.assertRaises(CoordinationError) as caught:
            with self.coordinator.acceptance(self.project, ["TASK-001"], "证据"):
                pass
        self.assertIn("knowledge_review_required", str(caught.exception))
        self.assertIn("tasks.accept", str(caught.exception))

    def test_claimed_edit_validates_stored_knowledge_state(self):
        entry_id = "spec-0123456789abcdef"
        state = '{"entries":{"spec-0123456789abcdef":["rev","t",[]]},"paths":{},"incomplete":false}'
        self.coordinator.add_task(self.project, "任务", ["验证"], agent="A", session_id="session-a",
                                  knowledge_state=state)
        claim = self.coordinator.claim_token(self.project, "TASK-001", "session-a")
        self.assertTrue(claim)
        with self.coordinator.claimed_edit(self.project, "TASK-001", "session-a", "A", entry_id, "rev", claim):
            pass
        with self.assertRaises(LeaseLost) as caught:
            with self.coordinator.claimed_edit(self.project, "TASK-001", "session-a", "A", entry_id, "other", claim):
                pass
        self.assertIn("revision_required", str(caught.exception))
        with self.assertRaises(LeaseLost) as caught:
            with self.coordinator.claimed_edit(self.project, "TASK-001", "session-a", "A", entry_id, "rev", "old"):
                pass
        self.assertIn("revision_required", str(caught.exception))
        for corrupt in ("not json", '"null"', "[]", "{}", '{"entries": []}', '{"entries": "x", "paths": {}}'):
            with sqlite3.connect(self.database) as connection:
                connection.execute("UPDATE tasks SET knowledge_state=? WHERE id='TASK-001'", (corrupt,))
            with self.subTest(state=corrupt):
                with self.assertRaises(LeaseLost) as caught:
                    with self.coordinator.claimed_edit(self.project, "TASK-001", "session-a", "A",
                                                       entry_id, "rev", claim):
                        pass
                self.assertIn("state_invalid", str(caught.exception))
        for corrupt_entry in (
                '{"entries":{"spec-0123456789abcdef":"garbage"},"paths":{},"incomplete":false}',
                '{"entries":{"spec-0123456789abcdef":null},"paths":{},"incomplete":false}',
                '{"entries":{"spec-0123456789abcdef":["rev"]},"paths":{},"incomplete":false}',
                '{"entries":{"spec-0123456789abcdef":["rev","t",[5]]},"paths":{},"incomplete":false}'):
            with sqlite3.connect(self.database) as connection:
                connection.execute("UPDATE tasks SET knowledge_state=? WHERE id='TASK-001'", (corrupt_entry,))
            with self.subTest(state=corrupt_entry):
                with self.assertRaises(LeaseLost) as caught:
                    with self.coordinator.claimed_edit(self.project, "TASK-001", "session-a", "A",
                                                       entry_id, "rev", claim):
                        pass
                self.assertIn("state_invalid", str(caught.exception))
        # A task without a baseline (NULL state) may still edit entries created after its claim.
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE tasks SET knowledge_state=NULL WHERE id='TASK-001'")
        with self.coordinator.claimed_edit(self.project, "TASK-001", "session-a", "A", entry_id, "rev", claim):
            pass

    def test_claimed_edit_rejects_malformed_entry_id(self):
        state = '{"entries":{},"paths":{},"incomplete":false}'
        self.coordinator.add_task(self.project, "任务", ["验证"], agent="A", session_id="session-a",
                                  knowledge_state=state)
        claim = self.coordinator.claim_token(self.project, "TASK-001", "session-a")
        for entry_id in ('a"b', "a\\b", "a\x00b"):
            with self.subTest(entry_id=entry_id):
                with self.assertRaises(CoordinationError) as caught:
                    with self.coordinator.claimed_edit(self.project, "TASK-001", "session-a", "A",
                                                       entry_id, "rev", claim):
                        pass
                self.assertIn("无效的知识 ID", str(caught.exception))

    def test_resolved_task_exists_follows_bind_project_relocation(self):
        try:
            alias = self.base / "alias-link"
            alias.symlink_to(self.project_root, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        root = str(self.project_root.resolve())
        legacy = str(alias)
        with sqlite3.connect(self.database) as connection:
            connection.execute("INSERT INTO counters(project, kind, next_number) VALUES (?, 'tasks', 1)", (legacy,))
        task = self.coordinator.add_task(legacy, "任务", ["验证"], agent="A", session_id="session-a")
        claim = self.coordinator.claim_token(legacy, task, "session-a")
        self.coordinator.complete(legacy, "A", task, "验证", "session-a", knowledge_state='{"adr": "rev"}',
                                  claim=claim)
        with self.coordinator.knowledge_review(root, {task: "updated"}):
            pass
        self.assertTrue(self.coordinator.resolved_task_exists(root, task, "session-a", []))
        new_id = self.coordinator.bind_project(root, [legacy])[legacy][task]
        self.assertNotEqual(new_id, task)
        self.assertTrue(self.coordinator.resolved_task_exists(root, new_id, "session-a", []))
        self.assertTrue(self.coordinator.resolved_task_exists(root, task, "session-a", []))
        with self.coordinator.acceptance(root, [new_id], "证据", cleanup=True):
            pass
        self.assertTrue(self.coordinator.resolved_task_exists(root, new_id, "session-a", []))
        self.assertTrue(self.coordinator.resolved_task_exists(root, task, "session-a", []))

    def test_resolved_task_exists_after_alias_cleanup_before_bind_project(self):
        try:
            alias = self.base / "alias-link"
            alias.symlink_to(self.project_root, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        root = str(self.project_root.resolve())
        legacy = str(alias)
        with sqlite3.connect(self.database) as connection:
            connection.execute("INSERT INTO counters(project, kind, next_number) VALUES (?, 'tasks', 1)", (legacy,))
        task = self.coordinator.add_task(legacy, "任务", ["验证"], agent="A", session_id="session-a")
        claim = self.coordinator.claim_token(legacy, task, "session-a")
        self.coordinator.complete(legacy, "A", task, "验证", "session-a", knowledge_state='{"adr": "rev"}',
                                  claim=claim)
        with self.coordinator.knowledge_review(legacy, {task: "updated"}):
            pass
        with self.coordinator.acceptance(legacy, [task], "证据", cleanup=True):
            pass
        self.coordinator.bind_project(root, [legacy])
        self.assertTrue(self.coordinator.resolved_task_exists(root, task, "session-a", []))
        self.assertTrue(self.coordinator.resolved_task_exists(legacy, task, "session-a", []))

    def test_resolved_task_exists_follows_relative_alias_binding(self):
        root = str(self.project_root.resolve())
        task = self.coordinator.add_task("project", "任务", ["验证"], agent="A", session_id="session-a")
        claim = self.coordinator.claim_token("project", task, "session-a")
        self.coordinator.complete("project", "A", task, "验证", "session-a", knowledge_state='{"adr": "rev"}',
                                  claim=claim)
        with self.coordinator.knowledge_review("project", {task: "updated"}):
            pass
        new_id = self.coordinator.bind_project(root, ["project"])["project"][task]
        self.assertNotEqual(new_id, task)
        self.assertTrue(self.coordinator.resolved_task_exists(root, new_id, "session-a", []))

    def test_ambiguous_legacy_task_id_is_not_resolved_across_queues(self):
        for name in ("la", "lb"):
            try:
                (self.base / name).symlink_to(self.project_root, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks unavailable")
        la, lb = str(self.base / "la"), str(self.base / "lb")
        with sqlite3.connect(self.database) as connection:
            for key in (la, lb):
                connection.execute("INSERT INTO counters(project, kind, next_number) VALUES (?, 'tasks', 1)", (key,))
        base = '{"entries":{},"paths":{},"incomplete":false}'
        self.coordinator.add_task(la, "甲", ["验证"], agent="A", session_id="session-a", knowledge_state=base)
        self.coordinator.add_task(lb, "乙", ["验证"], agent="B", session_id="session-b", knowledge_state=base)
        claim_la = self.coordinator.claim_token(la, "TASK-001", "session-a")
        claim_lb = self.coordinator.claim_token(lb, "TASK-001", "session-b")
        self.coordinator.complete(la, "A", "TASK-001", "验证", "session-a",
                                  knowledge_state='{"adr": "la"}', claim=claim_la)
        self.coordinator.complete(lb, "B", "TASK-001", "验证", "session-b",
                                  knowledge_state='{"adr": "lb"}', claim=claim_lb)
        root = str(self.project_root)
        self.assertEqual(self.coordinator.pending_knowledge(root, "session-a", []), {"TASK-001": {"adr": "la"}})
        self.assertEqual(self.coordinator.pending_knowledge(root, "session-b", []), {"TASK-001": {"adr": "lb"}})
        with self.assertRaises(CoordinationError) as caught:
            self.coordinator.pending_knowledge(root, "session-a", ["TASK-001"])
        self.assertIn("task_id_ambiguous", str(caught.exception))
        with self.assertRaises(CoordinationError) as caught:
            with self.coordinator.knowledge_review(root, {"TASK-001": "updated"}):
                pass
        self.assertIn("task_id_ambiguous", str(caught.exception))
        with self.coordinator.knowledge_review(root, {"TASK-001": "updated"}, "session-a"):
            pass
        self.assertEqual(self.coordinator.pending_knowledge(root, "session-a", []), {})
        self.assertEqual(self.coordinator.pending_knowledge(root, "session-b", []), {"TASK-001": {"adr": "lb"}})
        with self.coordinator.knowledge_review(root, {"TASK-001": "updated"}):
            pass
        self.assertEqual(self.coordinator.pending_knowledge(root, "session-b", []), {})

    def test_relocated_task_does_not_mark_unrelated_primary_task_resolved(self):
        try:
            alias = self.base / "alias-link"
            alias.symlink_to(self.project_root, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        root = str(self.project_root.resolve())
        legacy = str(alias)
        base = '{"entries":{},"paths":{},"incomplete":false}'
        self.coordinator.add_task(root, "规范任务", ["验证"], agent="A", session_id="session-a", knowledge_state=base)
        claim = self.coordinator.claim_token(root, "TASK-001", "session-a")
        self.coordinator.complete(root, "A", "TASK-001", "验证", "session-a",
                                  knowledge_state='{"adr": "canon"}', claim=claim)
        with sqlite3.connect(self.database) as connection:
            connection.execute("INSERT INTO counters(project, kind, next_number) VALUES (?, 'tasks', 1)", (legacy,))
        old = self.coordinator.add_task(legacy, "旧任务", ["验证"], agent="B", session_id="session-b",
                                        knowledge_state=base)
        old_claim = self.coordinator.claim_token(legacy, old, "session-b")
        self.coordinator.complete(legacy, "B", old, "验证", "session-b",
                                  knowledge_state='{"adr": "legacy"}', claim=old_claim)
        with self.coordinator.knowledge_review(legacy, {old: "updated"}):
            pass
        new_id = self.coordinator.bind_project(root, [legacy])[legacy][old]
        self.assertFalse(self.coordinator.resolved_task_exists(root, "TASK-001", "session-a", []))
        self.assertTrue(self.coordinator.resolved_task_exists(root, new_id, "session-b", []))
        # The old ID now names the canonical task and must not inherit the legacy review.
        self.assertFalse(self.coordinator.resolved_task_exists(root, old, "session-b", []))

    def test_ambiguous_relocated_old_id_is_not_resolved(self):
        for name in ("la", "lb"):
            try:
                (self.base / name).symlink_to(self.project_root, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks unavailable")
        root = str(self.project_root.resolve())
        la, lb = str(self.base / "la"), str(self.base / "lb")
        with sqlite3.connect(self.database) as connection:
            for key in (la, lb):
                connection.execute("INSERT INTO counters(project, kind, next_number) VALUES (?, 'tasks', 1)", (key,))
        base = '{"entries":{},"paths":{},"incomplete":false}'
        self.coordinator.add_task(la, "甲", ["验证"], agent="A", session_id="session-a", knowledge_state=base)
        self.coordinator.add_task(lb, "乙", ["验证"], agent="B", session_id="session-b", knowledge_state=base)
        claim_a = self.coordinator.claim_token(la, "TASK-001", "session-a")
        claim_b = self.coordinator.claim_token(lb, "TASK-001", "session-b")
        self.coordinator.complete(la, "A", "TASK-001", "验证", "session-a",
                                  knowledge_state='{"adr": "la"}', claim=claim_a)
        self.coordinator.complete(lb, "B", "TASK-001", "验证", "session-b",
                                  knowledge_state='{"adr": "lb"}', claim=claim_b)
        with self.coordinator.knowledge_review(la, {"TASK-001": "updated"}):
            pass
        with self.coordinator.knowledge_review(lb, {"TASK-001": "updated"}):
            pass
        relocations = self.coordinator.bind_project(root, [la, lb])
        self.assertFalse(self.coordinator.resolved_task_exists(root, "TASK-001", "session-a", []))
        self.assertTrue(self.coordinator.resolved_task_exists(root, relocations[la]["TASK-001"], "session-a", []))
        self.assertTrue(self.coordinator.resolved_task_exists(root, relocations[lb]["TASK-001"], "session-b", []))

    def test_store_deferred_knowledge_narrows_by_session_and_rejects_ambiguity(self):
        for name in ("la", "lb"):
            try:
                (self.base / name).symlink_to(self.project_root, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks unavailable")
        la, lb = str(self.base / "la"), str(self.base / "lb")
        with sqlite3.connect(self.database) as connection:
            for key in (la, lb):
                connection.execute("INSERT INTO counters(project, kind, next_number) VALUES (?, 'tasks', 1)", (key,))
        base = '{"entries":{},"paths":{},"incomplete":false}'
        self.coordinator.add_task(la, "甲", ["验证"], agent="A", session_id="session-a", knowledge_state=base)
        self.coordinator.add_task(lb, "乙", ["验证"], agent="B", session_id="session-b", knowledge_state=base)
        claim_a = self.coordinator.claim_token(la, "TASK-001", "session-a")
        claim_b = self.coordinator.claim_token(lb, "TASK-001", "session-b")
        self.coordinator.complete(la, "A", "TASK-001", "验证", "session-a",
                                  knowledge_state='{"deferred": "la"}', claim=claim_a)
        self.coordinator.complete(lb, "B", "TASK-001", "验证", "session-b",
                                  knowledge_state='{"deferred": "lb"}', claim=claim_b)
        root = str(self.project_root)
        with self.assertRaises(CoordinationError) as caught:
            self.coordinator.store_deferred_knowledge(root, "TASK-001", '{"deferred": "x"}')
        self.assertIn("task_id_ambiguous", str(caught.exception))
        self.coordinator.store_deferred_knowledge(root, "TASK-001", '{"deferred": "new-a"}', "session-a")
        with sqlite3.connect(self.database) as connection:
            rows = dict(connection.execute(
                "SELECT project, knowledge_state FROM tasks WHERE id='TASK-001'").fetchall())
        self.assertEqual(rows[la], '{"deferred": "new-a"}')
        self.assertEqual(rows[lb], '{"deferred": "lb"}')
        self.coordinator.store_deferred_knowledge(root, "TASK-001", '{"deferred": "new-b"}', "session-b")
        with sqlite3.connect(self.database) as connection:
            rows = dict(connection.execute(
                "SELECT project, knowledge_state FROM tasks WHERE id='TASK-001'").fetchall())
        self.assertEqual(rows[lb], '{"deferred": "new-b"}')

    def test_relocated_new_id_colliding_with_other_alias_old_id_is_ambiguous(self):
        names = ("la", "lb", "lc")
        for name in names:
            try:
                (self.base / name).symlink_to(self.project_root, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks unavailable")
        root = str(self.project_root.resolve())
        la, lb, lc = (str(self.base / name) for name in names)
        base = '{"entries":{},"paths":{},"incomplete":false}'
        for key, agent, session, count in ((la, "A", "sa", 1), (lb, "B", "sb", 2), (lc, "C", "sc", 2)):
            with sqlite3.connect(self.database) as connection:
                connection.execute("INSERT INTO counters(project, kind, next_number) VALUES (?, 'tasks', 1)", (key,))
            for index in range(count):
                if index == 0:
                    task = self.coordinator.add_task(key, f"任务{index}", ["验证"], agent=agent,
                                                     session_id=session, knowledge_state=base)
                else:
                    task = self.coordinator.add_task(key, f"任务{index}", ["验证"])
                    self.coordinator.claim(key, task, agent, session)
                claim = self.coordinator.claim_token(key, task, session)
                self.coordinator.complete(key, agent, task, "验证", session,
                                          knowledge_state='{"adr": "rev"}', claim=claim)
        with self.coordinator.knowledge_review(la, {"TASK-001": "updated"}):
            pass
        relocations = {key: self.coordinator.bind_project(root, [key])[key] for key in (la, lb, lc)}
        new_la = relocations[la]["TASK-001"]
        self.assertEqual(new_la, "TASK-002")
        self.assertEqual(relocations[lb]["TASK-002"], "TASK-004")
        self.assertEqual(relocations[lc]["TASK-002"], "TASK-006")
        with self.coordinator.acceptance(root, [new_la], "证据", cleanup=True):
            pass
        for session in ("sa", "sb", "sc"):
            with self.subTest(session=session):
                self.assertFalse(self.coordinator.resolved_task_exists(root, new_la, session, []))
        self.assertFalse(self.coordinator.resolved_task_exists(root, "TASK-004", "sb", []))
        self.assertFalse(self.coordinator.resolved_task_exists(root, "TASK-006", "sc", []))

    def test_legacy_project_keys_follows_transitive_aliases(self):
        root = str(self.project_root.resolve())
        with sqlite3.connect(self.database) as connection:
            connection.execute("INSERT INTO project_aliases VALUES ('mid', ?)", (root,))
            connection.execute("INSERT INTO project_aliases VALUES ('old', 'mid')")
        connection = self.coordinator._connect()
        try:
            self.assertEqual(self.coordinator._legacy_project_keys(connection, root), ["mid", "old"])
        finally:
            connection.close()

    def test_stale_complete_cannot_overwrite_new_claim_baseline(self):
        state = '{"entries":{},"paths":{},"incomplete":false}'
        self.coordinator.add_task(self.project, "任务", ["验证"], agent="A", session_id="session-a",
                                  knowledge_state=state)
        first = self.coordinator.claim_token(self.project, "TASK-001", "session-a")
        self.clock.advance(31)
        self.coordinator.claim_result(self.project, "A", "session-a", task_id="TASK-001", knowledge_state=state)
        second = self.coordinator.claim_token(self.project, "TASK-001", "session-a")
        self.assertNotEqual(first, second)
        with self.assertRaises(LeaseLost):
            self.coordinator.complete(self.project, "A", "TASK-001", "验证", "session-a",
                                      knowledge_state='{"adr": "old"}', claim=first)
        self.assertEqual(self.task("TASK-001")["status"], "working")
        with self.assertRaises(LeaseLost):
            self.coordinator.complete(self.project, "A", "TASK-001", "验证", "session-a",
                                      knowledge_state='{"adr": "old"}')
        self.coordinator.complete(self.project, "A", "TASK-001", "验证", "session-a",
                                  knowledge_state='{"adr": "new"}', claim=second)
        self.assertEqual(self.task("TASK-001")["status"], "done")

    def test_stale_release_cannot_clear_new_claim_baseline(self):
        state = '{"entries":{},"paths":{},"incomplete":false}'
        self.coordinator.add_task(self.project, "任务", ["验证"], agent="A", session_id="session-a",
                                  knowledge_state=state)
        first = self.coordinator.claim_token(self.project, "TASK-001", "session-a")
        self.clock.advance(31)
        self.coordinator.claim_result(self.project, "A", "session-a", task_id="TASK-001", knowledge_state=state)
        second = self.coordinator.claim_token(self.project, "TASK-001", "session-a")
        self.assertNotEqual(first, second)
        with self.assertRaises(LeaseLost):
            self.coordinator.release(self.project, "A", "TASK-001", "session-a", "旧请求", claim=first)
        self.assertEqual(self.task("TASK-001")["status"], "working")
        with sqlite3.connect(self.database) as connection:
            stored = connection.execute(
                "SELECT knowledge_state FROM tasks WHERE id='TASK-001'").fetchone()[0]
        self.assertEqual(stored, state)
        self.coordinator.release(self.project, "A", "TASK-001", "session-a", "等待", claim=second)
        self.assertEqual(self.task("TASK-001")["status"], "todo")
        with sqlite3.connect(self.database) as connection:
            cleared = connection.execute(
                "SELECT knowledge_state FROM tasks WHERE id='TASK-001'").fetchone()[0]
        self.assertIsNone(cleared)

    def test_migration_adds_knowledge_state_and_claim_id_to_existing_database(self):
        legacy = self.base / "legacy" / "coordination.sqlite"
        legacy.parent.mkdir()
        with sqlite3.connect(legacy) as connection:
            connection.execute("""CREATE TABLE tasks (
                project TEXT NOT NULL, id TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL,
                executor TEXT, session_id TEXT, lease_until REAL, verification TEXT,
                acceptance_evidence TEXT, acceptance_criteria TEXT NOT NULL,
                write_scope TEXT NOT NULL DEFAULT '', blocked_reason TEXT, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, started_at TEXT, completed_at TEXT, accepted_at TEXT,
                PRIMARY KEY (project, id))""")
            connection.execute("""CREATE TABLE questions (
                project TEXT NOT NULL, id TEXT NOT NULL, session_id TEXT NOT NULL, scope TEXT NOT NULL,
                question TEXT NOT NULL, status TEXT NOT NULL, answer TEXT, PRIMARY KEY (project, id))""")
        coordinator = Coordinator(legacy, lease_seconds=30, clock=self.clock)
        with sqlite3.connect(legacy) as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(tasks)")}
            self.assertTrue({"knowledge_state", "claim_id"} <= columns)
            question_columns = {row[1] for row in connection.execute("PRAGMA table_info(questions)")}
            self.assertIn("metadata", question_columns)
        task = coordinator.add_task(self.project, "任务", ["验证"], agent="A", session_id="session-a",
                                    knowledge_state='{"entries":{},"paths":{},"incomplete":false}')
        self.assertTrue(coordinator.claim_token(self.project, task, "session-a"))

    def test_acceptance_reports_invalid_and_pending_review_tasks_together(self):
        self.coordinator.add_task(self.project, "待复核", ["验证"], agent="A", session_id="session-a")
        claim = self.coordinator.claim_token(self.project, "TASK-001", "session-a")
        self.coordinator.complete(self.project, "A", "TASK-001", "验证", "session-a",
                                  knowledge_state='{"adr": "rev"}', claim=claim)
        with self.assertRaises(CoordinationError) as caught:
            with self.coordinator.acceptance(self.project, ["TASK-999", "TASK-001"], "证据"):
                pass
        message = str(caught.exception)
        self.assertIn("acceptance_invalid", message)
        self.assertIn("TASK-999", message)
        self.assertIn("knowledge_review_required", message)
        self.assertIn("TASK-001", message)

    def test_claim_token_is_cleared_and_renewed_per_claim(self):
        self.coordinator.add_task(self.project, "任务", ["验证"], agent="A", session_id="session-a")
        first = self.coordinator.claim_token(self.project, "TASK-001", "session-a")
        self.assertTrue(first)
        self.assertIsNone(self.coordinator.claim_token(self.project, "TASK-001", "session-b"))
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute(
                "SELECT claim_id FROM tasks WHERE id='TASK-001'").fetchone()[0], first)
        self.clock.advance(31)
        # An expired lease keeps its token so a stale edit fails with lease_lost, not revision_required.
        self.assertEqual(self.coordinator.claim_token(self.project, "TASK-001", "session-a"), first)
        self.coordinator.claim(self.project, "TASK-001", "B", "session-a")
        second = self.coordinator.claim_token(self.project, "TASK-001", "session-a")
        self.assertTrue(second)
        self.assertNotEqual(first, second)
        self.coordinator.release(self.project, "B", "TASK-001", "session-a", "等待")
        self.assertIsNone(self.coordinator.claim_token(self.project, "TASK-001", "session-a"))
        with sqlite3.connect(self.database) as connection:
            self.assertIsNone(connection.execute(
                "SELECT claim_id FROM tasks WHERE id='TASK-001'").fetchone()[0])

    def test_add_task_rejects_knowledge_state_without_claim(self):
        with self.assertRaises(CoordinationError) as caught:
            self.coordinator.add_task(self.project, "任务", ["验证"],
                                      knowledge_state='{"entries":{},"paths":{},"incomplete":false}')
        self.assertIn("claim_arguments", str(caught.exception))

    def test_claim_backfills_legacy_claim_token_and_baseline(self):
        state = '{"entries":{},"paths":{},"incomplete":false}'
        self.coordinator.add_task(self.project, "任务", ["验证"], agent="A", session_id="session-a",
                                  knowledge_state=state)
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE tasks SET claim_id=NULL, knowledge_state=NULL WHERE id='TASK-001'")
        self.assertIsNone(self.coordinator.claim_token(self.project, "TASK-001", "session-a"))
        # A deferred claim scans for the missing baseline before returning the active task.
        self.assertIsNone(self.coordinator.claim_result(self.project, "A", "session-a", task_id="TASK-001",
                                                        defer_snapshot=True))
        result = self.coordinator.claim_result(self.project, "A", "session-a", task_id="TASK-001",
                                               knowledge_state=state)
        self.assertEqual(result, {"task_id": "TASK-001", "reason": None})
        token = self.coordinator.claim_token(self.project, "TASK-001", "session-a")
        self.assertTrue(token)
        with sqlite3.connect(self.database) as connection:
            stored = connection.execute(
                "SELECT knowledge_state FROM tasks WHERE id='TASK-001'").fetchone()[0]
        self.assertEqual(stored, state)
        self.coordinator.release(self.project, "A", "TASK-001", "session-a", "等待", claim=token)
        self.assertEqual(self.task("TASK-001")["status"], "todo")

    def test_heartbeat_backfills_legacy_claim_token_and_unknown_baseline(self):
        state = '{"entries":{},"paths":{},"incomplete":false}'
        self.coordinator.add_task(self.project, "任务", ["验证"], agent="A", session_id="session-a",
                                  knowledge_state=state)
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE tasks SET claim_id=NULL, knowledge_state=NULL WHERE id='TASK-001'")
        self.coordinator.heartbeat(self.project, "A", "TASK-001", "session-a")
        token = self.coordinator.claim_token(self.project, "TASK-001", "session-a")
        self.assertTrue(token)
        with sqlite3.connect(self.database) as connection:
            stored = connection.execute(
                "SELECT knowledge_state FROM tasks WHERE id='TASK-001'").fetchone()[0]
        self.assertEqual(stored, UNKNOWN_KNOWLEDGE_BASELINE)
        self.coordinator.release(self.project, "A", "TASK-001", "session-a", "等待", claim=token)
        self.assertEqual(self.task("TASK-001")["status"], "todo")

    def test_knowledge_baseline_includes_legacy_working_task(self):
        state = '{"entries":{},"paths":{},"incomplete":false}'
        self.coordinator.add_task(self.project, "任务", ["验证"], agent="A", session_id="session-a",
                                  knowledge_state=state)
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE tasks SET claim_id=NULL, knowledge_state=NULL WHERE id='TASK-001'")
        baseline = self.coordinator.knowledge_baseline(self.project, "TASK-001", "session-a", "A")
        self.assertEqual(baseline["title"], "任务")
        self.assertIsNone(baseline["knowledge_state"])
        self.assertIsNone(baseline["claim_id"])

    def test_claimed_edit_rejects_completed_or_cleaned_tasks(self):
        entry_id = "spec-0123456789abcdef"
        state = '{"entries":{},"paths":{},"incomplete":false}'
        for cleaned in (False, True):
            with self.subTest(cleaned=cleaned):
                task = self.coordinator.add_task(
                    self.project, "任务", ["验证"], agent="A", session_id="session-a", knowledge_state=state)
                claim = self.coordinator.claim_token(self.project, task, "session-a")
                self.assertTrue(claim)
                self.coordinator.complete(self.project, "A", task, "验证", "session-a", claim=claim)
                if cleaned:
                    with self.coordinator.acceptance(self.project, [task], "证据", cleanup=True):
                        pass
                with self.assertRaises(LeaseLost) as caught:
                    with self.coordinator.claimed_edit(
                            self.project, task, "session-a", "A", entry_id, "rev", claim):
                        pass
                self.assertIn("revision_required", str(caught.exception))

    def test_binding_two_legacy_queues_preserves_dependencies_and_avoids_stale_id_writes(self):
        root = str(self.project_root)
        canonical = self.coordinator.add_task(root, "规范队列任务", ["验收"])
        before = self.add_task("旧队列前置")
        after = self.add_task("旧队列后续", dependencies=[before])
        question = self.coordinator.ask_question(self.project, "session-a", "兼容？", scope="project")
        self.coordinator.answer_question(self.project, question, "兼容旧行为", "session-a")
        self.assertEqual(canonical, before)
        self.assertEqual(self.claim(0, before), before)
        with self.assertRaises(CoordinationError):
            self.coordinator.bind_project(root, [self.project])
        self.complete(0, before)
        moves = self.coordinator.bind_project(root, [self.project])[self.project]
        self.assertEqual(self.coordinator.bind_project(root, [self.project])[self.project], moves)
        self.assertEqual(self.coordinator.tasks(root), self.coordinator.tasks(self.project))
        self.assertEqual(len(self.coordinator.tasks(root)), 3)
        with self.assertRaises(CoordinationError):
            self.claim(1, before)
        self.assertEqual(self.coordinator.claim(root, moves[after], "B", "session-b"), moves[after])
        self.assertEqual(self.coordinator.questions(root, "session-b"), [])
        self.assertEqual(self.coordinator.source_question(root, "session-a", moves[question])["answer"], "兼容旧行为")
        self.assertIn(self.project, {event["project"] for event in self.coordinator.events(root)})

    def test_waiting_task_releases_lease_and_preserves_independent_work(self):
        first = self.add_task("等待用户", write_scope="shared")
        another = self.add_task("独立推进", write_scope="shared")
        self.assertEqual(self.claim(0, first), first)
        with self.assertRaises(LeaseLost):
            self.coordinator.release(self.project, "A", first, "session-b", "不能释放其他会话")
        self.coordinator.release(self.project, "A", first, "session-a", "等待用户答复")
        self.assertEqual(self.task(first)["blocked_reason"], "等待用户答复")
        self.assertEqual(self.coordinator.claim_result(self.project, "B", "session-b", task_id=first)["reason"], "blocked")
        self.assertEqual(self.coordinator.claim(self.project, another, "A", "session-b"), another)
        self.coordinator.set_blocked(self.project, first, None)
        self.assertEqual(self.coordinator.claim_result(self.project, "A", "session-a", task_id=first)["reason"], "write_scope_busy")
        self.coordinator.complete(self.project, "A", another, "已验证", "session-b")
        self.assertEqual(self.claim(0, first), first)

    def test_lease_events_roll_without_losing_task_history(self):
        task = self.add_task("长期工作")
        self.assertEqual(self.claim(0, task), task)
        with patch("coordination.core.EVENT_LIMIT", 3):
            for _ in range(6):
                self.coordinator.heartbeat(self.project, "A", task, "session-a")
        self.complete(0, task)
        self.assertEqual([event["action"] for event in self.coordinator.events(self.project)],
                         ["task_added", "heartbeat", "heartbeat", "heartbeat", "done"])

    def test_commit_acceptance_is_scoped_and_audited(self):
        task_ids = [self.add_task(f"成果 {index}") for index in range(3)]
        for index, task_id in enumerate(task_ids):
            self.assertEqual(self.claim(index), task_id)
            self.complete(index, task_id)
        self.coordinator.accept(
            self.project, [task_ids[0], task_ids[2]], "用户准许提交这两个成果"
        )
        self.assertEqual(self.task(task_ids[0])["status"], "accepted")
        self.assertEqual(self.task(task_ids[1])["status"], "done")
        self.assertEqual(self.task(task_ids[2])["status"], "accepted")
        self.assertCountEqual(self.coordinator.clean_accepted(self.project), [task_ids[0], task_ids[2]])
        remaining = self.coordinator.tasks(self.project)
        self.assertEqual([task["id"] for task in remaining], [task_ids[1]])
        self.assertEqual(remaining[0]["status"], "done")
        accepted_events = [event for event in self.coordinator.events(self.project) if event["action"] == "accepted"]
        self.assertCountEqual([event["task_id"] for event in accepted_events], [task_ids[0], task_ids[2]])

    def test_invalid_transition_and_cross_project_write_are_rejected(self):
        task_id = self.add_task("保护状态")
        with self.assertRaises(CoordinationError):
            self.coordinator.complete(self.project, "A", task_id, "提前完成", "session-a")
        self.assertEqual(self.task(task_id)["status"], "todo")
        self.assertEqual(self.claim(0), task_id)
        with self.assertRaises(CoordinationError):
            self.coordinator.complete("other-project", "A", task_id, "跨项目写入", "session-a")
        self.assertEqual(self.task(task_id)["status"], "working")
        self.complete(0, task_id)
        with self.assertRaises(CoordinationError):
            self.coordinator.accept(self.project, [task_id], "")
        self.assertEqual(self.task(task_id)["status"], "done")

    def test_external_state_keeps_project_dotfiles_to_forest(self):
        (self.project_root / ".doc-forest").mkdir()
        (self.project_root / ".doc-forest" / "info.yml").write_text("purpose: 测试\n", encoding="utf-8")
        (self.project_root / ".doc-forest.yml").write_text("schema_version: '1.0'\n", encoding="utf-8")
        task_id = self.add_task("无项目状态文件")
        self.assertEqual(self.claim(0), task_id)
        self.complete(0, task_id)
        self.coordinator.accept(self.project, [task_id], "用户肯定成果")
        self.coordinator.clean_accepted(self.project)
        dot_names = {path.name for path in self.project_root.iterdir() if path.name.startswith(".")}
        self.assertEqual(dot_names, {".doc-forest", ".doc-forest.yml"})
        self.assertTrue(self.database.is_file())
        self.assertNotIn(self.project_root, self.database.parents)
        self.assertTrue(self.coordinator.events(self.project))


if __name__ == "__main__":
    unittest.main()
