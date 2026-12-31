import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import _project
else:
    import _project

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

    def fresh_forest(self):
        """Create an isolated empty project forest for one subtest."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve() / "project"
        mirror = root / ".doc-forest"
        (mirror / ".doc-forest").mkdir(parents=True)
        (mirror / ".knowledge").mkdir()
        (root / ".doc-forest.yml").write_text(dump_yaml({
            "schema_version": "1.0", "write_check": {"excluded_paths": []},
            "forest": {"allowlist": [], "excluded_paths": []},
        }))
        info = {"schema_version": "1.0", "purpose": "业务", "contents_summary": "业务"}
        (mirror / ".knowledge/info.yml").write_text(dump_yaml(info))
        (mirror / "info.yml").write_text(dump_yaml({**info, "directories": [{"name": ".knowledge"}]}))
        (root / "order.py").write_text("def restore_order(): pass\n")
        return root

    def test_translated_rule_with_same_number_needs_topic_evidence(self):
        before = knowledge.review_baseline(self.root)
        row = self.add("删除预览", "最多展示 120 个 Unicode 码点", "spec", related_paths=["order.py"])
        catalog = knowledge.index(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, catalog, "Limit delete-message preview", before, ["order.py"],
            ["Delete-message confirmation preview displays at most 120 Unicode code points"], "",
        )
        hints = knowledge.outstanding(catalog, pending)
        self.assertTrue(hints[0]["topic_mismatch"])
        self.assertIn("preview", hints[0]["subject"])
        self.assertNotIn("candidate_id", hints[0])
        self.add("删除预览 (delete-message preview)", row["content"], "spec",
                 entry_id=row["id"], revision=row["revision"])
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [])

    def test_pending_primary_subject_visible_after_behavior_is_recorded(self):
        before = knowledge.review_baseline(self.root)
        self.add("位置参数", "最多允许 2 个位置参数，超限返回错误", "spec", related_paths=["order.py"])
        catalog = knowledge.index(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, catalog, "调整位置参数", before, ["order.py"],
            ["最多允许 2 个位置参数"], '静态检查：将另一处缓存上限判断改为 "count" > 5',
        )
        hints = knowledge.outstanding(catalog, pending)
        self.assertEqual(len(hints), 1)
        self.assertIn("缓存", hints[0]["subject"])

    def test_review_ignores_unrelated_rules_and_rechecks_dependent_scenario(self):
        links = {"related_paths": ["order.py"]}
        for title in ("导出权限", "客户邮箱", "文件名", "发票编号"):
            self.add(title, "限制为空", "spec", **links)
        self.add("退款期限", "仅允许 30 天内申请", "spec", **links)
        old = self.add("退单流程", "申请退款期限仍为 7 天", **links)
        before = knowledge.review_baseline(self.root)
        (self.root / "order.py").write_text("changed")
        def check():
            return knowledge.review_candidates(
                self.root, knowledge.index(self.root), "按最新退款期限执行", before, None, [], "",
            )[0]
        self.assertIn(old["id"], check())
        self.add("退单流程", "退款期限 30 天", entry_id=old["id"], revision=old["revision"])
        tracked = check()
        self.assertEqual(tracked, {old["id"]: old["revision"]})
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), tracked), [])

    def test_review_scans_only_real_descendants_and_limits_work(self):
        directory = self.root / "billing"
        directory.mkdir()
        outside = self.root.parent / "external"
        outside.mkdir()
        try:
            (directory / "alias").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        self.add("退款流程", "调用支付平台", related_paths=["billing"])
        before = knowledge.review_baseline(self.root)
        (outside / "ignored.py").write_text("ignored")
        def check(paths=None):
            return knowledge.review_candidates(
                self.root, knowledge.index(self.root), "退款流程", before, paths, [], "",
            )
        self.assertEqual(check(), ({}, ""))
        (directory / "nested").mkdir()
        (directory / "nested/refund.py").touch()
        self.assertTrue(check()[0])
        with patch.object(knowledge, "DIRECTORY_LIMIT", 1):
            self.assertIn("knowledge_scan_partial", check()[1])
            self.assertEqual(check(["other.py"]), ({}, ""))

    def test_behavioral_review_without_explicit_policy_vocabulary(self):
        baseline = knowledge.review_baseline(self.root)
        for title, criteria in (
            ("调整 shipping_fee 门槛和加急费", "功能通过"),
            ("更新免邮门槛和加急配送计费", "7900 分起免普通配送费，否则 800 分；仅关键字加急另收 1200 分"),
            ("调整导出", "无权限时返回空列表"),
            ("Update the checkout", "Orders above 50 qualify for priority processing"),
        ):
            with self.subTest(title=title):
                catalog = knowledge.index(self.root)
                pending, _ = knowledge.review_candidates(
                    self.root, catalog, title, baseline, ["order.py"], [criteria], "通过",
                )
                self.assertEqual(knowledge.outstanding(catalog, pending), [{"kind": "spec"}])
        self.add("别的模块", "新规则", "spec", related_paths=["unrelated.py"])
        self.assertTrue(knowledge.outstanding(knowledge.index(self.root), pending))
        self.add("Checkout", "Priority processing above 50", "spec", related_paths=["order.py"])
        self.assertFalse(knowledge.outstanding(knowledge.index(self.root), pending))

    def test_contract_requires_topic_and_current_amounts_even_in_mixed_tasks(self):
        before = knowledge.review_baseline(self.root)
        for title in ("调整配送费", "新增架构决策，调整配送费", "更新导出配额，调整配送费"):
            pending, _ = knowledge.review_candidates(
                self.root, knowledge.index(self.root), title, before, ["order.py", "account.py"],
                ["普通配送满7900分免邮，否则800分，加急另收1200分"], "通过",
            )
            if title == "调整配送费":
                self.add("账户注销", "七天后删除", "spec", related_paths=["account.py"])
                self.add("地址脱敏", "保留尾号", "spec", related_paths=["order.py"])
                self.add("运费标准", "普通配送满10000分免邮", "spec", related_paths=["order.py"])
                self.add("导出配额", "每月十次", "spec", related_paths=["order.py"])
            items = knowledge.outstanding(knowledge.index(self.root), pending)
            self.assertIn("spec", [i["kind"] for i in items], title)
        self.add("运费规则", "普通配送满7900分免邮，否则800分，加急另收1200分", "spec",
                 related_paths=["order.py"])
        self.assertFalse(knowledge.outstanding(knowledge.index(self.root), pending))

    def test_same_generic_verb_does_not_satisfy_contract(self):
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "调整客服查询", knowledge.review_baseline(self.root),
            ["order.py"], ["无权限时返回空列表"], "验证通过",
        )
        self.add("删除员工", "管理员删除后返回成功", "spec", related_paths=["order.py"])
        self.assertTrue(knowledge.outstanding(knowledge.index(self.root), pending))
        self.add("客服查询", "无权限返回空列表", "spec", related_paths=["order.py"])
        self.assertFalse(knowledge.outstanding(knowledge.index(self.root), pending))

    def test_decision_in_same_clause_cannot_hide_a_fee_exception(self):
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "调整运费", knowledge.review_baseline(self.root),
            ["order.py"], ["新增架构决策并让免邮订单仍须支付加急费"], "验证通过",
        )
        self.assertIn("adr", pending)
        self.add("普通订单", "普通订单免邮", "spec", related_paths=["order.py"])
        self.assertIn({"kind": "spec"}, knowledge.outstanding(knowledge.index(self.root), pending))
        self.add("运费规则", "免邮订单仍须支付加急费", "spec", related_paths=["order.py"])
        self.assertNotIn({"kind": "spec"}, knowledge.outstanding(knowledge.index(self.root), pending))

    def test_contract_detects_result_only_requirements(self):
        before = knowledge.review_baseline(self.root)
        for criteria in ("免邮订单仍须支付加急费，普通订单不变", "普通配送 7900 起免邮，其他 800，加急另收 1200",
                         "Orders of 79 dollars or more ship free. Express costs 12 dollars extra."):
            for paths in (None, ["order.py"]):
                pending, _ = knowledge.review_candidates(
                    self.root, knowledge.index(self.root), "配送费用计算", before, paths, [criteria], "通过",
                )
                self.assertIn("spec", pending)

    def test_behavioral_review_keeps_quiet_work_quiet(self):
        before = knowledge.review_baseline(self.root)
        for title, paths, criteria in (
            ("修改订单", [], "满7900分免费"),
            ("修改订单", [".doc-forest/info.yml"], "满7900分免费"),
            ("调整订单", ["order.py"], "连续运行 3 次测试"),
            ("调整订单", ["order.py"], "是否返回空列表？"),
            ("修复错别字", ["order.py"], "满7900分免费"),
            ("补充测试", ["test_order.py"], "未登录时返回空列表"),
            ("补充测试", ["ShippingTests.swift"], "未登录时返回空列表"),
            ("补充测试", ["ShippingTest.java"], "满7900分免费"),
            ("修正同步按钮文案", ["order.py"], "返回上一页查看效果，所有测试通过"),
        ):
            with self.subTest(title=title, criteria=criteria):
                pending, _ = knowledge.review_candidates(
                    self.root, knowledge.index(self.root), title, before, paths, [criteria], "4 项测试通过",
                )
                self.assertFalse(pending)

    def test_contract_without_changed_paths_uses_topic_and_survives_revert(self):
        baseline = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "调整订单配送费", baseline, None,
            ["普通配送满 7900 分免费，加急另收 1200 分"], "4 项测试通过",
        )
        self.assertTrue(knowledge.valid_pending(pending))
        self.add("导出权限", "仅管理员", "spec", related_paths=["order.py"])
        self.assertTrue(knowledge.outstanding(knowledge.index(self.root), pending))
        row = self.add("配送费与加急规则", "7900 分免普通运费，加急另收 1200 分", "spec")
        self.assertFalse(knowledge.outstanding(knowledge.index(self.root), pending))
        (self.root / row["path"]).unlink()
        self.assertTrue(knowledge.outstanding(knowledge.index(self.root), pending))

    def test_review_weak_path_hint_does_not_require_an_explanation(self):
        row = self.add("发票寄送", "使用业务地址", "spec", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        pending, hint = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "修复退款", before, ["order.py"], [], "",
        )
        self.assertEqual(pending, {})
        self.assertIn(row["id"], hint)

    def test_review_shared_identifier_without_suppressing_explicit_changes(self):
        spec = self.add("发货地址", "指定时须与原文精确匹配 ship_to 字段", "spec", related_paths=["order.py"])
        downstream = self.add("地址确认", "只检查城市", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        self.add("地址确认", "地址由 ship_to 提供，按原文精确匹配", entry_id=downstream["id"],
                 revision=downstream["revision"])
        def review(title):
            return knowledge.review_candidates(self.root, knowledge.index(self.root), title, before,
                                               ["order.py"], [], "验证通过")[0]
        self.assertEqual(review("按发货地址验收订单"), {})
        self.assertIn(spec["id"], review("修改发货地址"))

    def test_review_does_not_create_policy_from_a_question_or_negative_result(self):
        self.add("配额", "默认 30", "spec", related_paths=["order.py"])
        result = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "检查是否调整配额", knowledge.review_baseline(self.root),
            None, ["无需修改有效期"], "未调整重试次数",
        )
        self.assertEqual(result, ({}, ""))

    def test_review_explicit_changes_in_criteria_or_verification(self):
        row = self.add("订单重试", "一次", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        catalog = knowledge.index(self.root)
        for title, criteria, proof, key in (
            ("修复结算", ["修改订单重试"], "通过", row["id"]),
            ("修复结算", [], "更新 " + row["id"], row["id"]),
            ("修复错别字", [], "调整事件保留期限", "spec"),
            ("复核", ["检查是否修改订单重试"], "订单重试未调整", None),
        ):
            with self.subTest(title=title, proof=proof):
                pending, _ = knowledge.review_candidates(
                    self.root, catalog, title, before, ["order.py"], criteria, proof,
                )
                self.assertEqual(set(pending), {key} if key else set())

    def test_review_uses_target_number_only(self):
        before = knowledge.review_baseline(self.root)
        for clause, title, wrong, correct in (
            ("备份从 30 天改为 90 天", "备份", "保留 30 天", "保留 90 天"),
            ("默认重试次数由 3 调整为 5", "默认重试次数", "15 次", "5 次"),
            ("change quota from 100 to 200", "quota", "100 requests", "200 requests"),
            ("quota limit from 100 requests to 200 requests", "quota limit", "150 requests", "200 requests"),
        ):
            with self.subTest(clause=clause):
                pending, _ = knowledge.review_candidates(
                    self.root, knowledge.index(self.root), "复核", before, None, [], clause,
                )
                row = self.add(title, wrong, "spec")
                self.assertTrue(knowledge.outstanding(knowledge.index(self.root), pending))
                self.add(title, correct, "spec", entry_id=row["id"], revision=row["revision"])
                self.assertFalse(knowledge.outstanding(knowledge.index(self.root), pending))

    def test_review_existing_rule_with_wrong_number_stays_open(self):
        row = self.add("默认重试次数", "3 次", "spec")
        before = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "默认重试次数由 3 调整为 5", before, None, [], "",
        )
        def items():
            return knowledge.outstanding(knowledge.index(self.root), pending)
        self.assertEqual([item["id"] for item in items()], [row["id"]])
        wrong = self.add("默认重试次数", "4 次", "spec", entry_id=row["id"], revision=row["revision"])
        self.assertEqual([item["id"] for item in items()], [row["id"]])
        self.add("默认重试次数", "5 次", "spec", entry_id=row["id"], revision=wrong["revision"])
        self.assertEqual(items(), [])

    def test_review_shared_rule_needs_every_numeric_target(self):
        row = self.add("默认值", "默认重试次数 3，订单配额 10", "spec")
        before = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "修改默认值", before, None,
            ["默认重试次数由 3 调整为 5", "订单配额由 10 调整为 20"], "",
        )
        for content, expected in [
            ("默认重试次数 3，订单配额 20", ["5"]),
            ("默认重试次数 5，订单配额 10", ["20"]),
            ("默认重试次数 5，订单配额 20", []),
        ]:
            row = self.add("默认值", content, "spec", entry_id=row["id"], revision=row["revision"])
            items = knowledge.outstanding(knowledge.index(self.root), pending)
            self.assertEqual([n for item in items for n in item["targets"]], expected)

    def test_review_retention_policy_needs_specific_evidence(self):
        before = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "调整事件保留期限，无需修改界面", before, ["order.py"], [], "",
        )
        self.assertIn("spec", pending)
        self.add("事件分页", "每页 15 条", "spec", related_paths=["order.py"])
        self.assertTrue(knowledge.outstanding(knowledge.index(self.root), pending))
        self.add("事件保留期限", "30 天", "spec", related_paths=["other.py"])
        self.assertTrue(knowledge.outstanding(knowledge.index(self.root), pending))
        self.add("事件保留期", "30 天", "spec", related_paths=["order.py"])
        self.assertFalse(knowledge.outstanding(knowledge.index(self.root), pending))

    def test_review_keeps_deleted_links(self):
        row = self.add("订单重试", "仅一次", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        (self.root / row["path"]).unlink()
        (self.root / "order.py").write_text("changed")
        catalog = knowledge.index(self.root)
        pending, _ = knowledge.review_candidates(self.root, catalog, "修改订单重试", before, None, [], "")
        self.assertEqual(knowledge.outstanding(catalog, pending), [{"id": row["id"], "missing": True}])

    def test_review_keeps_named_document_when_only_document_is_removed(self):
        row = self.add("订单重试", "不要存储正文", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        self.assertNotIn("不要存储正文", before)
        (self.root / row["path"]).unlink()
        catalog = knowledge.index(self.root)
        for scope in (None, [row["path"]]):
            pending, _ = knowledge.review_candidates(self.root, catalog, "修改订单重试", before, scope, [], "")
            self.assertEqual(knowledge.outstanding(catalog, pending), [{"id": row["id"], "missing": True}])
        pending, _ = knowledge.review_candidates(self.root, catalog, "修改订单重试", before, ["other.py"], [], "")
        self.assertFalse(pending)

    def test_review_reports_named_deletion_when_other_linked_path_changed(self):
        (self.root / "src").mkdir()
        (self.root / "src/inventory.py").write_text("v1")
        gone = self.add("订单重试", "一次", related_paths=["order.py"])
        keep = self.add("库存同步", "两次", related_paths=["src/inventory.py"])
        before = knowledge.review_baseline(self.root)
        (self.root / gone["path"]).unlink()
        (self.root / "src/inventory.py").write_text("v2")
        catalog = knowledge.index(self.root)
        self.assertIn(keep["id"], catalog.rows)
        pending, _ = knowledge.review_candidates(self.root, catalog, "修改订单重试", before, None, [], "")
        self.assertEqual(knowledge.outstanding(catalog, pending), [{"id": gone["id"], "missing": True}])

    def test_review_changed_directory_covers_linked_files(self):
        (self.root / "src").mkdir()
        (self.root / "src/order.py").write_text("v1")
        row = self.add("订单重试", "一次", related_paths=["src/order.py"])
        before = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "修改订单重试", before, ["src"], [], "",
        )
        self.assertIn(row["id"], pending)

    def test_review_detects_case_only_rename_and_path_case(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            if not knowledge._case_insensitive(str(root)):
                self.skipTest("temporary directory is case-sensitive")
            mirror = root / ".doc-forest"
            (mirror / ".doc-forest/.knowledge").mkdir(parents=True)
            (mirror / ".knowledge").mkdir()
            info = {"schema_version": "1.0", "purpose": "业务", "contents_summary": "业务"}
            (mirror / ".knowledge/info.yml").write_text(dump_yaml(info))
            (mirror / "info.yml").write_text(dump_yaml({**info, "directories": [{"name": ".knowledge"}]}))
            (root / "Foo.py").write_text("v1")
            lock = root / "state" / "project"
            row = knowledge.upsert(root, lock, "scenario", "订单重试", "一次", related_paths=["Foo.py"])
            before = knowledge.review_baseline(root)
            (root / "Foo.py").rename(root / "foo.py")
            pending, warning = knowledge.review_candidates(
                root, knowledge.index(root), "重构模块", before, None, [], "",
            )
            self.assertEqual(pending, {})
            self.assertIn(f"knowledge_hint: 仅路径相关，无需确认。{row['id']}", warning)
            (root / "quota.py").write_text("v1")
            other = knowledge.upsert(root, lock, "scenario", "库存同步", "两次", related_paths=["Quota.py"])
            before = knowledge.review_baseline(root)
            pending, warning = knowledge.review_candidates(
                root, knowledge.index(root), "重构模块", before, ["quota.py"], [], "",
            )
            self.assertEqual(pending, {})
            self.assertIn(f"knowledge_hint: 仅路径相关，无需确认。{other['id']}", warning)
            (root / "quota.py").rename(root / "QUOTA.py")
            pending, warning = knowledge.review_candidates(
                root, knowledge.index(root), "重构模块", before, None, [], "",
            )
            self.assertEqual(pending, {})
            self.assertIn(f"knowledge_hint: 仅路径相关，无需确认。{other['id']}", warning)
            nfd = "Cafe\u0301.md"
            (root / nfd).write_text("v1")
            accent = knowledge.upsert(root, lock, "scenario", "门店命名", "一次", related_paths=["Caf\u00e9.md"])
            before = knowledge.review_baseline(root)
            (root / nfd).rename(root / "CAFE\u0301.md")
            pending, warning = knowledge.review_candidates(
                root, knowledge.index(root), "重构模块", before, None, [], "",
            )
            self.assertEqual(pending, {})
            self.assertIn(f"knowledge_hint: 仅路径相关，无需确认。{accent['id']}", warning)
            (root / "order.py").write_text("v1")
            named = knowledge.upsert(root, lock, "scenario", "导出格式", "一次", related_paths=["Order.py"])
            before = knowledge.review_baseline(root)
            pending, _ = knowledge.review_candidates(
                root, knowledge.index(root), "修改导出格式", before, ["order.py"], [], "",
            )
            self.assertIn(named["id"], pending)

    def test_review_baseline_fences_reference_entries_without_tracking_them(self):
        (self.root / "other.py").write_text("v1")
        row = self.add("订单引用", "order.py", "context", related_paths=["order.py"], keep_reference=True)
        extra = self.add("库存引用", "other.py", "context", related_paths=["other.py"], keep_reference=True)
        spec = self.add("订单重试", "仅一次", "spec", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        data = json.loads(before)
        self.assertIn(row["id"], data["entries"])
        self.assertEqual(data["references"], sorted([row["id"], extra["id"]]))
        self.assertIn("order.py", data["paths"])
        self.assertNotIn("other.py", data["paths"])
        (self.root / row["path"]).unlink()
        (self.root / "order.py").write_text("changed")
        catalog = knowledge.index(self.root)
        for title, scope, expected in [("修改订单引用", None, []), ("修改订单重试", ["order.py"], [spec["id"]]),
                                       (f"按 {row['id']} 修改订单重试", None, [spec["id"]])]:
            with self.subTest(title=title):
                pending, _ = knowledge.review_candidates(self.root, catalog, title, before, scope, [], "")
                self.assertNotIn(row["id"], pending)
                self.assertEqual([item["id"] for item in knowledge.outstanding(catalog, pending)], expected)

    def test_review_unknown_baseline_considers_named_entries_only(self):
        (self.root / "inventory.py").write_text("v1")
        row = self.add("订单重试", "一次", related_paths=["order.py"])
        other = self.add("库存扣减", "订单重试后扣减库存，避免超卖", related_paths=["inventory.py"])
        unknown = json.dumps({"entries": {}, "paths": {}, "unknown": True})
        catalog = knowledge.index(self.root)
        pending, _ = knowledge.review_candidates(self.root, catalog, "检查订单重试", unknown, None, [], "")
        self.assertEqual(knowledge.outstanding(catalog, pending), [{"id": row["id"], "title": "订单重试"}])
        self.assertNotIn(other["id"], pending)
        pending, warning = knowledge.review_candidates(self.root, catalog, "整理文档目录", unknown, None, [], "")
        self.assertEqual((pending, warning), ({}, ""))

    def test_review_detects_changes_through_unresolved_root(self):
        row = self.add("订单重试", "一次", related_paths=["order.py"])
        with tempfile.TemporaryDirectory() as folder:
            alias = Path(folder) / "alias"
            try:
                alias.symlink_to(self.root, target_is_directory=True)
            except OSError:
                self.skipTest("symlinks unavailable")
            before = knowledge.review_baseline(alias)
            self.assertIsNotNone(json.loads(before)["paths"]["order.py"])
            (self.root / "order.py").write_text("changed")
            pending, _ = knowledge.review_candidates(
                alias, knowledge.index(alias), "修改订单重试", before, None, [], "",
            )
            self.assertIn(row["id"], pending)

    def test_kind_check_resolves_through_changed_directory(self):
        (self.root / "src").mkdir()
        (self.root / "src/report.py").write_text("v1")
        row = self.add("发布步骤", "步骤一", "runbook", related_paths=["src/report.py"])
        before = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "更新部署流程", before, ["src"], [], "",
        )
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [{"kind": "runbook"}])
        self.add("发布步骤", "步骤二", "runbook", entry_id=row["id"], revision=row["revision"])
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [])

    def test_review_rejects_invalid_changed_paths_for_cosmetic_title(self):
        before = knowledge.review_baseline(self.root)
        with self.assertRaises(ValueError):
            knowledge.review_candidates(
                self.root, knowledge.index(self.root), "修复错别字", before, [".git/config"], [], "",
            )

    def test_unknown_baseline_has_no_path_only_hint(self):
        self.add("订单重试", "一次", related_paths=["order.py"])
        unknown = json.dumps({"entries": {}, "paths": {}, "unknown": True})
        pending, warning = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "重构模块", unknown, ["order.py"], [], "",
        )
        self.assertEqual((pending, warning), ({}, ""))

    def test_review_explicit_empty_changed_paths_skips_named_deletion(self):
        row = self.add("订单重试", "一次", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        (self.root / row["path"]).unlink()
        catalog = knowledge.index(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, catalog, "修改订单重试", before, [], [], "",
        )
        self.assertNotIn(row["id"], pending)

    def test_changed_path_rejects_windows_separators_and_drive_relative(self):
        with patch.object(knowledge, "_WINDOWS", True):
            for path in ("dir\\file.py", "c:order.py", "C:order.py", "assets/icon.", "dir /a"):
                with self.subTest(path=path):
                    with self.assertRaises(ValueError):
                        knowledge._changed_path(path)
        if os.name != "nt":
            self.assertEqual(knowledge._changed_path("c:order.py"), "c:order.py")
            self.assertEqual(knowledge._changed_path("assets/icon."), "assets/icon.")

    def test_case_probe_handles_dangling_symlink_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            try:
                (Path(directory) / "Broken").symlink_to(Path(directory) / "missing-target")
            except OSError:
                self.skipTest("symlinks unavailable")
            self.assertEqual(knowledge._probe_case_insensitive(Path(directory)),
                             knowledge._probe_case_insensitive(self.root))

    def test_case_insensitive_probes_volume_without_cased_path_components(self):
        knowledge._case_insensitive.cache_clear()
        try:
            with tempfile.TemporaryDirectory() as directory:
                probed = knowledge._probe_case_insensitive(Path(directory))
                self.assertIsNotNone(probed)
                self.assertFalse(any(path.name.startswith(".LucidProbe") for path in Path(directory).iterdir()))
            for value in (True, False):
                knowledge._case_insensitive.cache_clear()
                with patch.object(knowledge, "_probe_case_insensitive", return_value=value):
                    self.assertEqual(knowledge._case_insensitive("/123/456"), value)
            for value in (True, False):
                knowledge._case_insensitive.cache_clear()
                with patch.object(knowledge, "_probe_case_insensitive", return_value=None):
                    with patch.object(knowledge, "_WINDOWS", value):
                        self.assertEqual(knowledge._case_insensitive("/123/456"), value)
        finally:
            knowledge._case_insensitive.cache_clear()

    def test_review_ignores_common_negated_changes(self):
        row = self.add("订单重试", "一次", "spec", related_paths=["order.py"])
        quota = self.add("Quota", "默认 30", "spec", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        catalog = knowledge.index(self.root)
        for proof in (
            "不要修改订单重试", "未作任何修改，订单重试保持原样", "没有修改订单重试",
            "不需要修改订单重试", "无须修改订单重试", "不必修改订单重试", "不作修改订单重试",
            "不应修改订单重试", "没修改订单重试", "未对订单重试作任何修改",
            "避免修改订单重试", "不予调整订单重试",
        ):
            with self.subTest(proof=proof):
                pending, _ = knowledge.review_candidates(self.root, catalog, "检查结算", before, None, [], proof)
                self.assertEqual(knowledge.outstanding(catalog, pending), [])
        for proof in ("修改订单重试", "不得不修改订单重试"):
            with self.subTest(proof=proof):
                pending, _ = knowledge.review_candidates(self.root, catalog, "检查结算", before, None, [], proof)
                self.assertEqual(knowledge.outstanding(catalog, pending), [{"id": row["id"], "title": "订单重试"}])
        for proof in ("Do not change quota", "No change to quota", "Don't change quota", "cannot change quota",
                      "never change quota"):
            with self.subTest(proof=proof):
                pending, _ = knowledge.review_candidates(self.root, catalog, "检查结算", before, None, [], proof)
                self.assertEqual(knowledge.outstanding(catalog, pending), [])
        pending, _ = knowledge.review_candidates(self.root, catalog, "检查结算", before, [], [], "Change quota to 5")
        self.assertEqual(knowledge.outstanding(catalog, pending),
                         [{"id": quota["id"], "title": "Quota", "targets": ["5"]}])

    def test_affirmed_ignores_extended_negations(self):
        for text in ("Don't change quota", "cannot change quota", "never change quota",
                     "未对订单重试作任何修改", "避免修改订单重试", "不予调整订单重试", "无需作出任何修改",
                     "Do not update quota", "No update to quota", "Did not add quota rule",
                     "doesn't change quota", "won't change quota", "can't change quota",
                     "without changing quota", "Avoid changing quota", "without modifying quota",
                     "never modifies quota", "avoid adding quota", "需要修改配额吗？", "Change quota?",
                     "无需针对订单重试作出任何修改", "没有针对配额作任何调整", "不需要再对订单重试作调整"):
            with self.subTest(text=text):
                self.assertEqual(knowledge._affirmed(text), [])
        for text in ("不得不修改订单重试", "不能不修改订单重试", "未通过验证时修改重试次数",
                     "不仅修改订单重试还调整配额"):
            with self.subTest(text=text):
                self.assertTrue(knowledge._affirmed(text))
        self.assertEqual(knowledge._affirmed("修改订单重试并无需修改界面"), ["修改订单重试"])
        self.assertEqual(knowledge._affirmed("Do not change quota. Update retry count."), ["Update retry count"])

    def test_review_ignores_question_verification(self):
        self.add("订单重试", "一次", "spec", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "检查结算", before, None, [], "需要调整订单重试吗？",
        )
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [])

    def test_policy_change_with_named_kind_does_not_add_spec_fallback(self):
        before = knowledge.review_baseline(self.root)
        catalog = knowledge.index(self.root)
        for clause, kind in (("更新部署流程从 3 步改为 5 步", "runbook"),
                             ("调整架构决策从单体改为微服务", "adr")):
            with self.subTest(clause=clause):
                pending, _ = knowledge.review_candidates(self.root, catalog, "修复导出", before, None, [], clause)
                self.assertEqual(knowledge.outstanding(catalog, pending), [{"kind": kind}])

    def test_numeric_target_is_extracted_for_direct_change_forms(self):
        plan = self.add("订单配额", "默认 30", "spec", related_paths=["plan.py"])
        quota = self.add("Quota", "默认 30", "spec", related_paths=["quota.py"])
        local = self.add("配额", "默认 30", "spec", related_paths=["quota_cn.py"])
        before = knowledge.review_baseline(self.root)
        catalog = knowledge.index(self.root)
        for path, proof, item, target in (
            ("plan.py", "将订单配额改为 20", plan, "20"),
            ("quota_cn.py", "配额设为 20", local, "20"),
            ("quota.py", "Change quota to 500", quota, "500"),
            ("quota.py", "Set quota to 500", quota, "500"),
            ("quota.py", "Raise quota to 500", quota, "500"),
        ):
            with self.subTest(proof=proof):
                pending, _ = knowledge.review_candidates(self.root, catalog, "修复导出", before, [path], [], proof)
                self.assertEqual(knowledge.outstanding(catalog, pending),
                                 [{"id": item["id"], "title": item["title"], "targets": [target]}])

    def test_review_policy_clause_keeps_named_kind_with_modifiers(self):
        before = knowledge.review_baseline(self.root)
        catalog = knowledge.index(self.root)
        for title in ("请在发布前更新部署流程", "按需更新部署流程"):
            with self.subTest(title=title):
                pending, _ = knowledge.review_candidates(self.root, catalog, title, before, None, [], "")
                self.assertEqual(knowledge.outstanding(catalog, pending), [{"kind": "runbook"}])
                self.add("部署流程", "步骤一", "runbook")
                self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [])

    def test_policy_plural_keywords_are_recognized(self):
        for clause, title, content in (
            ("Update quotas to 500", "Quota", "500"),
            ("Update retentions to 90 days", "Retention", "90"),
            ("Change expirations to 30", "Expiration", "30"),
        ):
            with self.subTest(clause=clause):
                before = knowledge.review_baseline(self.root)
                pending, _ = knowledge.review_candidates(
                    self.root, knowledge.index(self.root), clause, before, None, [], "",
                )
                self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [{"kind": "spec"}])
                self.add(title, content, "spec", related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [])

    def test_review_recognizes_inflected_and_chinese_change_verbs(self):
        cases = [
            ("Updated quota policy", "Quota", "5 per day", ""),
            ("Added quota rule", "Quota", "5 per day", ""),
            ("Removed retry limit", "Retry limit", "3 attempts", ""),
            ("Increased quota to 500", "Quota", "500", "500"),
            ("Sets quota to 500", "Quota", "500", "500"),
            ("Adjust quota to 500", "Quota", "500", "500"),
            ("设置配额为 20", "配额", "20", "20"),
            ("把配额设置为 20", "配额", "20", "20"),
            ("配额改到 20", "配额", "20", "20"),
            ("把配额调成 20", "配额", "20", "20"),
            ("添加配额规则", "配额规则", "每日 5 次", ""),
            ("删除配额规则", "配额规则", "每日 5 次", ""),
            ("增加配额", "配额", "每日 5 次", ""),
            ("将配额调整到 20", "配额", "20", "20"),
            ("配额从 30 调整到 20", "配额", "20", "20"),
            ("修改配额为 20", "配额", "20", "20"),
            ("默认重试次数由 3 调整到 5", "默认重试次数", "5", "5"),
            ("配额变为 20", "配额", "20", "20"),
            ("配额从 30 变成 20", "配额", "20", "20"),
            ("配额从 30 变为 20", "配额", "20", "20"),
        ]
        for clause, title, content, target in cases:
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, None, [], "",
                )
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [{"kind": "spec"}])
                knowledge.upsert(root, root.parent / "lock", "spec", title, content,
                                 related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])
                if target:
                    self.assertEqual(pending["spec"]["checks"]["spec"]["target"], target)

    def test_review_matches_plural_titles_and_units(self):
        cases = [
            ("Change quota to 500", "Quotas", "默认 30", "500", "500"),
            ("Change quota from 100 users to 200 users", "Quota", "100 users", "200 users", "200"),
            ("Set quota to 5 per day", "Quota", "默认 3", "5", "5"),
            ("Update quota to 5 each day", "Quota", "默认 3", "5", "5"),
            ("Increase quota to at least 500", "Quota", "100", "500", "500"),
            ("Increase quota up to 500", "Quota", "100", "500", "500"),
        ]
        for clause, title, old, new, target in cases:
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, None, [], "",
                )
                self.assertEqual(pending["spec"]["checks"]["spec"]["target"], target)
                row = knowledge.upsert(root, root.parent / "lock", "spec", title, old,
                                       related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [{"kind": "spec"}])
                knowledge.upsert(root, root.parent / "lock", "spec", title, new,
                                 related_paths=["order.py"], entry_id=row["id"], revision=row["revision"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_review_downstream_scenario_matches_plural_title_terms(self):
        self.add("Quota", "default 30", "spec", related_paths=["quota.py"])
        scenario = self.add("Checkout flow", "quota flow retry", related_paths=["quota.py"])
        before = knowledge.review_baseline(self.root)
        (self.root / "quota.py").write_text("changed")
        catalog = knowledge.index(self.root)
        for title in ("Modify quota flow", "Modify quotas flows", "Modify quota flows", "Modify quotas flow"):
            with self.subTest(title=title):
                pending, _ = knowledge.review_candidates(
                    self.root, catalog, title, before, ["quota.py"], [], "",
                )
                self.assertIn(scenario["id"], pending)

    def test_review_does_not_treat_bare_to_number_as_policy_change(self):
        for title in ("Upgrade to 2.0", "Migrate docs to 2025 edition", "Add link to 3 docs"):
            with self.subTest(title=title):
                root = self.fresh_forest()
                pending, warning = knowledge.review_candidates(
                    root, knowledge.index(root), title, knowledge.review_baseline(root), None, [], "",
                )
                self.assertEqual(pending, {})
                self.assertEqual(warning, "")

    def test_affirmed_handles_negated_verbs_questions_urls_and_conjunctions(self):
        for text in ("Do not set quota to 500", "never reset counters", "without raising the limit",
                     "Do not increase quota", "Don't raise the quota", "Avoid reducing quota",
                     "无需新增配额规则", "不要将配额设为 20", "无需更新配额", "不得将配额设成 20"):
            with self.subTest(text=text):
                self.assertEqual(knowledge._affirmed(text), [])
        self.assertTrue(knowledge._affirmed("不得不设置配额为 20"))
        self.assertEqual(knowledge._affirmed("修改订单重试 https://example.com/items?limit=10"),
                         ["修改订单重试 https://example.com/items?limit=10"])
        self.assertEqual(knowledge._affirmed("修改 https://example.com/api ?"),
                         ["修改 https://example.com/api ?"])
        self.assertEqual(knowledge._affirmed("Change quota https://example.com/api ? Update retry count."),
                         ["Change quota https://example.com/api ?", "Update retry count"])
        self.assertEqual(knowledge._affirmed("Change quota? Update retry count."), ["Update retry count"])
        self.assertEqual(knowledge._affirmed("需要调整订单重试吗？同时更新配额"), ["同时更新配额"])
        for text, expected in (
            ("Do not change quota but update retry count", ["update retry count"]),
            ("Do not change quota and update retry count", ["update retry count"]),
            ("No change to quota while updating retry count", ["updating retry count"]),
        ):
            with self.subTest(text=text):
                self.assertEqual(knowledge._affirmed(text), expected)

    def test_case_probe_continues_after_stat_error(self):
        real_lstat = os.lstat
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "Alpha").write_text("a")
            (Path(directory) / "Beta").write_text("b")
            def lstat(path, *args, **kwargs):
                calls.append(Path(path).name)
                if Path(path).name.casefold() == "alpha":
                    raise OSError("denied")
                return real_lstat(path, *args, **kwargs)
            with patch.object(knowledge.os, "lstat", side_effect=lstat):
                probed = knowledge._probe_case_insensitive(Path(directory))
            self.assertIsNotNone(probed)
            self.assertTrue(any(name.casefold() == "beta" for name in calls))
            self.assertEqual(probed, knowledge._probe_case_insensitive(self.root))

    def test_review_finds_existing_plural_subjects_and_titles(self):
        token = self.add("Session Token", "有效期 30 分钟", "spec", related_paths=["order.py"])
        quota = self.add("Quota", "默认 30", "spec", related_paths=["quota.py"])
        before = knowledge.review_baseline(self.root)
        (self.root / "order.py").write_text("changed")
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "Update session tokens", before, None, [], "",
        )
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending),
                         [{"id": token["id"], "title": "Session Token"}])
        (self.root / "order.py").write_text("def restore_order(): pass\n")
        (self.root / "quota.py").write_text("changed")
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "Update quotas", before, None, [], "",
        )
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending),
                         [{"id": quota["id"], "title": "Quota"}])

    def test_singular_handles_es_and_irregular_plurals(self):
        cases = [
            ("quotas", "quota"), ("policies", "policy"), ("statuses", "status"),
            ("addresses", "address"), ("classes", "class"), ("processes", "process"),
            ("batches", "batch"), ("boxes", "box"), ("businesses", "business"),
            ("movies", "movie"), ("analyses", "analysis"), ("analysis", "analysis"),
            ("news", "news"), ("buses", "bus"), ("lenses", "lens"), ("sizes", "size"),
            ("cases", "case"), ("alias", "alias"), ("alias", "alias"), ("aliases", "alias"),
            ("lens", "lens"), ("lenses", "lens"), ("bias", "bias"), ("biases", "bias"),
            ("quiz", "quiz"), ("quizzes", "quiz"), ("lens", "lens"), ("status", "status"),
        ]
        for term, expected in cases:
            with self.subTest(term=term):
                self.assertEqual(knowledge._singular(term), expected)
        for singular, plural in (
            ("quiz", "quizzes"), ("analysis", "analyses"), ("alias", "aliases"),
            ("lens", "lenses"), ("status", "statuses"), ("policy", "policies"),
            ("quota", "quotas"), ("series", "series"), ("cookie", "cookies"),
        ):
            with self.subTest(singular=singular):
                self.assertEqual(knowledge._plural(singular), plural)
        for query, label in (
            ("update lenses quota to 20", "lens"),
            ("update analysis quotas", "analysis"),
            ("将 aliases 的配额改为 20", "alias"),
        ):
            with self.subTest(query=query, label=label):
                self.assertTrue(knowledge._mentions_label(query, label))
        status = self.add("Status", "正常", "spec", related_paths=["order.py"])
        lens = self.add("Lens", "默认 5", "spec", related_paths=["order.py"])
        catalog = knowledge.index(self.root)
        for term in ("status", "statuses"):
            with self.subTest(match=term):
                self.assertEqual(knowledge._matching_entries(catalog, "spec", (term,), set()), {status["id"]})
        for term in ("lens", "lenses"):
            with self.subTest(match=term):
                self.assertEqual(knowledge._matching_entries(catalog, "spec", (term,), set()), {lens["id"]})

    def test_policy_subject_keeps_words_containing_de_and_polite_prefixes(self):
        cases = [
            ("请帮我将配额改为 20", "配额", "20"),
            ("麻烦您将配额改为 20", "配额", "20"),
            ("将目的地址的配额改为 10", "目的地址", "10"),
        ]
        for clause, title, target in cases:
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, None, [], "",
                )
                self.assertEqual(pending["spec"]["checks"]["spec"]["target"], target)
                body = "配额 10 分钟" if title == "目的地址" else target
                knowledge.upsert(root, root.parent / "lock", "spec", title, body, related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])
        root = self.fresh_forest()
        pending, _ = knowledge.review_candidates(
            root, knowledge.index(root), "将对话页的保留期改为 7 天",
            knowledge.review_baseline(root), None, [], "",
        )
        self.assertIn("对话", pending["spec"]["checks"]["spec"]["terms"])
        knowledge.upsert(root, root.parent / "lock", "spec", "对话页", "7 天", related_paths=["order.py"])
        self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_review_accepts_setting_gerund_and_ignores_lower_nouns(self):
        for text in ("Setting retention to 7 days", "Setting the quota to 20",
                     "Setting the default quota to 20", "SETTING max retries to 5",
                     "Setting order timeout to 30", "Setting up the quota to 20",
                     "Setting up the rate limit to 100", "Setting the quota up to 20",
                     "Setting the quota down to 30 days", "Setting the 30-day retention to 60"):
            with self.subTest(text=text):
                self.assertTrue(knowledge.CHANGE.search(text))
        self.assertFalse(knowledge.CHANGE.search("Setting up to 5 users"))
        signals = knowledge._policy_signals(["Setting retention to 7 days"])
        self.assertEqual([key[1] for key in signals["spec"]], ["7"])
        for text in ("Lower limits to 5", "Lowering limits", "Lowered limits to 5", "Lower quota to 20",
                     "Lowers limits for free tier", "lowers limits", "Lower limits for free tier to 5",
                     "Lower level limits to 5", "Lower limit for free tier to 5"):
            with self.subTest(text=text):
                self.assertTrue(knowledge.CHANGE.search(text))
        for text in ("Check lower-level module", "Check lower limits", "Check default settings",
                     "Check current setting", "Update default settings", "Check lower limits for free tier"):
            with self.subTest(text=text):
                expected = text.startswith("Update")
                self.assertEqual(bool(knowledge.CHANGE.search(text)), expected)

    def test_policy_subject_keeps_words_starting_like_connectors(self):
        for clause, word in (("修改还款配额", "还款"), ("更新还原配额", "还原"),
                             ("修改并行配额", "并行"), ("修改并集配额", "并集"),
                             ("修改还清配额", "还清"), ("修改并发配额", "并发")):
            with self.subTest(clause=clause):
                signals = knowledge._policy_signals([clause])
                terms = next(iter(signals["spec"]))[0]
                self.assertIn(word, terms)
                self.assertIn("配额", terms)
        root = self.fresh_forest()
        before = knowledge.review_baseline(root)
        pending, _ = knowledge.review_candidates(
            root, knowledge.index(root), "修改还款配额", before, ["order.py"], [], "",
        )
        knowledge.upsert(root, root.parent / "lock", "spec", "登录配额", "5",
                         related_paths=["order.py"])
        self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [{"kind": "spec"}])

    def test_policy_subject_strips_leading_connectors_after_comma(self):
        cases = [
            ("无需修改旧接口，而且更新配额", "配额", ""),
            ("无需修改旧接口，同时更新配额", "配额", ""),
            ("无需修改旧接口，但需要更新配额", "配额", ""),
            ("Do not change limits, but update quota to 200", "Quota", "200"),
        ]
        for clause, title, target in cases:
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, None, [], "",
                )
                check = pending["spec"]["checks"]["spec"]
                self.assertEqual(check["target"], target)
                self.assertNotIn("而且", check["terms"])
                self.assertNotIn("同时", check["terms"])
                self.assertNotIn("but", check["terms"])
                knowledge.upsert(root, root.parent / "lock", "spec", title, target or "5",
                                 related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_policy_subjects_strip_connector_auxiliaries_and_keep_real_words(self):
        for clause, target in (("同时需要更新配额为 20", "20"),
                               ("而且要把配额改为 20", "20"),
                               ("修改并发布配额", "")):
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, None, [], "",
                )
                check = pending["spec"]["checks"]["spec"]
                self.assertEqual(check["target"], target)
                self.assertEqual(check["terms"], ("配额",))
                knowledge.upsert(root, root.parent / "lock", "spec", "配额", target or "5",
                                 related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])
        for clause, word in (("修改同时配额", "同时"), ("修改统一配额", "统一")):
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, None, [], "",
                )
                self.assertIn(word, pending["spec"]["checks"]["spec"]["terms"])
                knowledge.upsert(root, root.parent / "lock", "spec", "配额", "5",
                                 related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [{"kind": "spec"}])
                knowledge.upsert(root, root.parent / "lock", "spec", f"{word}配额", "5",
                                 related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_thousands_separators_and_quoted_setting_targets(self):
        root = self.fresh_forest()
        before = knowledge.review_baseline(root)
        pending, _ = knowledge.review_candidates(
            root, knowledge.index(root), "配额从 1,000 改为 2,000", before, None, [], "",
        )
        self.assertEqual(pending["spec"]["checks"]["spec"]["target"], "2000")
        knowledge.upsert(root, root.parent / "lock", "spec", "配额", "2,000", related_paths=["order.py"])
        self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])
        for clause in ("Setting `quota` to 20", "Setting the `quota` to 20", 'setting "quota" to 20'):
            with self.subTest(clause=clause):
                signals = knowledge._policy_signals([clause])
                self.assertEqual([key[1] for key in signals["spec"]], ["20"])

    def test_urls_with_nested_queries_keep_their_colons(self):
        for text in ("https://example.com/?redirect=https://other.com/修改配额",
                     "https://example.com/?at=12:30"):
            with self.subTest(text=text):
                self.assertEqual(knowledge._mask_urls(f"见 {text} 结束"), "见   结束")
        root = self.fresh_forest()
        pending, warning = knowledge.review_candidates(
            root, knowledge.index(root), "检查结算", knowledge.review_baseline(root),
            None, [], "已核对 https://example.com/?redirect=https://other.com/修改配额 通过",
        )
        self.assertEqual((pending, warning), ({}, ""))
        pending, warning = knowledge.review_candidates(
            root, knowledge.index(root), "检查结算", knowledge.review_baseline(root),
            None, [], "已核对 https://example.com/?at=12:30 通过",
        )
        self.assertEqual((pending, warning), ({}, ""))

    def test_url_trailing_punctuation_does_not_merge_clauses(self):
        cases = [
            ("Do not change quota at https://example.com/a. Update retry count", ["Update retry count"]),
            ("无需修改旧接口 https://example.com/a,更新配额规则", ["更新配额规则"]),
            ("无需修改旧接口 https://example.com/a)更新配额规则", ["更新配额规则"]),
            ("Do not change quota (see https://example.com/a), update retry count", ["update retry count"]),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(knowledge._affirmed(text), expected)
        for text in ("无需并行更新配额", "无需并发更新配额", "不得并行修改配额",
                     "无需只更新配额", "无需仅更新配额"):
            with self.subTest(text=text):
                parts = knowledge._affirmed(text)
                self.assertFalse(any(knowledge.CHANGE.search(part) for part in parts), parts)
                root = self.fresh_forest()
                pending, warning = knowledge.review_candidates(
                    root, knowledge.index(root), "检查结算", knowledge.review_baseline(root),
                    None, [], text,
                )
                self.assertEqual((pending, warning), ({}, ""))

    def test_policy_subjects_strip_plain_connectors_modals_and_parallel_verbs(self):
        for clause, title, target in (("而且配额改为 20", "配额", "20"),
                                      ("然而配额改为 20", "配额", "20"),
                                      ("而是配额改为 20", "配额", "20"),
                                      ("应当将配额改为 20", "配额", "20"),
                                      ("仍需将配额改为 20", "配额", "20"),
                                      ("还需将配额改为 20", "配额", "20"),
                                      ("已经更新配额为 20", "配额", "20"),
                                      ("已把配额改为 20", "配额", "20"),
                                      ("并行更新配额为 20", "配额", "20"),
                                      ("并发修改配额规则", "配额", ""),
                                      ("并行将配额改为 20", "配额", "20"),
                                      ("Must update quota to 20", "Quota", "20"),
                                      ("should update quota to 20", "Quota", "20"),
                                      ("We should update quota to 20", "Quota", "20"),
                                      ("Need to update quota to 20", "Quota", "20"),
                                      ("Please update quota to 20", "Quota", "20")):
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, None, [], "",
                )
                check = pending["spec"]["checks"]["spec"]
                self.assertEqual(check["terms"], (title.lower(),))
                self.assertEqual(check["target"], target)
                knowledge.upsert(root, root.parent / "lock", "spec", title, target or "5",
                                 related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])
        self.assertIn("并行", next(iter(knowledge._policy_signals(["并行配额改为 20"])["spec"]))[0])

    def test_cjk_path_query_is_masked_and_setting_accepts_qualifiers(self):
        self.assertEqual(knowledge._affirmed("验证 https://example.com/订单?修改配额=1 通过"),
                         ["验证 https://example.com/订单?修改配额=1 通过"])
        self.assertEqual(knowledge._mask_urls("https://example.com/订单?修改配额=1"), " ")
        root = self.fresh_forest()
        pending, warning = knowledge.review_candidates(
            root, knowledge.index(root), "检查结算", knowledge.review_baseline(root),
            None, [], "验证 https://example.com/订单?修改配额=1 通过",
        )
        self.assertEqual((pending, warning), ({}, ""))
        for clause in ("Setting `quota` to at most 20", "Setting the `quota` to at most 20",
                       "Setting quota to no more than 20"):
            with self.subTest(clause=clause):
                self.assertIsNotNone(knowledge.CHANGE.search(clause))
                self.assertEqual([key[1] for key in knowledge._policy_signals([clause])["spec"]], ["20"])

    def test_full_width_comma_thousands_are_normalized(self):
        signals = knowledge._policy_signals(["配额从 1，000 改为 2，000"])
        self.assertEqual(next(iter(signals["spec"]))[1], "2000")
        self.assertEqual(next(iter(signals["spec"]))[0], ("配额",))
        self.assertEqual(knowledge._numbers({"title": "配额", "content": "1，000 到 2，000"}),
                         {"1000", "2000"})
        root = self.fresh_forest()
        before = knowledge.review_baseline(root)
        pending, _ = knowledge.review_candidates(
            root, knowledge.index(root), "配额从 1，000 改为 2，000", before, None, [], "",
        )
        self.assertEqual(pending["spec"]["checks"]["spec"]["target"], "2000")
        knowledge.upsert(root, root.parent / "lock", "spec", "配额", "2，000", related_paths=["order.py"])
        self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_validate_changed_paths_treats_string_as_one_path(self):
        calls = []
        with patch.object(knowledge, "_changed_path", side_effect=calls.append):
            knowledge.validate_changed_paths("src/app.py")
        self.assertEqual(calls, ["src/app.py"])
        with self.assertRaises(ValueError):
            knowledge.validate_changed_paths("../x")

    def test_urls_with_multiple_cjk_segments_and_fragments(self):
        for url in ("https://example.com/订单/确认?x=1", "https://example.com/订单#新增配额"):
            with self.subTest(url=url):
                self.assertEqual(knowledge._mask_urls(url), " ")
                self.assertEqual(knowledge._mask_urls(f"见 {url} 结束"), "见   结束")
        self.assertEqual(knowledge._affirmed("不要修改 https://example.com/订单/确认?x=1 新增配额"), [])
        verifications = ("验证 https://example.com/订单/确认?修改配额=1 通过",
                         "验证 https://example.com/订单#新增配额 通过")
        for verification in verifications:
            with self.subTest(verification=verification):
                root = self.fresh_forest()
                pending, warning = knowledge.review_candidates(
                    root, knowledge.index(root), "检查结算", knowledge.review_baseline(root),
                    None, [], verification,
                )
                self.assertEqual((pending, warning), ({}, ""))

    def test_question_after_filename_is_not_glued_as_url(self):
        for text in ("需要调整订单配额 order.py?", "Should we adjust quota.py?"):
            with self.subTest(text=text):
                self.assertEqual(knowledge._affirmed(text), [])
        root = self.fresh_forest()
        pending, warning = knowledge.review_candidates(
            root, knowledge.index(root), "需要调整订单配额 order.py?", knowledge.review_baseline(root),
            None, [], "",
        )
        self.assertEqual((pending, warning), ({}, ""))

    def test_full_width_paren_and_colon_boundaries(self):
        cases = [
            ("不要修改旧接口（已确认）新增配额规则", ["新增配额规则"]),
            ("无需修改旧接口（见 #12）更新配额", ["更新配额"]),
            ("（不要修改旧接口）新增配额规则", ["新增配额规则"]),
            ("无需修改旧接口：更新配额", ["更新配额"]),
            ("不修改旧接口仅更新配额规则", ["更新配额规则"]),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(knowledge._affirmed(text), expected)

    def test_modals_after_subject_and_leading_only_prepositions(self):
        for clause, title in (("配额应当改为 20", "配额"),
                              ("配额必须改为 20", "配额"),
                              ("配额应该改为 20", "配额"),
                              ("配额已经改为 20", "配额"),
                              ("Quota should be updated to 20", "Quota"),
                              ("The quota must be set to 20", "Quota"),
                              ("仅将配额改为 20", "配额"),
                              ("只将配额改为 20", "配额"),
                              ("仅需要将配额改为 20", "配额")):
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, None, [], "",
                )
                check = pending["spec"]["checks"]["spec"]
                self.assertEqual(check["terms"], (title.lower(),))
                self.assertEqual(check["target"], "20")
                knowledge.upsert(root, root.parent / "lock", "spec", title, "20", related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])
        root = self.fresh_forest()
        before = knowledge.review_baseline(root)
        pending, _ = knowledge.review_candidates(
            root, knowledge.index(root), "仅把订单的配额改为 20", before, None, [], "",
        )
        self.assertEqual(pending["spec"]["checks"]["spec"]["terms"], ("订单", "配额"))
        knowledge.upsert(root, root.parent / "lock", "spec", "订单配额", "20", related_paths=["order.py"])
        self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_de_before_ascii_identifier_and_nul_text(self):
        for clause, terms in (("将订单的 API 配额改为 20", ("api", "订单", "配额")),
                              ("用户的 ID 上限改为 10", ("id", "上限")),
                              ("把默认的 retry 次数改为 5", ("retry", "次数", "默认"))):
            with self.subTest(clause=clause):
                signals = knowledge._policy_signals([clause])
                self.assertEqual(next(iter(signals["spec"]))[0], terms)
        self.assertEqual(knowledge._affirmed("\x000\x00"), ["\ufffd0\ufffd"])
        self.assertEqual(knowledge._affirmed("修改配额 \x005\x00"), ["修改配额 \ufffd5\ufffd"])
        root = self.fresh_forest()
        pending, warning = knowledge.review_candidates(
            root, knowledge.index(root), "检查结算", knowledge.review_baseline(root),
            None, [], "\x000\x00",
        )
        self.assertEqual((pending, warning), ({}, ""))

    def test_review_candidates_accepts_string_changed_paths(self):
        row = self.add("订单重试", "一次", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        pending, warning = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "修改订单重试", before, "order.py", [], "",
        )
        self.assertEqual(warning, "")
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending),
                         [{"id": row["id"], "title": "订单重试"}])

    def test_search_matches_plural_and_singular_words(self):
        root = self.fresh_forest()
        row = knowledge.upsert(root, root.parent / "lock", "spec", "Quotas",
                               "Update quotas when limits change", related_paths=["order.py"])
        for query in ("Update quota", "Update quotas", "调整quota配置"):
            with self.subTest(query=query):
                hits = knowledge.search(root, query, [], [], [])
                self.assertEqual([hit["id"] for hit in hits["knowledge"]], [row["id"]])

    def test_review_matches_mixed_spacing_in_titles(self):
        root = self.fresh_forest()
        lock = root.parent / "lock"
        spaced = knowledge.upsert(root, lock, "spec", "API 配额", "默认 30", related_paths=["order.py"])
        plain = knowledge.upsert(root, lock, "spec", "订单 重试", "一次", related_paths=["order.py"])
        before = knowledge.review_baseline(root)
        (root / "order.py").write_text("changed")
        catalog = knowledge.index(root)
        for title, row in (("修改API配额", spaced), ("修改 API 配额", spaced), ("修改订单重试", plain)):
            with self.subTest(title=title):
                pending, _ = knowledge.review_candidates(
                    root, catalog, title, before, None, [], "",
                )
                self.assertEqual([item["id"] for item in knowledge.outstanding(catalog, pending)], [row["id"]])

    def test_review_recognizes_numeric_step_connectors_and_more_verbs(self):
        root = self.fresh_forest()
        row = knowledge.upsert(root, root.parent / "lock", "spec", "配额", "默认 30", related_paths=["order.py"])
        before = knowledge.review_baseline(root)
        (root / "order.py").write_text("changed")
        catalog = knowledge.index(root)
        for title in ("将配额调整至 20", "将配额改至 20", "将配额设至 20", "将配额调至 20",
                      "将配额降到 20", "将配额提升到 20", "将配额下调至 20"):
            with self.subTest(title=title):
                pending, _ = knowledge.review_candidates(root, catalog, title, before, [], [], "")
                self.assertEqual(knowledge.outstanding(catalog, pending),
                                 [{"id": row["id"], "title": "配额", "targets": ["20"]}])
        pending, _ = knowledge.review_candidates(root, catalog, "Decrease quota to 20", before, [], [], "")
        self.assertIn("spec", pending)

    def test_search_does_not_singularize_whole_multi_word_titles(self):
        root = self.fresh_forest()
        knowledge.upsert(root, root.parent / "lock", "glossary", "Order News",
                         "更新说明", related_paths=["order.py"])
        self.assertEqual(knowledge.search(root, "create order new flow", [], [], []).get("knowledge", []), [])

    def test_negations_with_prepositions_contractions_and_gerunds(self):
        for text in ("不得在测试环境修改配额", "未在本次提交修改配额", "不要通过修改配额解决",
                     "Quota isn't changed", "Quota hasn't been changed", "We haven't modified quota",
                     "Quota wasn't changed", "Needn't change quota", "Avoiding modifying quota"):
            with self.subTest(text=text):
                parts = knowledge._affirmed(text)
                self.assertFalse(any(knowledge.CHANGE.search(part) for part in parts), parts)
        root = self.fresh_forest()
        pending, warning = knowledge.review_candidates(
            root, knowledge.index(root), "检查结算", knowledge.review_baseline(root),
            None, [], "未在本次提交修改配额",
        )
        self.assertEqual((pending, warning), ({}, ""))

    def test_short_plurals_and_plural_titles_match_both_directions(self):
        self.assertEqual(knowledge._singular("ids"), "id")
        self.assertEqual(knowledge._singular("ties"), "tie")
        self.assertEqual(knowledge._plural("id"), "ids")
        self.assertEqual(knowledge._plural("tie"), "ties")
        root = self.fresh_forest()
        before = knowledge.review_baseline(root)
        pending, _ = knowledge.review_candidates(
            root, knowledge.index(root), "Update IDs quota to 500", before, None, [], "",
        )
        self.assertEqual(pending["spec"]["checks"]["spec"]["terms"], ("id", "quota"))
        knowledge.upsert(root, root.parent / "lock", "spec", "ID quota", "500", related_paths=["order.py"])
        self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])
        for title, query in (("Quotas", "Quota"), ("Quota", "Quotas"), ("Quotas", "Update quota")):
            with self.subTest(title=title, query=query):
                root = self.fresh_forest()
                row = knowledge.upsert(root, root.parent / "lock", "spec", title, "默认 30",
                                       related_paths=["order.py"])
                hits = knowledge.search(root, query, [], [], [])
                self.assertEqual([hit["id"] for hit in hits["knowledge"]], [row["id"]])

    def test_passive_modals_and_english_openers_are_not_subject_terms(self):
        clauses = ("配额将被改为 20", "配额会被改为 20", "配额将被更新为 20",
                   "Quota has been changed to 20", "Quota had been changed to 20",
                   "Quota would have been changed to 20", "Quota needs to be changed to 20",
                   "Quota is required to be changed to 20", "After updating quota to 20",
                   "We have updated quota to 20", "Please ensure quota is updated to 20",
                   "The team updated quota to 20")
        for clause in clauses:
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, None, [], "",
                )
                check = pending["spec"]["checks"]["spec"]
                title = "quota" if clause.isascii() else "配额"
                self.assertEqual(check["terms"], (title,))
                self.assertEqual(check["target"], "20")
                knowledge.upsert(root, root.parent / "lock", "spec",
                                 "Quota" if clause.isascii() else "配额", "20", related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_de_before_digits_and_numeric_prefers_explicit_change_targets(self):
        for clause, terms in (("把默认的 30 天改为 5 天", ("默认",)),
                              ("将订单的 30 天保留期改为 60 天", ("保留", "留期", "订单")),
                              ("把默认的 30 次重试改为 5 次", ("次重", "重试", "默认"))):
            with self.subTest(clause=clause):
                signals = knowledge._policy_signals([clause])
                self.assertEqual(next(iter(signals["spec"]))[0], terms)
        for clause, target in (("为 100 个用户设置配额为 20", "20"),
                               ("为 100 个用户将配额改为 20", "20"),
                               ("考虑到 100 个用户将配额改为 20", "20"),
                               ("修改规则为 100 个用户设置配额为 20", "20")):
            with self.subTest(clause=clause):
                signals = knowledge._policy_signals([clause])
                self.assertEqual(next(iter(signals["spec"]))[1], target)

    def test_compounds_only_need_and_discourse_words(self):
        for text, expected in (("无需修改旧接口只需更新配额", ["更新配额"]),
                               ("无需修改旧接口仅需更新配额", ["更新配额"]),
                               ("无需修改旧接口只须更新配额", ["更新配额"]),
                               ("无需修改旧接口只需要更新配额", ["更新配额"]),
                               ("不要修改旧接口只需调整配额", ["调整配额"])):
            with self.subTest(text=text):
                self.assertEqual(knowledge._affirmed(text), expected)
        for clause in ("仅仅将配额改为 20", "仅仅配额改为 20", "不仅更新配额为 20",
                       "不但更新配额为 20", "不只更新配额为 20"):
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, None, [], "",
                )
                self.assertEqual(pending["spec"]["checks"]["spec"]["terms"], ("配额",))
                knowledge.upsert(root, root.parent / "lock", "spec", "配额", "20", related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_balanced_parentheses_in_urls_are_preserved(self):
        self.assertEqual(knowledge._affirmed("https://example.com/a?x=(1)"),
                         ["https://example.com/a?x=(1)"])
        self.assertEqual(knowledge._affirmed("验证 https://example.com/a(b)"),
                         ["验证 https://example.com/a(b)"])
        self.assertEqual(knowledge._mask_urls("https://example.com/a?x=(1)"), " ")
        self.assertEqual(knowledge._affirmed("无需修改旧接口 https://example.com/a)更新配额规则"),
                         ["更新配额规则"])

    def test_singular_plural_handles_api_ie_and_verb_forms(self):
        cases = [("apis", "api"), ("clis", "cli"), ("taxis", "taxi"), ("kiwis", "kiwi"),
                 ("skis", "ski"), ("calories", "calorie"), ("zombies", "zombie"),
                 ("selfies", "selfie"), ("has", "has"), ("was", "was"),
                 ("does", "does"), ("goes", "goes")]
        for term, expected in cases:
            with self.subTest(term=term):
                self.assertEqual(knowledge._singular(term), expected)
        for singular, plural in (("api", "apis"), ("calorie", "calories"), ("zombie", "zombies")):
            with self.subTest(singular=singular):
                self.assertEqual(knowledge._plural(singular), plural)
        root = self.fresh_forest()
        before = knowledge.review_baseline(root)
        pending, _ = knowledge.review_candidates(
            root, knowledge.index(root), "Update APIs quota to 20", before, None, [], "",
        )
        self.assertEqual(pending["spec"]["checks"]["spec"]["terms"], ("api", "quota"))
        knowledge.upsert(root, root.parent / "lock", "spec", "API quota", "20", related_paths=["order.py"])
        self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])
        for title, query in (("API quota", "Update APIs quota"), ("Calories", "Update calorie")):
            with self.subTest(title=title, query=query):
                root = self.fresh_forest()
                row = knowledge.upsert(root, root.parent / "lock", "spec", title, "默认 30",
                                       related_paths=["order.py"])
                hits = knowledge.search(root, query, [], [], [])
                self.assertEqual([hit["id"] for hit in hits["knowledge"]], [row["id"]])

    def test_numeric_targets_skip_count_classifiers_and_qualifiers(self):
        for clause, target in (("Update quota for more than 100 users to 20", "20"),
                               ("Change quota for at least 5 retries to 10", "10"),
                               ("为 5 次重试设置超时策略为 10", "10"),
                               ("为 30 天的保留期设置配额为 20", "20")):
            with self.subTest(clause=clause):
                signals = knowledge._policy_signals([clause])
                self.assertEqual(next(iter(signals["spec"]))[1], target)

    def test_subject_openers_and_trailing_modifiers_are_not_terms(self):
        for clause, title in (("Quota will be changed to 20 by the team", "Quota"),
                              ("Please make sure quota is set to 20", "Quota"),
                              ("An update to the quota", "Quota"),
                              ("我们的配额改为 20", "配额"),
                              ("请确保将配额改为 20", "配额")):
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, None, [], "",
                )
                check = pending["spec"]["checks"]["spec"]
                self.assertEqual(check["terms"], (title.lower(),))
                knowledge.upsert(root, root.parent / "lock", "spec", title, "20", related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_nested_query_parentheses_with_cjk_are_masked(self):
        verification = "已核对 https://example.com/api?note=(修改配额) 通过"
        self.assertEqual(knowledge._mask_urls(verification), "已核对   通过")
        root = self.fresh_forest()
        pending, warning = knowledge.review_candidates(
            root, knowledge.index(root), "检查结算", knowledge.review_baseline(root),
            None, [], verification,
        )
        self.assertEqual((pending, warning), ({}, ""))

    def test_negative_english_objects_and_chinese_through_phrases(self):
        for text in ("Avoid quota changes", "Do not make any changes to quota",
                     "Quota isn't getting changed", "Quota isn’t changed",
                     "不得通过将配额改为 20 解决", "不得通过反复修改配额解决"):
            with self.subTest(text=text):
                parts = knowledge._affirmed(text)
                self.assertFalse(any(knowledge.CHANGE.search(part) for part in parts), parts)
        self.assertTrue(knowledge._affirmed("未通过验证时修改重试次数"))

    def test_english_negation_gap_keeps_affirmative_and_correlative_changes(self):
        for text in ("Do not forget to update quota to 20", "Don't forget to change the quota to 20",
                     "Do not skip updating quota to 20", "Never forget to update quota to 20",
                     "Avoid forgetting to update quota", "Quota without limit changes to 20",
                     "Not only modify quota to 20 but also update retries"):
            with self.subTest(text=text):
                parts = knowledge._affirmed(text)
                self.assertTrue(any(knowledge.CHANGE.search(part) for part in parts), parts)
        root = self.fresh_forest()
        before = knowledge.review_baseline(root)
        pending, _ = knowledge.review_candidates(
            root, knowledge.index(root), "Do not forget to update quota to 20", before,
            ["order.py"], [], "",
        )
        self.assertEqual(pending["spec"]["checks"]["spec"]["target"], "20")
        knowledge.upsert(root, root.parent / "lock", "spec", "Quota", "20", related_paths=["order.py"])
        self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])
        signals = knowledge._policy_signals(["Not only modify quota to 20 but also update retries"])
        terms, target = next(iter(signals["spec"]))
        self.assertEqual(target, "20")
        self.assertIn("quota", terms)

    def test_chinese_through_temporal_markers_stay_affirmative(self):
        for text in ("未通过验证后修改配额", "未通过测试前修改配额", "未通过验证就修改配额",
                     "未通过验证的情况下修改配额", "未通过验证同时修改配额"):
            with self.subTest(text=text):
                parts = knowledge._affirmed(text)
                self.assertTrue(any(knowledge.CHANGE.search(part) for part in parts), parts)
        self.assertTrue(knowledge._affirmed("未通过验证时修改重试次数"))

    def test_quantifiers_and_leading_modifiers_are_not_terms(self):
        clauses = ("Update all quotas to 20", "Change all quotas to 20", "Set any quota to 20",
                   "Change one quota to 20", "Update both quotas to 20", "Update some quotas to 20",
                   "Change multiple quotas to 20", "将所有配额改为 20", "修改所有配额为 20",
                   "统一将全部配额改为 20", "每个配额改为 20", "明天将配额改为 20",
                   "实现后修改配额为 20", "现在修改配额为 20", "在测试环境修改配额为 20",
                   "用户登录后修改配额为 20", "系统将自动修改配额为 20", "当用户登录时修改配额为 20",
                   "如果超时则修改配额为 20")
        for clause in clauses:
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, ["order.py"], [], "",
                )
                check = pending["spec"]["checks"]["spec"]
                title = "Quota" if clause.isascii() else "配额"
                self.assertEqual(check["terms"], (title.lower(),))
                self.assertEqual(check["target"], "20")
                knowledge.upsert(root, root.parent / "lock", "spec", title, "20", related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_count_tail_and_idiomatic_to_are_stripped(self):
        for clause in ("配额从 100 个用户改为 20 个用户", "将配额从 100 个名额改为 20 个名额"):
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, ["order.py"], [], "",
                )
                check = pending["spec"]["checks"]["spec"]
                self.assertEqual(check["terms"], ("配额",))
                self.assertEqual(check["target"], "20")
                knowledge.upsert(root, root.parent / "lock", "spec", "配额", "20", related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])
        for clause in ("Update quota according to 5 rules", "Change quota due to 3 bugs",
                       "Fix quota next to 2 endpoints", "Update quota related to 4 users"):
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, ["order.py"], [], "",
                )
                check = pending["spec"]["checks"]["spec"]
                self.assertEqual(check["terms"], ("quota",))
                self.assertEqual(check["target"], "")
                knowledge.upsert(root, root.parent / "lock", "spec", "Quota", "20", related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_durable_keyword_boundary_keeps_temporal_prefixes_clean(self):
        for clause, target in (("在测试环境配额改为 20", "20"), ("当用户登录时配额改为 20", "20"),
                               ("未通过验证时配额被修改", ""), ("未通过验证后配额被更新", "")):
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, ["order.py"], [], "",
                )
                check = pending["spec"]["checks"]["spec"]
                self.assertEqual(check["terms"], ("配额",))
                self.assertEqual(check["target"], target)

    def test_agent_roles_modals_and_chinese_connectors_are_stripped(self):
        cases = (
            ("系统自动修改配额为 20", "20", ("配额",)),
            ("系统自动将配额改为 20", "20", ("配额",)),
            ("管理员修改配额为 20", "20", ("配额",)),
            ("定时任务更新配额为 20", "20", ("配额",)),
            ("不修改旧接口但是将配额改为 20", "20", ("配额",)),
            ("不过更新配额", "", ("配额",)),
            ("只是更新配额", "", ("配额",)),
            ("而是更新配额", "", ("配额",)),
            ("不修改旧接口也更新配额", "", ("配额",)),
            ("不修改旧接口仍更新配额", "", ("配额",)),
            ("不修改旧接口都更新配额", "", ("配额",)),
            ("不修改旧接口均更新配额", "", ("配额",)),
            ("不修改旧接口也修改配额规则", "", ("配额",)),
        )
        for clause, target, terms in cases:
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, ["order.py"], [], "",
                )
                check = pending["spec"]["checks"]["spec"]
                self.assertEqual(check["terms"], terms)
                self.assertEqual(check["target"], target)

    def test_chinese_through_clauses_with_later_passive_change_stay_affirmative(self):
        for text in ("未通过验证时配额被修改", "未通过验证后配额被更新", "未通过验证同时配额被修改"):
            with self.subTest(text=text):
                parts = knowledge._affirmed(text)
                self.assertTrue(any(knowledge.CHANGE.search(part) for part in parts), parts)

    def test_quantifiers_before_subject_and_english_count_nouns(self):
        cases = (
            ("将所有用户配额改为 20", "20", ("配额",)),
            ("将所有订单配额改为 20", "20", ("订单", "配额")),
            ("将每个订单配额改为 20", "20", ("订单", "配额")),
            ("Change quota from 100 entries to 200 entries", "200", ("quota",)),
            ("Change quota to 20 entries", "20", ("quota",)),
        )
        for clause, target, terms in cases:
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, ["order.py"], [], "",
                )
                check = pending["spec"]["checks"]["spec"]
                self.assertEqual(check["terms"], terms)
                self.assertEqual(check["target"], target)

    def test_english_negated_without_and_connectors(self):
        for text in ("Do not change quota without a change to quota",
                     "Do not change quota without the need to change quota",
                     "Do not change quota without being able to change quota",
                     "Do not change quota without having to change quota"):
            with self.subTest(text=text):
                self.assertEqual(knowledge._affirmed(text), [])
        for clause in ("Quota without limit changes to 20", "Quota without daily limit changes to 20",
                       "Quota without a limit changes to 20"):
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, ["order.py"], [], "",
                )
                check = pending["spec"]["checks"]["spec"]
                self.assertEqual(check["terms"], ("quota",))
                self.assertEqual(check["target"], "20")
        for text in ("Do not change quota; instead update retries", "Do not change quota instead update retries",
                     "Do not change quota rather update retries", "Do not change quota though update retries"):
            with self.subTest(text=text):
                signals = knowledge._policy_signals(knowledge._affirmed(text))
                terms, _ = next(iter(signals["spec"]))
                self.assertIn("retry", terms)
                self.assertNotIn("instead", terms)
                self.assertNotIn("rather", terms)
                self.assertNotIn("though", terms)

    def test_idiomatic_to_phrases_are_stripped(self):
        for clause in ("Change quota in addition to 3 endpoints", "Change quota as opposed to 3 endpoints",
                       "Change quota in response to 5 events", "Change quota thanks to 3 events",
                       "Change quota according  to 3 endpoints"):
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, ["order.py"], [], "",
                )
                check = pending["spec"]["checks"]["spec"]
                self.assertEqual(check["terms"], ("quota",))
                self.assertEqual(check["target"], "")

    def test_mixed_chinese_english_negation_is_not_affirmative(self):
        for text in ("无需 update quota", "Do not 修改配额", "不要 modify quota", "未 change quota",
                     "无需update配额", "不要modify quota"):
            with self.subTest(text=text):
                self.assertEqual(knowledge._affirmed(text), [])
        root = self.fresh_forest()
        knowledge.upsert(root, root.parent / "lock", "spec", "Quota", "默认 30", related_paths=["order.py"])
        before = knowledge.review_baseline(root)
        pending, _ = knowledge.review_candidates(
            root, knowledge.index(root), "核对重试逻辑", before, [], [], "无需 update quota",
        )
        self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_common_negation_phrases_are_not_affirmative(self):
        for text in ("无修改", "无变更", "无改动", "并无修改", "无任何变更", "无新增配额规则",
                     "未发现需要修改配额", "没有发现修改", "不涉及配额修改", "未涉及修改配额",
                     "不需修改配额", "未有任何修改", "nothing changed", "none changed",
                     "Nothing was changed"):
            with self.subTest(text=text):
                self.assertEqual(knowledge._affirmed(text), [])
        self.assertEqual(knowledge._affirmed("无修改，仅验证"), ["仅验证"])
        root = self.fresh_forest()
        knowledge.upsert(root, root.parent / "lock", "scenario", "订单重试", "一次", related_paths=["order.py"])
        before = knowledge.review_baseline(root)
        pending, _ = knowledge.review_candidates(
            root, knowledge.index(root), "检查订单重试", before, None, [], "无修改，仅验证",
        )
        self.assertEqual(pending, {})
        pending, _ = knowledge.review_candidates(
            root, knowledge.index(root), "修复订单重试", before, None, [], "无新增配额规则",
        )
        self.assertNotIn("spec", pending)

    def test_english_keywords_adjacent_to_chinese_are_recognized(self):
        self.assertTrue(knowledge.CHANGE.search("请fix导出格式"))
        self.assertTrue(knowledge.CHANGE.search("请update quota到100"))
        cases = (("新增quota规则", "spec", ("quota",), ""), ("更新quota", "spec", ("quota",), ""),
                 ("修改retry策略", "spec", ("retry",), ""), ("请fix quota", "spec", ("quota",), ""))
        for clause, kind, terms, target in cases:
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, None, [], "",
                )
                check = pending[kind]["checks"][kind]
                self.assertEqual(check["terms"], terms)
                self.assertEqual(check["target"], target)

    def test_cancel_disable_and_enable_verbs_trigger_review(self):
        for title in ("取消订单配额", "禁用旧版接口", "停用重试机制", "关闭配额", "启用配额"):
            with self.subTest(title=title):
                self.assertTrue(knowledge.CHANGE.search(title))
        for title in ("Disable legacy quota", "Enable quota", "Turn off retries", "Drop order quota",
                      "Cancel order quota", "Switch quota", "Sunset legacy quota"):
            with self.subTest(title=title):
                self.assertTrue(knowledge.CHANGE.search(title))
        root = self.fresh_forest()
        knowledge.upsert(root, root.parent / "lock", "spec", "订单配额", "默认 30", related_paths=["order.py"])
        before = knowledge.review_baseline(root)
        pending, _ = knowledge.review_candidates(
            root, knowledge.index(root), "取消订单配额", before, [], [], "",
        )
        self.assertEqual([item["title"] for item in knowledge.outstanding(knowledge.index(root), pending)],
                         ["订单配额"])

    def test_additional_change_verbs_trigger_review(self):
        for title in ("优化订单配额", "改进订单配额", "升级订单配额", "迁移订单配额", "补充订单配额",
                      "完善订单配额", "简化订单配额", "拆分订单配额", "合并订单配额"):
            with self.subTest(title=title):
                self.assertTrue(knowledge.CHANGE.search(title))
        for title in ("Optimize order quota", "Improve order quota", "Refactor order quota",
                      "Rename order quota", "Move order quota", "Merge order quota",
                      "Split order quota", "Migrate order quota"):
            with self.subTest(title=title):
                self.assertTrue(knowledge.CHANGE.search(title))
        root = self.fresh_forest()
        knowledge.upsert(root, root.parent / "lock", "spec", "订单配额", "默认 30", related_paths=["order.py"])
        before = knowledge.review_baseline(root)
        for title in ("优化订单配额", "完善订单配额"):
            with self.subTest(title=title):
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), title, before, [], [], "",
                )
                self.assertEqual([item["title"] for item in knowledge.outstanding(knowledge.index(root), pending)],
                                 ["订单配额"])

    def test_long_cjk_url_masking_stays_fast(self):
        text = "http://example.com/" + "订单" * 15000
        started = time.perf_counter()
        self.assertEqual(knowledge._mask_urls(text), " " + "订单" * 15000)
        self.assertLess(time.perf_counter() - started, 2.0)
        self.assertEqual(knowledge._mask_urls("见 https://example.com/订单 结束"), "见  订单 结束")

    def test_repeated_cjk_modals_and_english_openers_stay_fast(self):
        started = time.perf_counter()
        self.assertEqual(dict(knowledge._policy_signals(["需要" * 30])), {})
        self.assertEqual(dict(knowledge._policy_signals(["需要" * 22 + "订单改为 20"])), {})
        self.assertLess(time.perf_counter() - started, 2.0)
        root = self.fresh_forest()
        started = time.perf_counter()
        pending, warning = knowledge.review_candidates(
            root, knowledge.index(root), "需要" * 24, knowledge.review_baseline(root), None, [], "",
        )
        self.assertEqual((pending, warning), ({}, ""))
        self.assertLess(time.perf_counter() - started, 2.0)
        started = time.perf_counter()
        self.assertEqual(dict(knowledge._policy_signals(["to " * 8000])), {})
        self.assertEqual(dict(knowledge._policy_signals(["the " * 4000])), {})
        self.assertLess(time.perf_counter() - started, 2.0)

    def test_many_url_heads_and_parenthesis_runs_stay_fast(self):
        started = time.perf_counter()
        self.assertEqual(knowledge._affirmed("http://中文" * 16000), ["http://中文" * 16000])
        self.assertLess(time.perf_counter() - started, 2.0)
        self.assertEqual(knowledge._mask_urls("http://中文" * 5), " 中文 中文 中文 中文 中文")
        started = time.perf_counter()
        self.assertEqual(knowledge._affirmed("（" * 16000), [])
        self.assertEqual(knowledge._affirmed("http://a" + ")" * 16000), ["http://a"])
        self.assertLess(time.perf_counter() - started, 2.0)

    def test_contraction_fragments_are_not_required_terms(self):
        for text, target in (("don't forget to update the quota to 20", "20"),
                             ("Don't forget to update the quota", ""),
                             ("won't forget to update the quota", ""),
                             ("we're updating the quota", "")):
            with self.subTest(text=text):
                signals = knowledge._policy_signals(knowledge._affirmed(text))
                terms, seen = next(iter(signals["spec"]))
                self.assertEqual(terms, ("quota",))
                self.assertEqual(seen, target)
        root = self.fresh_forest()
        quota = knowledge.upsert(root, root.parent / "lock", "spec", "Quota", "Default 10",
                                 related_paths=["order.py"])
        before = knowledge.review_baseline(root)
        pending, _ = knowledge.review_candidates(
            root, knowledge.index(root), "don't forget to update the quota to 20", before, None, [], "",
        )
        self.assertEqual(knowledge.outstanding(knowledge.index(root), pending),
                         [{"id": quota["id"], "title": "Quota", "targets": ["20"]}])
        knowledge.upsert(root, root.parent / "lock", "spec", "Quota", "Default 20", related_paths=["order.py"],
                         entry_id=quota["id"], revision=quota["revision"])
        self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_coordinated_changes_in_one_clause_keep_separate_targets(self):
        cases = (
            ("将配额从 10 改为 20 并调整重试次数为 5", False),
            ("把配额设为 20 并调整重试次数到 5", False),
            ("将配额设为 20 并将重试设为 5", False),
            ("配额从 10 改为 20 并重试从 3 改为 5", False),
            ("修改默认配额 20 并修改默认重试 5", False),
            ("Adjust quota to 20 and retries to 5", True),
            ("Change the quota from 10 to 20 and update retries to 5", True),
            ("把配额从 10 改为 20，并把重试次数改为 5", False),
        )
        for clause, english in cases:
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                if english:
                    names, old, new = ("Quota", "Retries"), ("Default 10", "Default 3"), ("Default 20", "Default 5")
                else:
                    names, old, new = ("配额", "重试次数"), ("默认 10", "默认 3"), ("20", "5")
                rows = [knowledge.upsert(root, root.parent / "lock", "spec", title, content,
                                         related_paths=["order.py"])
                        for title, content in zip(names, old)]
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, knowledge.review_baseline(root), [], [], "",
                )
                self.assertTrue(pending)
                for row, title, content in zip(rows, names, new):
                    catalog = knowledge.index(root)
                    knowledge.upsert(root, root.parent / "lock", "spec", title, content,
                                     related_paths=["order.py"], entry_id=row["id"],
                                     revision=catalog.rows[row["id"]]["revision"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])
        for clause in ("将配额从 10 改为 20 并调整重试次数为 5", "将配额设为 20 并将重试设为 5",
                       "配额从 10 改为 20 并重试从 3 改为 5", "修改默认配额 20 并修改默认重试 5"):
            with self.subTest(clause=clause):
                signals = knowledge._policy_signals([clause])
                for terms, _ in signals["spec"]:
                    for junk in ("并重", "将重", "并将", "认重"):
                        self.assertNotIn(junk, terms)
        signals = knowledge._policy_signals(["将配额从 10 改为 20 并调整重试次数为 5"])
        keys = list(signals["spec"])
        self.assertIn((("配额",), "20"), keys)
        self.assertIn((("次数", "试次", "重试"), "5"), keys)

    def test_case_probe_reports_case_sensitive_without_temp_probe(self):
        real_lstat = os.lstat
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "Alpha").write_text("a")

            def lstat(path, *args, **kwargs):
                if Path(path).name == "alpha":
                    raise FileNotFoundError(path)
                return real_lstat(path, *args, **kwargs)

            with patch.object(knowledge.os, "lstat", side_effect=lstat), \
                    patch.object(knowledge.tempfile, "mkstemp", side_effect=AssertionError("probe created")):
                self.assertFalse(knowledge._probe_case_insensitive(Path(directory)))

    def test_coordinated_split_handles_many_segments_iteratively(self):
        parts = knowledge._split_coordinated("新增" + "并新增" * 1000)
        self.assertEqual(len(parts), 1001)
        started = time.perf_counter()
        self.assertEqual(dict(knowledge._policy_signals(["并" * 1600])), {})
        self.assertEqual(dict(knowledge._policy_signals(["and " * 1600])), {})
        self.assertEqual(dict(knowledge._policy_signals(["新增" + "并新增" * 1000])), {})
        self.assertLess(time.perf_counter() - started, 2.0)

    def test_repeated_cjk_modals_stay_fast(self):
        started = time.perf_counter()
        self.assertEqual(dict(knowledge._policy_signals(knowledge._affirmed("需要" * 2000))), {})
        signals = knowledge._policy_signals(knowledge._affirmed("还需要" * 4000 + "配额改为 20"))
        self.assertEqual(list(signals["spec"]), [(("配额",), "20")])
        self.assertLess(time.perf_counter() - started, 2.0)

    def test_numeric_units_do_not_become_required_terms(self):
        cases = (("将延迟从 300ms 改为 500ms", "延迟", "默认 300ms", "默认 500ms"),
                 ("Increase timeout from 300ms to 500ms", "Timeout", "Default 300ms", "Default 500ms"))
        for clause, title, old, new in cases:
            with self.subTest(clause=clause):
                signals = knowledge._policy_signals(knowledge._affirmed(clause))
                terms, target = next(iter(signals["spec"]))
                self.assertNotIn("ms", terms)
                self.assertEqual(target, "500")
                root = self.fresh_forest()
                row = knowledge.upsert(root, root.parent / "lock", "spec", title, old, related_paths=["order.py"])
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, knowledge.review_baseline(root), [], [], "",
                )
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending),
                                 [{"id": row["id"], "title": title, "targets": ["500"]}])
                knowledge.upsert(root, root.parent / "lock", "spec", title, new, related_paths=["order.py"],
                                 entry_id=row["id"], revision=row["revision"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_mixed_language_title_matches_plural(self):
        root = self.fresh_forest()
        row = knowledge.upsert(root, root.parent / "lock", "spec", "订单 quota", "默认 20",
                               related_paths=["order.py"])
        before = knowledge.review_baseline(root)
        for clause in ("修改订单 quotas", "修改订单 quota"):
            with self.subTest(clause=clause):
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, [], [], "",
                )
                self.assertEqual(list(pending), [row["id"]])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending),
                                 [{"id": row["id"], "title": "订单 quota"}])

    def test_mixed_language_coordination_splits_by_position(self):
        self.assertEqual(knowledge._split_coordinated("Change quota to 20 and update retry to 3 并更新超时"),
                         ["Change quota to 20", "update retry to 3", "更新超时"])
        signals = knowledge._policy_signals(["Change quota to 20 and update retry to 3 并更新超时"])
        keys = list(signals["spec"])
        self.assertIn((("quota",), "20"), keys)
        self.assertIn((("retry",), "3"), keys)

    def test_contractions_inside_urls_are_not_expanded(self):
        text = "见 https://example.com/doesn't-set-quota"
        self.assertEqual(knowledge._affirmed(text), [text])
        self.assertEqual(knowledge._mask_urls(text), "见  ")
        root = self.fresh_forest()
        pending, warning = knowledge.review_candidates(
            root, knowledge.index(root), "清理文档", knowledge.review_baseline(root), [], ["验收"], text,
        )
        self.assertEqual((pending, warning), ({}, ""))

    def test_question_clauses_keep_affirmative_tail(self):
        self.assertEqual(knowledge._affirmed("无论是否修改配额都要新增规则"), ["要新增规则"])
        for title in ("不管是否修改配额都需要新增配额规则", "是否修改配额都将新增配额规则"):
            with self.subTest(title=title):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), title, before, ["order.py"], [], "",
                )
                self.assertTrue(pending)
                knowledge.upsert(root, root.parent / "lock", "spec", "配额", "20", related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_singular_handles_us_is_plurals(self):
        for plural, singular in (("focuses", "focus"), ("viruses", "virus"), ("campuses", "campus"),
                                 ("bonuses", "bonus"), ("surpluses", "surplus"), ("circuses", "circus"),
                                 ("crises", "crisis"), ("theses", "thesis")):
            with self.subTest(plural=plural):
                self.assertEqual(knowledge._singular(plural), singular)
        for singular, plural in (("focus", "focuses"), ("virus", "viruses"), ("crisis", "crises"),
                                 ("thesis", "theses")):
            with self.subTest(singular=singular):
                self.assertEqual(knowledge._plural(singular), plural)

    def test_full_width_url_query_parentheses_and_colon(self):
        self.assertEqual(knowledge._mask_urls("已核对 https://example.com/api?note=（修改配额） 通过"),
                         "已核对   通过")
        self.assertEqual(knowledge._mask_urls("https://example.com/a?t=12：30"), " ")
        root = self.fresh_forest()
        pending, warning = knowledge.review_candidates(
            root, knowledge.index(root), "检查结算", knowledge.review_baseline(root),
            None, [], "已核对 https://example.com/api?note=（修改配额） 通过",
        )
        self.assertEqual((pending, warning), ({}, ""))

    def test_case_probe_stops_after_limit_with_errors(self):
        real_lstat = os.lstat
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            for i in range(70):
                (Path(directory) / f"Alpha{i:02d}").write_text("x")
            def lstat(path, *args, **kwargs):
                calls.append(Path(path).name)
                if Path(path).name.casefold().startswith("alpha"):
                    raise OSError("denied")
                return real_lstat(path, *args, **kwargs)
            with patch.object(knowledge.os, "lstat", side_effect=lstat):
                probed = knowledge._probe_case_insensitive(Path(directory))
            self.assertIsNotNone(probed)
            self.assertLessEqual(len(calls), 64 + len(knowledge._CASE_PROBE_NAMES))

    def test_review_ignores_noun_settings_and_lower_adjective(self):
        root = self.fresh_forest()
        knowledge.upsert(root, root.parent / "lock", "spec", "默认值", "默认 30", related_paths=["order.py"])
        before = knowledge.review_baseline(root)
        for title, proof in (
            ("检查默认设置", ""), ("检查结算", "默认设置保持不变"),
            ("Check default settings", ""), ("Check lower bound", ""),
        ):
            with self.subTest(title=title, proof=proof):
                pending, warning = knowledge.review_candidates(
                    root, knowledge.index(root), title, before, None, [], proof,
                )
                self.assertEqual((pending, warning), ({}, ""))

    def test_affirmed_ignores_more_negative_forms(self):
        for text in ("无需重新设置配额", "不需要重新设置配额", "不再需要修改配额",
                     "禁止修改配额", "严禁修改配额", "请勿修改配额", "不可修改配额", "无法修改配额",
                     "避免配额被修改", "禁止配额被修改", "无需配额被修改",
                     "不打算修改配额", "未能修改配额", "没有完成修改配额", "别修改配额",
                     "不建议修改订单配额", "不推荐修改订单配额", "不宜修改订单配额",
                     "不包含修改订单配额", "不建议将订单配额改为 20",
                     "没有必要修改配额", "没必要修改配额", "不必要修改配额", "不须修改配额", "毋须修改配额",
                     "不许修改配额", "不准修改配额", "不允许修改配额", "不同意修改配额", "不支持修改配额",
                     "防止修改配额", "杜绝修改配额", "拒绝修改配额", "切忌修改配额", "无意修改配额",
                     "不加以修改配额"):
            with self.subTest(text=text):
                parts = knowledge._affirmed(text)
                self.assertFalse(any(knowledge.CHANGE.search(part) for part in parts), parts)
        self.assertTrue(knowledge._affirmed("别忘了修改配额"))
        self.assertEqual(knowledge._affirmed("特别修改配额"), ["特别修改配额"])
        for text in ("Quota should not be changed", "Quota must not be modified", "No need to change quota",
                     "doesn't need to change quota", "without needing to change quota"):
            with self.subTest(text=text):
                parts = knowledge._affirmed(text)
                self.assertFalse(any(knowledge.CHANGE.search(part) for part in parts), parts)
        self.assertEqual(knowledge._affirmed("无需修改旧接口而且更新配额"), ["更新配额"])
        self.assertEqual(knowledge._affirmed("无需修改旧接口然而需要更新配额"), ["需要更新配额"])
        self.assertEqual(knowledge._affirmed("不修改旧接口但新接口被更新"), ["新接口被更新"])
        self.assertEqual(knowledge._affirmed("不修改旧接口而且配额规则被更新"), ["配额规则被更新"])
        self.assertEqual(knowledge._affirmed("无需修改旧接口并发布新版本"), ["发布新版本"])
        self.assertEqual(knowledge._affirmed("无需修改旧接口并行更新配额"), ["更新配额"])
        self.assertEqual(knowledge._affirmed("无需修改旧接口并发更新配额"), ["更新配额"])
        self.assertEqual(knowledge._affirmed("不得将旧接口和配额同时更新并发布"), ["发布"])
        for text in ("不要将旧接口和配置同时替换", "不得将旧接口和配额一并更新",
                     "旧接口的配额不得同时被更新", "不得将配额只设为 20",
                     "不要直接修改配额规则", "禁止直接删除配额规则",
                     "无需立即更新配额规则", "不得立即更新配额规则"):
            with self.subTest(text=text):
                parts = knowledge._affirmed(text)
                self.assertFalse(any(knowledge.CHANGE.search(part) for part in parts), parts)
        self.assertEqual(knowledge._affirmed("验证 https://example.com/docs?修改配额=1 通过"),
                         ["验证 https://example.com/docs?修改配额=1 通过"])
        self.assertEqual(knowledge._affirmed("参考https://example.com/a新增配额规则"),
                         ["参考https://example.com/a新增配额规则"])
        root = self.fresh_forest()
        pending, warning = knowledge.review_candidates(
            root, knowledge.index(root), "检查结算", knowledge.review_baseline(root), None, [],
            "验证 https://example.com/docs?修改配额=1 通过",
        )
        self.assertEqual((pending, warning), ({}, ""))
        pending, _ = knowledge.review_candidates(
            root, knowledge.index(root), "不修改旧接口但配额规则被更新",
            knowledge.review_baseline(root), None, [], "",
        )
        self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [{"kind": "spec"}])
        for title in ("参考https://example.com/a新增配额规则", "参考 https://example.com/notes、新增配额规则"):
            with self.subTest(title=title):
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), title, knowledge.review_baseline(root), None, [], "",
                )
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [{"kind": "spec"}])
        for verification, target in (
            ("已核对 https://example.com/api?limit=10、配额规则改为 20", "20"),
            ("参见 https://example.com/a?b=1：新增配额规则", ""),
            ("（参见 https://example.com/a?b=1）新增配额规则", ""),
            ("参见 https://example.com/a?b=1“新增配额规则”", ""),
            ("已核对 https://example.com/api?b=1,配额规则改为 20", "20"),
            ("参见 https://example.com/a?b=1:新增配额规则", ""),
            ("参见 https://example.com/a?b=1)新增配额规则", ""),
        ):
            with self.subTest(verification=verification):
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), "检查结算", knowledge.review_baseline(root), None, [],
                    verification,
                )
                self.assertTrue(pending)
                self.assertEqual(pending["spec"]["checks"]["spec"]["target"], target)

    def test_review_recognizes_change_to_and_numeric_boundaries(self):
        for clause, target in (
            ("配额变为 20", "20"), ("配额从 30 变成 20", "20"), ("配额从 30 变为 20", "20"),
            ("配额因为 5 个用户调整为 20", "20"), ("Change quota over 500", "500"),
            ("Change quota no more than 500", "500"),
        ):
            with self.subTest(clause=clause):
                signals = knowledge._policy_signals([clause])
                self.assertEqual([key[1] for key in signals["spec"]], [target])
        self.assertIsNone(knowledge._numeric_change("更新配额遇到 2 个错误"))
        signals = knowledge._policy_signals(["更新配额遇到 2 个错误"])
        self.assertEqual([key[1] for key in signals["spec"]], [""])

    def test_policy_subject_strips_politeness_prefixes_and_de(self):
        cases = [
            ("请将配额改为 20", "配额"),
            ("帮我把配额改为 20", "配额"),
            ("将订单的配额改为 20", "订单配额"),
            ("请把订单的配额改为 20", "订单配额"),
        ]
        for clause, title in cases:
            with self.subTest(clause=clause):
                root = self.fresh_forest()
                before = knowledge.review_baseline(root)
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), clause, before, None, [], "",
                )
                self.assertEqual(pending["spec"]["checks"]["spec"]["target"], "20")
                knowledge.upsert(root, root.parent / "lock", "spec", title, "20", related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_affirmed_keeps_merge_word_and_handles_question_urls(self):
        self.assertEqual(knowledge._affirmed("无需修改订单重试只更新合并逻辑"), ["更新合并逻辑"])
        self.assertEqual(knowledge._affirmed("无需修改订单重试并更新合并"), ["更新合并"])
        self.assertEqual(knowledge._affirmed("修改订单重试 https://example.com/api?"),
                         ["修改订单重试 https://example.com/api?"])
        self.assertEqual(knowledge._affirmed("需要修改订单重试吗？Update quota"), ["Update quota"])
        self.assertEqual(knowledge._affirmed("需要修改订单重试吗?Update quota"), ["Update quota"])

    def test_source_stamps_skips_case_probe_when_no_paths(self):
        knowledge._case_insensitive.cache_clear()
        try:
            with patch.object(knowledge, "_probe_case_insensitive", side_effect=AssertionError("probed")):
                self.assertEqual(knowledge._source_stamps(self.root, []), ({}, False))
        finally:
            knowledge._case_insensitive.cache_clear()

    def test_review_marks_linked_symlink_file_as_incomplete(self):
        outside = self.root.parent / "external-file.py"
        outside.write_text("v1")
        try:
            (self.root / "linked.py").symlink_to(outside)
        except OSError:
            self.skipTest("symlinks unavailable")
        self.add("订单重试", "一次", related_paths=["linked.py"])
        before = knowledge.review_baseline(self.root)
        self.assertTrue(json.loads(before)["incomplete"])

    def test_review_skips_new_symlink_back_to_project_inside_linked_directory(self):
        directory = self.root / "billing"
        directory.mkdir()
        self.add("退款流程", "调用支付平台", related_paths=["billing"])
        before = knowledge.review_baseline(self.root)
        try:
            (directory / "alias").symlink_to(self.root, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        catalog = knowledge.index(self.root)
        pending, warning = knowledge.review_candidates(self.root, catalog, "退款流程", before, None, [], "")
        self.assertEqual(pending, {})
        self.assertFalse(warning)
        self.assertFalse(json.loads(knowledge.review_baseline(self.root))["incomplete"])

    def test_review_ignores_skipped_dirs_inside_linked_directory(self):
        directory = self.root / "billing"
        directory.mkdir()
        (directory / "app.py").write_text("v1")
        (directory / "node_modules").mkdir()
        (directory / "node_modules/pkg.js").write_text("v1")
        self.add("退款流程", "调用支付平台", related_paths=["billing"])
        before = knowledge.review_baseline(self.root)
        (directory / "node_modules/pkg.js").write_text("v2")
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "退款流程", before, None, [], "",
        )
        self.assertEqual(pending, {})
        self.assertFalse(knowledge._stamp_changed(["h", "a"], ["h", None]))
        self.assertFalse(knowledge._stamp_changed(["h", None], ["h", "a"]))
        self.assertTrue(knowledge._stamp_changed(["h", "a"], ["h2", None]))

    def test_review_reports_linked_file_deleted_after_baseline(self):
        (self.root / "gone.py").write_text("v1")
        row = self.add("订单重试", "一次", related_paths=["gone.py"])
        before = knowledge.review_baseline(self.root)
        (self.root / "gone.py").unlink()
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "修改订单重试", before, None, [], "",
        )
        self.assertIn(row["id"], pending)

    def test_source_stamps_marks_unreadable_link_incomplete(self):
        row = self.add("订单重试", "一次", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        catalog = knowledge.index(self.root)
        original = Path.lstat

        def failing(path):
            if path.name == "order.py":
                raise PermissionError("denied")
            return original(path)

        def check(baseline, **kwargs):
            return knowledge.review_candidates(
                self.root, catalog, "检查订单重试", baseline, None, [], "", **kwargs,
            )

        with patch.object(Path, "lstat", failing):
            unavailable = knowledge.review_baseline(self.root)
            stamps, incomplete = knowledge.source_stamps(self.root, ["order.py"])
            immediate = check(before)
        self.assertTrue(incomplete)
        for pending, warning in (immediate, check(unavailable), check(before, stamps=stamps, partial=incomplete)):
            self.assertEqual(pending, {})
            self.assertIn("knowledge_scan_partial", warning)
        (self.root / "order.py").unlink()
        self.assertIn(row["id"], check(before)[0])

    def test_review_empty_changed_paths_still_checks_text_hits(self):
        row = self.add("订单重试", "一次", "spec", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        catalog = knowledge.index(self.root)
        for title, criteria, proof in (
            ("修改订单重试", [], ""),
            ("检查结算", ["修改订单重试"], ""),
            ("检查结算", [], "修改订单重试"),
        ):
            with self.subTest(title=title, criteria=criteria, proof=proof):
                pending, _ = knowledge.review_candidates(self.root, catalog, title, before, [], criteria, proof)
                self.assertEqual(knowledge.outstanding(catalog, pending), [{"id": row["id"], "title": "订单重试"}])

    def test_review_policy_subject_matches_existing_entry_without_kind_check(self):
        quota = self.add("Quota", "默认 30", "spec", related_paths=["quota.py"])
        plan = self.add("订单配额", "默认 30", "spec", related_paths=["plan.py"])
        before = knowledge.review_baseline(self.root)
        catalog = knowledge.index(self.root)
        for title, paths, proof, expected in (
            ("检查配额", ["quota.py"], "Change quota to 5",
             {"id": quota["id"], "title": "Quota", "targets": ["5"]}),
            ("检查配额", ["plan.py"], "修改订单配额规则", {"id": plan["id"], "title": "订单配额"}),
        ):
            with self.subTest(proof=proof):
                pending, _ = knowledge.review_candidates(self.root, catalog, title, before, paths, [], proof)
                self.assertEqual(knowledge.outstanding(catalog, pending), [expected])

    def test_review_marks_linked_path_under_symlink_as_incomplete(self):
        outside = self.root.parent / "external-linked"
        outside.mkdir()
        (outside / "file.py").write_text("v1")
        try:
            (self.root / "link").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        self.add("订单重试", "一次", related_paths=["link/file.py"])
        before = knowledge.review_baseline(self.root)
        self.assertTrue(json.loads(before)["incomplete"])
        pending, warning = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "重构模块", before, None, [], "",
        )
        self.assertEqual(pending, {})
        self.assertIn("knowledge_scan_partial", warning)

    def test_review_accepts_short_english_quota_title_after_change(self):
        before = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "Change quota to 5", before, None, [], "",
        )
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [{"kind": "spec"}])
        self.add("Quota", "5", "spec", related_paths=["order.py"])
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [])

    def test_review_ignores_unknown_spelling_when_directory_is_unreadable(self):
        if os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0):
            self.skipTest("directory permissions unavailable")
        directory = self.root / "sec"
        directory.mkdir()
        (directory / "file.py").write_text("x")
        self.add("订单重试", "一次", related_paths=["sec/file.py"])
        before = knowledge.review_baseline(self.root)
        os.chmod(directory, 0o111)
        try:
            with patch.object(knowledge, "_case_insensitive", return_value=True):
                pending, warning = knowledge.review_candidates(
                    self.root, knowledge.index(self.root), "检查订单重试", before, None, [], "",
                )
        finally:
            os.chmod(directory, 0o755)
        self.assertEqual(pending, {})
        self.assertIn("knowledge_scan_partial", warning)

    def test_review_reports_named_deletion_for_doc_only_paths_without_change_word(self):
        row = self.add("订单重试", "一次", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        (self.root / row["path"]).unlink()
        catalog = knowledge.index(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, catalog, "检查订单重试", before, [row["path"]], [], "",
        )
        self.assertEqual(knowledge.outstanding(catalog, pending), [{"id": row["id"], "missing": True}])

    def test_review_accepts_backslash_in_posix_changed_path(self):
        if os.name == "nt":
            self.skipTest("backslash is a separator on Windows")
        before = knowledge.review_baseline(self.root)
        pending, warning = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "修改订单重试", before, ["dir\\file.py"], [], "",
        )
        self.assertEqual((pending, warning), ({}, ""))

    def test_review_detects_case_rename_of_nested_empty_directory(self):
        (self.root / "assets/Sub").mkdir(parents=True)
        (self.root / "assets/a.txt").write_text("a")
        self.add("资源目录", "仅目录", related_paths=["assets"])
        if not knowledge._case_insensitive(str(self.root)):
            self.skipTest("case-insensitive filesystem required")
        before = knowledge.review_baseline(self.root)
        (self.root / "assets/Sub").rename(self.root / "assets/sub")
        pending, warning = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "重构模块", before, None, [], "",
        )
        self.assertEqual(pending, {})
        self.assertIn("knowledge_hint", warning)

    def test_review_accepts_uppercase_entry_id_in_verification(self):
        row = self.add("订单重试", "一次", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "核对", before, None, [], f"见 {row['id'].upper()}",
        )
        self.assertIn(row["id"], pending)

    def test_review_reports_named_deletion_without_edit_word(self):
        row = self.add("订单重试", "一次", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        (self.root / row["path"]).unlink()
        catalog = knowledge.index(self.root)
        for title in ("检查订单重试", "订单重试"):
            with self.subTest(title=title):
                pending, _ = knowledge.review_candidates(self.root, catalog, title, before, None, [], "")
                self.assertEqual(knowledge.outstanding(catalog, pending), [{"id": row["id"], "missing": True}])

    def test_reference_only_skip_runs_write_guard(self):
        row = self.add("订单引用", "order.py", "context", related_paths=["order.py"], keep_reference=True)

        class FailingGuard:
            def __enter__(self):
                raise ValueError("guard failed")

            def __exit__(self, *args):
                return False

        with self.assertRaises(ValueError):
            knowledge.upsert(self.root, self.lock, "context", "订单引用", "order.py",
                             related_paths=["order.py"], entry_id=row["id"], revision=row["revision"],
                             write_guard=FailingGuard())

    def test_review_skips_entries_created_after_claim(self):
        before = knowledge.review_baseline(self.root)
        self.add("导出格式", "导出为 CSV", "spec", related_paths=["order.py"])
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "修改导出格式", before, None, [], "",
        )
        self.assertEqual(pending, {})
        self.assertTrue(knowledge.valid_pending(pending, allow_empty=True))

    def test_valid_pending_rejects_malformed_shapes(self):
        self.assertFalse(knowledge.valid_pending([]))
        self.assertFalse(knowledge.valid_pending({}))
        self.assertTrue(knowledge.valid_pending({}, allow_empty=True))
        self.assertFalse(knowledge.valid_pending(
            {"spec": {"checks": {"spec": {"terms": [["x"]], "subject": "s", "target": ""}},
                      "paths": [], "versions": {}}}))
        self.assertFalse(knowledge.valid_pending(
            {"spec": {"checks": {"spec": {"terms": []}}, "paths": [], "versions": {}}}))
        self.assertFalse(knowledge.valid_pending(
            {"spec": {"checks": {"spec": {"terms": [], "subject": "x"}}, "paths": [], "versions": {}}}))
        self.assertFalse(knowledge.valid_pending({"spec-0123456789abcdef": {"targets": []}}))
        self.assertFalse(knowledge.valid_pending(
            {"spec": {"checks": {}, "paths": [], "versions": {}}}))
        self.assertFalse(knowledge.valid_pending(
            {"spec": {"checks": {1: {"terms": [], "subject": "x", "target": ""}}, "paths": [], "versions": {}}}))
        self.assertFalse(knowledge.valid_pending(
            {"spec": {"checks": {"": {"terms": [], "subject": "x", "target": ""}}, "paths": [], "versions": {}}}))
        self.assertFalse(knowledge.valid_pending({"not-an-id": {"revision": "r", "targets": ["1"]}}))
        self.assertFalse(knowledge.valid_pending({"not-an-id": "rev"}))
        self.assertTrue(knowledge.valid_pending(
            {"spec": {"checks": {"spec": {"terms": [], "subject": "x", "target": ""}}, "paths": [], "versions": {}}}))
        self.assertTrue(knowledge.valid_pending(
            {"spec-0123456789abcdef": {"revision": "r", "targets": ["1"]}}))

    def test_review_rejects_malformed_baseline_shapes(self):
        catalog = knowledge.index(self.root)
        for baseline in (
            '{"entries":{"spec-0123456789abcdef":["rev",5,[]]},"paths":{}}',
            '{"entries":{"spec-0123456789abcdef":["rev","t",[],"extra"]},"paths":{}}',
            '{"entries":{},"paths":{},"references":"x"}',
            '{"entries":{"spec-0123456789abcdef":["rev","t",[5]]},"paths":{}}',
        ):
            with self.subTest(baseline=baseline):
                with self.assertRaises(ValueError):
                    knowledge.review_candidates(self.root, catalog, "修改订单重试", baseline, None, [], "")

    def test_review_validates_baseline_for_cosmetic_title(self):
        for baseline in ("not json", '{"entries": 5, "paths": {}}'):
            with self.subTest(baseline=baseline):
                with self.assertRaises(ValueError):
                    knowledge.review_candidates(
                        self.root, knowledge.index(self.root), "修复错别字", baseline, None, [], "",
                    )

    def test_review_renamed_entry_can_still_be_reverted(self):
        row = self.add("订单重试", "一次", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        new = self.add("失败恢复", "最多两次", entry_id=row["id"], revision=row["revision"])
        catalog = knowledge.index(self.root)
        pending, _ = knowledge.review_candidates(self.root, catalog, "修改订单重试", before, ["order.py"], [], "")
        self.assertFalse(knowledge.outstanding(catalog, pending))
        self.add("订单重试", "一次", entry_id=row["id"], revision=new["revision"])
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending),
                         [{"id": row["id"], "title": "订单重试"}])

    def test_review_matches_whole_identifiers(self):
        for label, other in (("订单重试1", "订单重试10"), ("quota_api", "quota_api_v2"), ("auth", "oauth")):
            with self.subTest(label=label):
                row = self.add(label, "原规则", "spec", related_paths=["order.py"])
                target = self.add(other, "原规则", "spec", related_paths=["order.py"])
                before = knowledge.review_baseline(self.root)
                def check(title):
                    return knowledge.review_candidates(
                        self.root, knowledge.index(self.root), title, before, ["order.py"], [], "",
                    )[0]
                self.assertEqual(set(check("修改" + other)), {target["id"]})
                self.assertEqual(set(check("修改" + label + "的规则")), {row["id"]})
                self.add("已归档", "原规则", "spec", entry_id=row["id"], revision=row["revision"])
                self.assertEqual(set(check("修改" + other)), {target["id"]})

    def test_review_paths_do_not_depend_on_last_candidate(self):
        self.add("无关操作", "事件列表查询", "scenario", related_paths=["src"])
        before = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "调整事件保留期限", before, ["src/order.py"], [], "",
        )
        self.add("事件保留期", "30 天", "spec", related_paths=["src/report.py"])
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [{"kind": "spec"}])

    def test_verification_call_does_not_duplicate_an_accepted_limit(self):
        before = knowledge.review_baseline(self.root)
        catalog = knowledge.index(self.root)
        for limit in (140, 160):
            with self.subTest(limit=limit):
                pending, _ = knowledge.review_candidates(
                    self.root, catalog, "调整删除消息预览", before, ["src/order.py"],
                    ["删除消息确认框预览最多展示140个Unicode码点，超出时追加一个省略号"],
                    f"静态核对，已用数组展开，上限改为 points.slice(0, {limit})，空消息不变。",
                )
                items = knowledge.outstanding(catalog, pending)
                self.assertEqual(len(items), 1 if limit == 140 else 2)
                checks = pending["spec"]["checks"].values()
                self.assertTrue(any("140" in check["subject"] for check in checks))

    def test_verification_limit_requires_same_subject_and_boundary(self):
        before = knowledge.review_baseline(self.root)
        for subject, limit, count in (("参数", 3, 1), ("库存", 3, 2), ("参数", 2, 2)):
            with self.subTest(subject=subject, limit=limit):
                catalog = knowledge.index(self.root)
                pending, _ = knowledge.review_candidates(
                    self.root, catalog, "调整脚本参数", before, ["src/order.py"],
                    ["超过 3 个位置参数时输出用法并以 2 退出"],
                    f"静态核对：src/order.py 仅将{subject}上限由 1 改为 {limit}，未执行。",
                )
                self.assertEqual(len(knowledge.outstanding(catalog, pending)), count)

    def test_source_line_repeating_an_accepted_expression_is_not_a_new_rule(self):
        before = knowledge.review_baseline(self.root)
        catalog = knowledge.index(self.root)
        for limit in (3, 4):
            with self.subTest(limit=limit):
                pending, _ = knowledge.review_candidates(
                    self.root, catalog, "调整位置参数上限为 3", before, ["src/order.py"],
                    ["src/order.py 参数数量检查由超过 2 个位置参数改为超过 3 个位置参数（$# -gt 3）时拒绝"],
                    f'静态核对：src/order.py 第6行由 "$# -gt 2" 改为 "$# -gt {limit}"。',
                )
                self.assertEqual(len(knowledge.outstanding(catalog, pending)), 1 if limit == 3 else 2)

    def test_review_distinguishes_coordinated_topics(self):
        before = knowledge.review_baseline(self.root)
        self.add("订单存储", "采用事件流", "adr")
        catalog = knowledge.index(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, catalog, "新增订单和库存两项架构决策", before, None, [], "",
        )
        items = knowledge.outstanding(catalog, pending)
        self.assertEqual(len(items), 1)
        self.assertIn("库存", items[0]["subject"])
        self.add("库存存储", "采用关系数据库", "adr")
        self.assertFalse(knowledge.outstanding(knowledge.index(self.root), pending))

    def test_review_multi_topic_adr_requires_each_subject(self):
        before = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "新增订单和库存两项架构决策", before, None, [], "",
        )
        self.add("订单架构", "采用事件流", "adr")
        items = knowledge.outstanding(knowledge.index(self.root), pending)
        self.assertEqual([item.get("subject") for item in items], ["库存"])
        self.add("架构决策", "通用说明", "adr")
        items = knowledge.outstanding(knowledge.index(self.root), pending)
        self.assertEqual([item.get("subject") for item in items], ["库存"])
        self.add("库存架构", "采用关系库", "adr")
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [])

    def test_review_pairs_coordinated_subjects_with_targets(self):
        for title, other, heading, proof in (
            ("订单配额", "库存配额", "调整配额", "订单配额和库存配额分别改为 20 和 30"),
            ("Order quota", "Inventory quota", "Adjust quotas",
             "Change the order quota and inventory quota to 20 and 30"),
        ):
            with self.subTest(proof=proof):
                root = self.fresh_forest()
                lock = root.parent / "lock"
                first = knowledge.upsert(root, lock, "spec", title, "默认 30", related_paths=["order.py"])
                second = knowledge.upsert(root, lock, "spec", other, "默认 40", related_paths=["order.py"])
                before = knowledge.review_baseline(root)
                (root / "order.py").write_text("changed")
                pending, _ = knowledge.review_candidates(
                    root, knowledge.index(root), heading, before, ["order.py"], [], proof,
                )
                self.assertEqual(
                    sorted(knowledge.outstanding(knowledge.index(root), pending), key=lambda item: item["title"]),
                    sorted([{"id": first["id"], "title": title, "targets": ["20"]},
                            {"id": second["id"], "title": other, "targets": ["30"]}],
                           key=lambda item: item["title"]))
                knowledge.upsert(root, lock, "spec", title, "默认 20", related_paths=["order.py"],
                                 entry_id=first["id"], revision=first["revision"])
                knowledge.upsert(root, lock, "spec", other, "默认 30", related_paths=["order.py"],
                                 entry_id=second["id"], revision=second["revision"])
                self.assertEqual(knowledge.outstanding(knowledge.index(root), pending), [])

    def test_review_generic_decision_requires_linked_evidence(self):
        before = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "新增架构决策", before, ["order.py"], [], "",
        )
        self.add("分页", "按时间排序", "adr", related_paths=["other.py"])
        self.assertTrue(knowledge.outstanding(knowledge.index(self.root), pending))
        self.add("订单", "按日期分表", "adr", related_paths=["order.py"])
        self.assertFalse(knowledge.outstanding(knowledge.index(self.root), pending))

    def test_new_policy_check_ignores_function_words(self):
        before = knowledge.review_baseline(self.root)
        cases = [("把订单配额改成 20", "订单配额", "订单配额 20"),
                 ("按要求将事件保留期调整为 60 天", "事件保留期", "事件保留 60 天"),
                 ("统一将库存的上限改为 30", "库存上限", "库存上限 30"),
                 ("帮我把 API 配额改成 40", "API 配额", "API 配额 40")]
        for title, entry, body in cases:
            with self.subTest(title=title):
                pending, _ = knowledge.review_candidates(
                    self.root, knowledge.index(self.root), title, before, ["order.py"], [], "",
                )
                self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [{"kind": "spec"}])
                self.add(entry, body, "spec", related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [])

    def test_new_policy_check_keeps_distinct_subjects(self):
        before = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "请求配额改为 20", before, ["order.py"], [], "",
        )
        self.add("订单配额", "订单配额 20", "spec", related_paths=["order.py"])
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [{"kind": "spec"}])

    def test_new_policy_check_matches_updated_titles_by_shared_terms(self):
        long = ("Update the billing service so that every tenant on the enterprise plan "
                "gets the new default API quota of 500 requests")
        cases = [("统一将订单的配额改为 20", "订单每日配额", "订单每日配额 20"),
                 ("Change the order quota to 20", "Order quota limit", "Order quota limit 20"),
                 (long, "API quota", "API quota 500"),
                 ("新增配额规则", "配额", "每日 5 次"),
                 ("Add quota policy", "Quota", "5 per day")]
        for title, entry, body in cases:
            with self.subTest(title=title):
                before = knowledge.review_baseline(self.root)
                pending, _ = knowledge.review_candidates(
                    self.root, knowledge.index(self.root), "修复导出", before, ["order.py"], [title], "",
                )
                self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [{"kind": "spec"}])
                self.add(entry, body, "spec", related_paths=["order.py"])
                self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [])

    def test_short_policy_clause_matches_longer_new_title(self):
        before = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "新增配额规则", before, ["order.py"], [], "",
        )
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [{"kind": "spec"}])
        self.add("下载配额", "每个用户每日下载 5 次", "spec", related_paths=["order.py"])
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [])

    def test_kind_only_clause_matches_updated_entry(self):
        for title, kind, entry in [("更新部署流程", "runbook", "部署流程"), ("新增领域术语", "glossary", "领域术语")]:
            with self.subTest(title=title):
                before = knowledge.review_baseline(self.root)
                pending, _ = knowledge.review_candidates(
                    self.root, knowledge.index(self.root), title, before, None, [], "",
                )
                self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [{"kind": kind}])
                self.add(entry, "步骤一", kind)
                self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [])

    def test_new_policy_check_ignores_broad_neighbour_entry(self):
        before = knowledge.review_baseline(self.root)
        pending, _ = knowledge.review_candidates(
            self.root, knowledge.index(self.root), "将订单配额改为 20", before, ["order.py"], [], "",
        )
        self.add("订单", "订单状态机说明", "spec", related_paths=["order.py"])
        self.assertEqual(knowledge.outstanding(knowledge.index(self.root), pending), [{"kind": "spec"}])

    def test_review_accepts_mixed_git_paths_without_allowing_traversal(self):
        row = self.add("订单重试", "一次", related_paths=["order.py"])
        before = knowledge.review_baseline(self.root)
        def check(paths):
            return knowledge.review_candidates(
                self.root, knowledge.index(self.root), "修改订单重试", before, paths, [], "",
            )[0]
        self.assertIn(row["id"], check(["order.py", row["path"]]))
        self.assertFalse(check([row["path"]]))
        for path in ("../outside", "/absolute", ".doc-forest/../outside", ".git/config", "C:/src"):
            with self.assertRaises(ValueError):
                check([path])

    def locate(self, task, **options):
        return find_context(self.root, task, use_cache=False, **options)

    def test_delivery_history_keeps_full_read_on_snippet_hit(self):
        long = "订单重试详细说明" * 60
        row = self.add("订单重试", long, kind="runbook", related_paths=["order.py"])
        history = knowledge.DeliveryHistory()
        history.remember(row)
        self.assertEqual(history.full_revision(row["id"]), row["revision"])
        knowledge.search(self.root, f"按 {row['id']} 更新订单重试", [], [], [], history=history)
        self.assertEqual(history.full_revision(row["id"]), row["revision"])

    def test_linked_title_beats_overlapping_body_fragments(self):
        for title, body in [("必测节点", "缺失时逐项报错"), ("设备凭据", "仅查看现有报告")]:
            self.add(title, body, kind="spec", related_paths=["order.py"])
        result = self.locate("给 restore_order 增加节点校验，保留原有报告")
        self.assertEqual([r["title"] for r in result["knowledge"]], ["必测节点"])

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

    def test_dedup_promotes_the_entry_actually_delivered(self):
        (self.root / "refund.py").write_text("pass")
        for name in ("order", "refund"):
            self.add("交易回滚", name, related_paths=[name + ".py"])
        history = knowledge.DeliveryHistory()
        for _ in range(2):
            report = self.locate("交易回滚", knowledge_history=history, knowledge_limit=1, max_results=1)
            self.assertEqual(report["locations"][0]["path"], report["knowledge"][0]["content"] + ".py")

    def test_typo_prefix_does_not_mask_a_second_request(self):
        self.add("订单恢复", "恢复前核对流水")
        self.assertIn("knowledge", self.locate("修改拼写并修复订单恢复"))
        self.assertNotIn("knowledge", self.locate("仅修改订单恢复的拼写"))

    def test_one_character_title_and_stop_word_can_be_located_by_id_or_title(self):
        row = self.add("税", "新订单")
        self.assertEqual(self.locate("税")["knowledge"][0]["id"], row["id"])
        self.assertEqual(self.locate(row["id"])["knowledge"][0]["id"], row["id"])
        term = self.add("用户", "账户持有人", kind="glossary")
        self.assertEqual(self.locate("用户")["knowledge"][0]["id"], term["id"])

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

    def test_redundant_references_skip_before_disk_access(self):
        with patch.object(knowledge, "index", side_effect=AssertionError("unnecessary index scan")):
            for body in ("1234567 order.py", "commit abcdef123456\norder.py", "order.py"):
                result = self.add("修改订单", body, "context", related_paths=["order.py"])
                self.assertEqual(result, {"skipped": "reference_only"})
        self.assertFalse(self.base.exists())
        for kind, body in [("context", "abcdef1234 order.py\n重试前先查流水"),
                           ("context", "abcdef1234 other.py"), ("spec", "1234567 order.py")]:
            self.assertIn("id", self.add("订单", body, kind, related_paths=["order.py"]))

    def test_old_references_remain_available_without_automatic_injection(self):
        item = self.add("订单系统重构", "abcdef1234 order.py", "context",
                        related_paths=["order.py"], keep_reference=True)
        history = knowledge.DeliveryHistory()
        self.assertNotIn("knowledge", self.locate("restore_order", knowledge_history=history))
        self.assertNotIn("knowledge", self.locate("修复订单系统超时", anchors=["order.py"]))
        navigation = self.locate("订单系统重构并统一接口")
        self.assertNotIn("knowledge", navigation)
        self.assertEqual(navigation["locations"][0]["path"], "order.py")
        for query in ["订单系统重构", "追溯最近变更", item["id"]]:
            found = self.locate(query, anchors=["order.py"], knowledge_history=knowledge.DeliveryHistory())
            self.assertEqual(found["knowledge"][0]["id"], item["id"])
        self.assertEqual(knowledge.read(self.root, item["id"])["content"], "abcdef1234 order.py")
        self.assertTrue(knowledge.search(self.root, "订单系统", [], [], [])["knowledge"])
        self.add("重试规则", "操作需要幂等", "spec", related_paths=["order.py"])
        self.assertEqual([x["title"] for x in self.locate("restore_order")["knowledge"]], ["重试规则"])

    def test_history_fallback_is_unique_and_yields_to_source_matches(self):
        self.add("开发：订单系统重构", "abcdef1234 order.py", "context",
                 related_paths=["order.py"], keep_reference=True)
        found = self.locate("修复订单系统超时")
        self.assertEqual(found["locations"][0]["path"], "order.py")
        self.assertNotIn("knowledge", found)
        (self.root / "worker.py").write_text("def handle_timeout(): pass\n")
        self.assertEqual(self.locate("订单系统 handle_timeout")["locations"][0]["path"], "worker.py")
        self.add("订单系统迁移", "abcdef1234 worker.py", "context",
                 related_paths=["worker.py"], keep_reference=True)
        self.assertEqual(self.locate("修复订单系统超时")["locations"], [])

    def test_noop_edit_checks_revision_without_reparsing(self):
        row = self.add("补发", "不能重复")
        knowledge.index(self.root)
        with patch.object(knowledge, "_parse", side_effect=AssertionError("parsed again")):
            self.assertEqual(self.add("补发", "不能重复", entry_id=row["id"], revision=row["revision"]), row)
            with self.assertRaisesRegex(ValueError, "revision_mismatch"):
                self.add("补发", "不能重复", entry_id=row["id"], revision="stale")

    def test_stale_links_are_bounded_advisories_and_ignore_commit_history(self):
        self.add("提交", "abcdef1234 old.py", "context", related_paths=["old.py"], keep_reference=True)
        current = self.add("补发", "不能重复", related_paths=["order.py", "removed.py"])
        report = check_forest(self.root)
        self.assertTrue(report["valid"], report)
        self.assertEqual(report["stale_links"], [{"entry_id": current["id"], "path": "removed.py"}])
        (self.root / "removed.py").touch()
        self.assertNotIn("stale_links", check_forest(self.root))

    def test_reference_does_not_overwrite_durable_context_or_bypass_revision(self):
        row = self.add("订单规则", "必须幂等", "context", related_paths=["order.py"])
        with self.assertRaisesRegex(ValueError, "revision_mismatch"):
            self.add("订单", "aabbccd order.py", "context", entry_id=row["id"], revision="old")
        result = self.add("订单", "aabbccd order.py", "context", entry_id=row["id"], revision=row["revision"])
        self.assertEqual(result.get("skipped"), "reference_only")
        self.assertEqual(knowledge.read(self.root, row["id"])["content"], "必须幂等")

    def test_weak_background_does_not_fill_a_page_or_hide_shared_rules(self):
        for i in range(12):
            self.add(f"支付系统服务{i}", "外部接口需要签名", "context", related_paths=[f"other/{i}.py"])
        self.add("回执幂等", "支付系统重试必须校验流水", "spec", related_paths=["order.py"])
        report = self.locate("修复支付系统重试", anchors=["order.py"])
        self.assertEqual([r["title"] for r in report["knowledge"]], ["回执幂等"])
        self.assertNotIn("knowledge_next", report)
        self.assertIn("knowledge", self.locate("支付系统服务1"))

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

    def test_dangling_knowledge_root_is_an_error_even_on_search(self):
        self.base.symlink_to(self.root.parent / "missing", target_is_directory=True)
        self.assertIn("knowledge_error", self.locate("订单重试"))
        self.assertFalse(check_forest(self.root)["valid"])

    def test_invalid_duplicate_metadata_rejected_without_rewriting(self):
        item = self.add("支付补偿", "核对订单")
        path = self.root / item["path"]
        malformed = path.read_text().replace('{"kind":', '{"kind":"spec","kind":')
        path.write_text(malformed)
        self.assertFalse(check_forest(self.root)["valid"])
        with self.assertRaises(ValueError):
            self.add("支付退款", "退款")
        self.assertEqual(path.read_text(), malformed)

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
