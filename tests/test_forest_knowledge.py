import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lucid-workflow/scripts"))

import forest_knowledge as knowledge
from check_doc_forest import check_forest
from forest_context import find_context
from yaml_common import dump_yaml


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.lock = self.root / "state" / "project"
        self.root = self.root / "project"
        self.mirror = self.root / ".doc-forest"
        self.base = self.mirror / ".doc-forest"
        self.mirror.mkdir(parents=True)
        (self.root / ".doc-forest.yml").write_text(dump_yaml({
            "schema_version": "1.0", "write_check": {"excluded_paths": []},
            "forest": {"allowlist": [], "excluded_paths": []},
        }))
        info = {"schema_version": "1.0", "purpose": "业务", "contents_summary": "业务"}
        (self.root / ".knowledge").mkdir()
        (self.mirror / ".knowledge").mkdir()
        (self.mirror / ".knowledge/info.yml").write_text(dump_yaml(info))
        (self.mirror / "info.yml").write_text(dump_yaml({**info, "directories": [{"name": ".knowledge"}]}))
        (self.root / "order.py").write_text("def restore_order(): pass\n")

    def add(self, title, content, kind="scenario", **options):
        return knowledge.upsert(self.root, self.lock, kind, title, content, **options)

    def locate(self, task, **options):
        return find_context(self.root, task, use_cache=False, **options)

    def test_knowledge_points_to_source_before_limit_even_after_delivery(self):
        (self.root / "test_examples.py").write_text("min_cases = 1\n")
        self.add("归档数量", "必须为正数", related_paths=["order.py", "missing.py"])
        self.add("版本校验", "完全匹配", related_paths=["order.py"])
        for cached in (True, False):
            history = knowledge.DeliveryHistory()
            for count in (2, 0):
                report = find_context(self.root, "归档数量 min_cases 版本校验", use_cache=cached,
                                      max_results=1, knowledge_history=history)
                self.assertEqual(len(report.get("knowledge", [])), count)
                self.assertEqual(report["locations"][0]["path"], "order.py")
                self.assertIn("knowledge", report["locations"][0]["reasons"])
                self.assertEqual(report["scan"]["candidate_count"], 2)
        self.assertEqual(self.locate("归档数量", knowledge_limit=0)["locations"], [])
        self.assertEqual(self.locate("归档数量", anchors=["test_examples.py"])["locations"][0]["path"],
                         "test_examples.py")

    def test_knowledge_links_respect_forest_scope_and_do_not_expand_directories(self):
        (self.root / ".cache").mkdir()
        (self.root / ".cache/secret.py").write_text("secret")
        (self.root / ".knowledge/helper.py").write_text("pass")
        self.add("回滚步骤", "停止任务", related_paths=[".cache/secret.py", ".knowledge"])
        self.assertEqual(self.locate("回滚步骤")["locations"], [])
        self.assertEqual(self.locate("无关需求")["locations"], [])

    def test_lazy_nested_tree_and_mirror_isolation(self):
        before = self.locate("restore_order")
        self.assertNotIn("knowledge", before)
        self.assertFalse(self.base.exists())
        result = self.add("支付中断", "恢复订单", topic="payment/order/recovery",
                          related_paths=["order.py"])
        self.assertEqual((self.root / result["path"]).parent, self.base / "payment/order/recovery")
        self.assertTrue(check_forest(self.root)["valid"], check_forest(self.root))
        after = self.locate("restore_order")
        hit = after.pop("knowledge")[0]
        self.assertEqual(hit["id"], result["id"])
        self.assertEqual(hit["match"], "path")
        self.assertFalse(hit["truncated"])
        self.assertEqual(before, after)
        self.assertNotIn("knowledge", self.locate("修复登录超时"))
        self.assertNotIn("knowledge", self.locate("仅修改拼写", anchors=["order.py"]))
        self.assertEqual(self.locate("支付中断")["knowledge"][0]["content"], "恢复订单")
        self.assertFalse((self.root / ".cache").exists())

    def test_rollover_move_read_and_edit_without_rewriting_neighbors(self):
        with patch.object(knowledge, "MAX_ENTRIES", 2):
            rows = [self.add(f"订单恢复{i}", f"规则 {i}", topic="a/b") for i in range(5)]
        self.assertEqual(len(set(x["path"] for x in rows)), 3)
        first = self.root / rows[0]["path"]
        target = self.base / "renamed" / first.name
        target.parent.mkdir()
        first.rename(target)
        for i, row in enumerate(rows):
            self.assertEqual(knowledge.read(self.root, row["id"])["content"], f"规则 {i}")
        a = rows[0]
        updated = self.add("订单恢复0", "重试", entry_id=a["id"], revision=a["revision"])
        self.assertNotEqual(updated["revision"], a["revision"])
        self.assertEqual(knowledge.read(self.root, rows[1]["id"])["revision"], rows[1]["revision"])
        with self.assertRaisesRegex(ValueError, "revision"):
            self.add("旧写入", "无效", entry_id=a["id"], revision=a["revision"])

    def test_race_retries_and_supersession(self):
        def write(_):
            return self.add("存储引擎", "旧数据库", kind="adr", topic="data")
        with ThreadPoolExecutor(4) as pool:
            ids = {item["id"] for item in pool.map(write, range(6))}
        self.assertEqual(len(ids), 1)
        old = ids.pop()
        new = self.add("存储引擎", "新数据库", kind="adr", topic="data", supersedes=old)
        self.assertEqual(knowledge.read(self.root, old)["superseded_by"], new["id"])
        self.assertEqual([r["id"] for r in self.locate("存储引擎")["knowledge"]], [new["id"]])
        with self.assertRaises(ValueError):
            self.add("其他决定", "无效", kind="adr", supersedes=old)

    def test_bad_tree_rejected_without_overwrite(self):
        for topic in ("../out", "/tmp", "a/../b", "C:/abc", "a\\b"):
            with self.assertRaises(ValueError):
                self.add("订单", "内容", topic=topic)
        self.base.mkdir(exist_ok=True)
        unknown = self.base / "context.md"
        unknown.write_text("已有用户文档")
        self.assertFalse(check_forest(self.root)["valid"])
        with self.assertRaises(ValueError):
            self.add("业务", "不得覆盖", kind="context")
        self.assertEqual(unknown.read_text(), "已有用户文档")
        unknown.unlink()
        (self.base / "link").symlink_to(self.root.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.add("越界", "无效", topic="link")
        self.assertFalse(check_forest(self.root)["valid"])

    def test_index_invalidation_bounded_and_exact_read(self):
        body = "补偿检查" * 200
        row = self.add("支付补偿", body)
        self.assertEqual(knowledge.read(self.root, row["id"])["content"], body)
        with patch.object(Path, "read_text", side_effect=AssertionError("warm query read Markdown")):
            hits = knowledge.search(self.root, "支付补偿", [], [], [])
        self.assertTrue(hits["knowledge"][0]["truncated"])
        path = self.root / row["path"]
        path.write_text(path.read_text().replace("支付补偿", "登录过期").replace(body, "重新认证"))
        self.assertNotIn("knowledge", self.locate("支付补偿"))
        self.assertEqual(self.locate("登录过期")["knowledge"][0]["content"], "重新认证")
        duplicate = path.with_name("copy.md")
        duplicate.write_bytes(path.read_bytes())
        self.assertFalse(check_forest(self.root)["valid"])
        self.assertIn("knowledge_error", self.locate("登录过期"))

    def test_scope_priority_paging_and_skip(self):
        self.add("用户注册", "必须验证邮箱", related_paths=[".knowledge"])
        shared = self.add("外部接口约束", "统一使用版本号", kind="context", related_paths=[".knowledge"])
        rows = [self.add(f"支付退款{i}", "校验订单", related_paths=[".knowledge/pay.py"]) for i in range(4)]
        page = self.locate("支付退款", anchors=[".knowledge/pay.py"])
        self.assertEqual(page["knowledge_next"], 3)
        self.assertEqual(len(page["knowledge"]), 3)
        rest = self.locate("支付退款", anchors=[".knowledge/pay.py"], knowledge_offset=3)
        self.assertEqual({r["id"] for r in page["knowledge"] + rest["knowledge"]},
                         {r["id"] for r in rows + [shared]})
        with patch.object(knowledge, "index", side_effect=AssertionError("should not query")):
            self.assertNotIn("knowledge", self.locate("支付退款", knowledge_limit=0))
            self.assertNotIn("knowledge", self.locate("仅修改拼写"))

    def test_deep_snippet_and_disjoint_references(self):
        text = "不相关的前言" * 150 + "支付中断恢复必须验证流水"
        item = self.add("旧协议", text, related_paths=["src/pay/order.py", "src/pay/ios/test.py"])
        self.assertEqual(item["path"], ".doc-forest/.doc-forest/src/pay/scenarios.md")
        hit = self.locate("支付中断恢复")["knowledge"][0]
        self.assertTrue(hit["truncated"])
        self.assertEqual(hit["match"], "terms")
        self.assertIn("必须验证流水", hit["content"])
        self.assertLessEqual(len(hit["content"]), 320)
        self.assertEqual(knowledge.read(self.root, item["id"])["content"], text)

    def test_atomic_failure_and_invalid_metadata_leave_file_intact(self):
        record = self.add("断线恢复", "重试")
        path = self.root / record["path"]
        original = path.read_bytes()
        with patch("yaml_common.os.replace", side_effect=OSError("simulated failure")):
            with self.assertRaises(OSError):
                self.add("断线恢复", "再次重试", entry_id=record["id"], revision=record["revision"])
        self.assertEqual(path.read_bytes(), original)
        self.assertTrue(check_forest(self.root)["valid"])
        with self.assertRaises(ValueError):
            self.add("无效", "<!-- lucid:{} -->")
        self.assertEqual(path.read_bytes(), original)

    def test_nested_reserved_name_is_not_exempt_elsewhere(self):
        outside = self.mirror / ".knowledge/.doc-forest"
        outside.mkdir()
        (outside / "foreign.md").write_text("unmanaged")
        findings = check_forest(self.root)["findings"]
        self.assertIn("unexpected_file", [finding["code"] for finding in findings])

    def test_other_documents_share_tree_versions_and_rollover(self):
        docs = {
            "spec": ("specs", "退款时限", "付款后七天内可申请退款"),
            "architecture": ("architecture", "网关边界", "只能通过订单服务写账"),
            "glossary": ("glossary", "GMV", "成交总额，包含已退款订单"),
            "runbook": ("runbooks", "回执补发", "先核对平台流水，再重试投递，最后检查确认状态"),
        }
        for kind, (stem, title, body) in docs.items():
            with self.subTest(kind=kind):
                row = self.add(title, body, kind=kind, topic="commerce/pay")
                self.assertEqual(row["path"], f"{knowledge.ROOT}/commerce/pay/{stem}.md")
                self.assertEqual(knowledge.read(self.root, row["id"])["content"], body)
                self.assertEqual(self.locate(row["id"])["knowledge"][0]["kind"], kind)
                self.assertEqual(self.locate(title)["knowledge"][0]["id"], row["id"])
                with patch.object(knowledge, "MAX_ENTRIES", 1):
                    next_row = self.add(title + "补充", "另一条", kind=kind, topic="commerce/pay")
                self.assertTrue(next_row["path"].endswith(f"/{stem}-2.md"))
                updated = self.add(title, body + "。", kind=kind, entry_id=row["id"], revision=row["revision"])
                self.assertEqual(updated["id"], row["id"])
                self.assertNotEqual(updated["revision"], row["revision"])
                with self.assertRaisesRegex(ValueError, "revision"):
                    self.add(title, body, kind=kind, entry_id=row["id"], revision=row["revision"])
        self.assertTrue(check_forest(self.root)["valid"])

    def test_kind_filter_precedes_paging_and_operational_docs_stay_relevant(self):
        for kind in ("spec", "architecture", "glossary", "runbook"):
            self.add("订单恢复", "恢复前核对订单", kind=kind, related_paths=["order.py"])
        self.assertEqual(len(self.locate("订单恢复")["knowledge"]), 3)
        self.assertEqual(self.locate("订单恢复操作手册")["knowledge"][0]["kind"], "runbook")
        self.assertEqual(self.locate("订单恢复架构")["knowledge"][0]["kind"], "architecture")
        self.assertEqual(self.locate("订单恢复规格")["knowledge"][0]["kind"], "spec")
        self.assertEqual(self.locate("订单恢复是什么意思")["knowledge"][0]["kind"], "glossary")
        filtered = knowledge.search(self.root, "订单恢复", [], [], [], 1, kind="spec")
        self.assertEqual(filtered["knowledge"][0]["kind"], "spec")
        self.assertNotIn("knowledge_next", filtered)
        with self.assertRaises(ValueError):
            knowledge.search(self.root, "订单恢复", [], [], [], kind="invalid")
        kinds = {row["kind"] for row in self.locate("restore_order")["knowledge"]}
        self.assertEqual(kinds, {"architecture", "spec"})

    def test_short_term_and_long_runbook(self):
        term = self.add("QA", "质量保证", kind="glossary")
        self.assertEqual(self.locate("QA 是什么")["knowledge"][0]["id"], term["id"])
        self.assertNotIn("knowledge", self.locate("QATest"))
        body = "核实前置条件\n" * 55 + "失败时撤回"
        item = self.add("恢复演练", body, kind="runbook")
        hit = self.locate("恢复演练")["knowledge"][0]
        self.assertTrue(hit["truncated"])
        self.assertNotIn("content", hit)
        self.assertEqual(knowledge.read(self.root, item["id"])["content"], body)

    def test_same_file_and_incidental_sources_do_not_override_topic(self):
        for title, kind in [("标记快照", "architecture"), ("拔旗", "scenario"), ("胜局", "spec")]:
            self.add(title, "遵守现有行为", kind, related_paths=["order.py"])
        self.add("关键词", "保留首次顺序", "context", related_paths=["consumer.py"])
        self.add("依赖类型", "默认调用", "spec", related_paths=["model.py"])
        for query, expected in [("标记快照 copyPosition", "标记快照"), ("胜局 markWon", "胜局"),
                                ("拔旗 removeFlag", "拔旗"), ("module_dependencies 依赖类型", "依赖类型")]:
            with self.subTest(query=query):
                hits = self.locate(query, anchors=["order.py", "consumer.py", "model.py"])
                self.assertEqual([r["title"] for r in hits["knowledge"]], [expected])
        self.assertNotIn("knowledge", self.locate("restore_order"))

    def test_strong_body_evidence_and_shared_directory_context_survive(self):
        path = ".knowledge/service.py"
        self.add("跨版本约束", "兼容旧用户", "context", related_paths=[".knowledge"])
        self.add("恢复行为", "支付中断必须按流水补发", related_paths=[path])
        self.add("账户登录", "登录后刷新头像", related_paths=[path])
        self.add("支付报表", "按月汇总", related_paths=[path])
        result = self.locate("支付中断补发", anchors=[path])
        self.assertEqual([x["title"] for x in result["knowledge"]], ["恢复行为", "跨版本约束"])

    def test_delivery_dedup_revision_pagination_explicit_and_concurrency(self):
        history = knowledge.DeliveryHistory()
        rows = [self.add(f"退款申请{i}", "旧规则") for i in range(5)]
        def lookup(offset=0):
            return self.locate("退款申请", knowledge_history=history, knowledge_limit=2,
                               knowledge_offset=offset)
        first = lookup()
        second = lookup(first["knowledge_next"])
        last = lookup(second["knowledge_next"])
        self.assertEqual([len(p["knowledge"]) for p in (first, second, last)], [2, 2, 1])
        self.assertEqual({r["id"] for p in (first, second, last) for r in p["knowledge"]},
                         {r["id"] for r in rows})
        self.assertNotIn("knowledge", lookup())
        row = rows[0]
        self.assertEqual(self.locate(row["id"], knowledge_history=history)["knowledge"][0]["id"], row["id"])
        self.add(row["title"], "新规则", entry_id=row["id"], revision=row["revision"])
        with ThreadPoolExecutor(4) as pool:
            hits = [x for p in pool.map(lambda _: lookup(), range(4)) for x in p.get("knowledge", [])]
        self.assertEqual([r["content"] for r in hits], ["新规则"])
