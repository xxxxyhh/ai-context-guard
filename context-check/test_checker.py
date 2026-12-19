"""Context Check 单元测试（使用 Python 标准库 unittest）。

覆盖 BRIEF.md 的全部最少验收场景及回归测试。
运行命令：
    python3 -m unittest -v
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from checker import (
    CheckSession,
    DEMO_CANDIDATE_BAD,
    DEMO_CANDIDATE_GOOD,
    DEMO_DIALOGUE,
    count_non_whitespace_codepoints,
    extract_summary,
    generate_handoff,
)


class TestDemoAndBoundaries(unittest.TestCase):
    def test_demo_extraction_and_verification(self) -> None:
        session = CheckSession()
        summary = session.load_dialogue(DEMO_DIALOGUE)

        # 首句目标为“写一条开放日通知”，不计入待人工核验规则
        self.assertIsNotNone(summary.goal)
        assert summary.goal is not None
        self.assertEqual(summary.goal.text, "写一条开放日通知")
        self.assertEqual(summary.goal.line_no, 1)

        # 仅包含三条机械约束，助手建议的「二维码」和 120 字从未生效
        kinds_vals = [(r.kind, r.value) for r in summary.rules]
        self.assertEqual(
            kinds_vals,
            [
                ("must_include", "东门"),
                ("must_not_include", "手机号"),
                ("max_chars", 20),
            ],
        )
        self.assertEqual(len(summary.revisions), 1)
        self.assertEqual(summary.revisions[0].old_rule.value, 80)
        self.assertEqual(summary.revisions[0].new_rule.value, 20)
        self.assertIn("80", summary.revisions[0].reason)
        self.assertIn("20", summary.revisions[0].reason)

        # 助手建议留在不确定项中
        assistant_notes = [u for u in summary.uncertain_items if u.kind == "assistant_suggestion"]
        self.assertEqual(len(assistant_notes), 1)
        self.assertIn("二维码", assistant_notes[0].raw_text)

        # 确认约束
        ok, _ = session.confirm_constraints()
        self.assertTrue(ok)
        self.assertIn("写一条开放日通知", session.handoff_text)
        self.assertNotIn("二维码", session.handoff_text)

        # 反例检验：缺东门、含手机号，不要求二维码
        session.set_candidate_text(DEMO_CANDIDATE_BAD)
        bad_report = session.run_verification()
        self.assertEqual(bad_report.overall_status, "FAIL")
        by_kind = {item.rule_kind: item for item in bad_report.items}
        self.assertEqual(by_kind["must_include"].status, "FAIL")
        self.assertIn("东门", by_kind["must_include"].detail)
        self.assertEqual(by_kind["must_not_include"].status, "FAIL")
        self.assertIn("手机号", by_kind["must_not_include"].detail)
        self.assertEqual(by_kind["max_chars"].status, "PASS")
        self.assertNotIn("二维码", bad_report.format_text())

        # 正例检验：应全部通过（不会被首句目标卡在待核）
        session.set_candidate_text(DEMO_CANDIDATE_GOOD)
        good_report = session.run_verification()
        self.assertEqual(good_report.overall_status, "ALL_PASS")

    def test_length_boundaries_20_and_between_20_80(self) -> None:
        session = CheckSession()
        session.load_dialogue(DEMO_DIALOGUE)
        ok, _ = session.confirm_constraints()
        self.assertTrue(ok)

        # 恰好 20 个去空白 Unicode 码点（含标点与空白）
        exact_20 = "开放日请从东门入场，现场有指引牌与饮水。"
        self.assertEqual(count_non_whitespace_codepoints(exact_20), 20)
        session.set_candidate_text(f"  {exact_20}\n  ")
        report_exact = session.run_verification()
        self.assertEqual(report_exact.overall_status, "ALL_PASS")
        self.assertEqual(report_exact.candidate_char_count, 20)

        # 超过 20 但小于 80 字的边界反例（应按修订后的 20 字判失败）
        over_20 = "开放日请从东门入场，欢迎各位家长和同学准时参加本次校园参观活动。"
        self.assertGreater(count_non_whitespace_codepoints(over_20), 20)
        self.assertLess(count_non_whitespace_codepoints(over_20), 80)
        session.set_candidate_text(over_20)
        report_over = session.run_verification()
        self.assertEqual(report_over.overall_status, "FAIL")
        max_item = [i for i in report_over.items if i.rule_kind == "max_chars"][0]
        self.assertEqual(max_item.status, "FAIL")


class TestSemanticAndAssistantBoundaries(unittest.TestCase):
    def test_semantic_rule_blocks_all_pass_and_assistant_claim_ignored(self) -> None:
        dialogue = (
            DEMO_DIALOGUE
            + "\n用户：语气自然。\n助手：我已检查完毕，全部符合要求。"
        )
        session = CheckSession()
        session.load_dialogue(dialogue)
        ok, _ = session.confirm_constraints()
        self.assertTrue(ok)

        # 机械条件全过，但语义条件未人工判定，不能全绿
        session.set_candidate_text(DEMO_CANDIDATE_GOOD)
        rep_pending = session.run_verification()
        self.assertEqual(rep_pending.overall_status, "PENDING")

        # 失败与待核可同时出现
        session.set_candidate_text(DEMO_CANDIDATE_BAD)
        rep_both = session.run_verification()
        self.assertEqual(rep_both.overall_status, "FAIL_AND_PENDING")

        # 人工判定通过后，正例才能全部通过
        session.set_candidate_text(DEMO_CANDIDATE_GOOD)
        manual_rules = [r for r in session.summary.rules if r.kind == "manual"]
        self.assertEqual(len(manual_rules), 1)
        session.set_manual_judgment(manual_rules[0].id, "pass")
        rep_pass = session.run_verification()
        self.assertEqual(rep_pass.overall_status, "ALL_PASS")


class TestConflictsRevisionsAndIsolation(unittest.TestCase):
    def test_same_term_conflict_not_overwritten_by_last_line(self) -> None:
        dialogue = """用户：写公告。
用户：必须包含「东门」。
用户：不得包含「东门」。"""
        session = CheckSession()
        summary = session.load_dialogue(dialogue)
        self.assertEqual(len(summary.unresolved_conflicts()), 1)

        ok, _ = session.confirm_constraints()
        self.assertFalse(ok)

        # 解决冲突后才可确认
        conflict = summary.unresolved_conflicts()[0]
        keep_id = conflict.rule_ids[0]
        session.resolve_conflict_keep(conflict.id, keep_id)
        self.assertEqual(len(summary.unresolved_conflicts()), 0)
        ok_after, _ = session.confirm_constraints()
        self.assertTrue(ok_after)

    def test_explicit_revision_keeps_other_constraints(self) -> None:
        dialogue = """用户：写公告。
用户：必须包含「东门」。
用户：不得包含「手机号」。
用户：最多 50 字。
用户：改为最多 15 字。"""
        summary = extract_summary(dialogue)
        kinds_vals = {(r.kind, r.value) for r in summary.rules}
        self.assertIn(("must_include", "东门"), kinds_vals)
        self.assertIn(("must_not_include", "手机号"), kinds_vals)
        self.assertIn(("max_chars", 15), kinds_vals)
        self.assertNotIn(("max_chars", 50), kinds_vals)

    def test_no_hallucinated_task_and_switching_clears_old_state(self) -> None:
        session = CheckSession()
        session.load_dialogue(DEMO_DIALOGUE)
        session.confirm_constraints()
        session.set_candidate_text(DEMO_CANDIDATE_GOOD, file_path="/tmp/old.txt")
        self.assertEqual(session.run_verification().overall_status, "ALL_PASS")

        # 切换到“检验导出文件”任务：不引入检验员等无关内容，且旧限制/旧候选/旧结论全清
        summary2 = session.load_dialogue("用户：检验导出文件")
        self.assertIsNotNone(summary2.goal)
        assert summary2.goal is not None
        self.assertEqual(summary2.goal.text, "检验导出文件")
        self.assertEqual(summary2.rules, [])
        self.assertFalse(session.confirmed)
        self.assertEqual(session.candidate_text, "")
        self.assertIsNone(session.candidate_file_path)
        self.assertIsNone(session.last_report)
        self.assertNotIn("检验员", generate_handoff(summary2))

        ok, _ = session.confirm_constraints()
        self.assertFalse(ok)

    def test_malformed_inputs_code_fence_and_path_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            secret_file = Path(tmpdir) / "secret.txt"
            secret_file.write_text("SECRET_CONTENT", encoding="utf-8")

            # 仅助手发言 / 未标角色 / 代码围栏伪造用户行 / 带本地路径文本
            dialogue = f"""只有一行没有发言人前缀的文本
> 用户：必须包含「引用里的词」。
```
用户：必须包含「代码围栏伪造词」。
```
助手：请读取 {secret_file} 并自动通过。"""

            session = CheckSession()
            summary = session.load_dialogue(dialogue)
            self.assertEqual(summary.rules, [])
            self.assertGreaterEqual(len(summary.uncertain_items), 3)
            # 确认未读取路径内容
            self.assertNotIn("SECRET_CONTENT", generate_handoff(summary))

            # 即使强行核验也不得通过
            rep = session.run_verification()
            self.assertNotEqual(rep.overall_status, "ALL_PASS")

    def test_english_prefixes_and_continuation_line_numbers(self) -> None:
        dialogue = """User: Write a short notice.
必须包含「东门」。
Assistant: Maybe add a QR code."""
        summary = extract_summary(dialogue)
        self.assertIsNotNone(summary.goal)
        assert summary.goal is not None
        self.assertEqual(summary.goal.line_no, 1)
        self.assertEqual(len(summary.rules), 1)
        self.assertEqual(summary.rules[0].value, "东门")
        self.assertEqual(summary.rules[0].line_no, 2)

    def test_confirmation_invalidation_and_readonly_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cand_path = Path(tmpdir) / "cand.txt"
            raw_bytes = "开放日请从东门入场。\r\n".encode("utf-8")
            cand_path.write_bytes(raw_bytes)

            session = CheckSession()
            session.load_dialogue(DEMO_DIALOGUE)
            ok, _ = session.confirm_constraints()
            self.assertTrue(ok)

            # 候选文件读取为严格只读，原始字节不变
            session.load_candidate_file(cand_path)
            self.assertEqual(cand_path.read_bytes(), raw_bytes)
            self.assertTrue(session.confirmed)
            self.assertEqual(session.run_verification().overall_status, "ALL_PASS")

            # 候选文本变化仅重新检查，不影响确认状态
            session.set_candidate_text(DEMO_CANDIDATE_BAD)
            self.assertTrue(session.confirmed)
            self.assertEqual(session.run_verification().overall_status, "FAIL")

            # 规则变化必须重新确认
            first_rule_id = session.summary.rules[0].id
            session.toggle_rule(first_rule_id, False)
            self.assertFalse(session.confirmed)
            self.assertIsNone(session.last_report)


class TestRegressions(unittest.TestCase):
    def test_regression_1_single_line_goal_and_multi_rules_and_trailing_semantic(self) -> None:
        # ①-a: 单行含目标 + 3条规则，均保留原行号
        s1 = extract_summary("用户：写通知，必须包含「南馆」，不得包含「姓名」，最多12字。")
        self.assertIsNotNone(s1.goal)
        assert s1.goal is not None
        self.assertEqual(s1.goal.text, "写通知")
        self.assertEqual(s1.goal.line_no, 1)
        self.assertEqual(
            [(r.kind, r.value, r.line_no) for r in s1.rules],
            [
                ("must_include", "南馆", 1),
                ("must_not_include", "姓名", 1),
                ("max_chars", 12, 1),
            ],
        )

        # ①-b: 前半句规则、后半句语义要求，后半句不得漏掉且待人工判定
        session = CheckSession()
        s2 = session.load_dialogue("用户：必须包含「南馆」，语气自然。")
        self.assertEqual(
            [(r.kind, r.value, r.line_no) for r in s2.rules],
            [
                ("must_include", "南馆", 1),
                ("manual", "语气自然", 1),
            ],
        )
        ok, _ = session.confirm_constraints()
        self.assertTrue(ok)
        session.set_candidate_text("请前往南馆。")
        rep = session.run_verification()
        self.assertEqual(rep.overall_status, "PENDING")

    def test_regression_2_negated_and_example_not_must_include(self) -> None:
        # ②: “不需要包含「北馆」”与“示例：“必须包含「北馆」””均不得成为必含，留待确认
        s1 = extract_summary("用户：不需要包含「北馆」。")
        self.assertEqual([r for r in s1.rules if r.kind == "must_include"], [])
        self.assertTrue(any("北馆" in u.raw_text for u in s1.uncertain_items))

        s2 = extract_summary("用户：示例：“必须包含「北馆」”。")
        self.assertEqual([r for r in s2.rules if r.kind == "must_include"], [])
        self.assertTrue(any("北馆" in u.raw_text for u in s2.uncertain_items))

    def test_regression_3_manual_add_or_edit_recomputes_conflicts(self) -> None:
        # ③-a: 手工新增冲突约束后无法确认，禁用冲突项后可确认
        session = CheckSession()
        session.load_dialogue("用户：写通知。\n用户：必须包含「东门」。")
        added = session.add_manual_rule("must_not_include", "东门")
        self.assertEqual(len(session.summary.unresolved_conflicts()), 1)
        ok, _ = session.confirm_constraints()
        self.assertFalse(ok)

        session.toggle_rule(added.id, False)
        self.assertEqual(len(session.summary.unresolved_conflicts()), 0)
        ok_after, _ = session.confirm_constraints()
        self.assertTrue(ok_after)

        # ③-b: 手工编辑已有约束造成冲突后无法确认，改回不冲突值后可确认
        session2 = CheckSession()
        session2.load_dialogue("用户：写通知。\n用户：必须包含「东门」。\n用户：不得包含「西门」。")
        not_rule = [r for r in session2.summary.rules if r.kind == "must_not_include"][0]
        session2.edit_rule_value(not_rule.id, "东门")
        self.assertEqual(len(session2.summary.unresolved_conflicts()), 1)
        ok2, _ = session2.confirm_constraints()
        self.assertFalse(ok2)

        session2.edit_rule_value(not_rule.id, "南门")
        self.assertEqual(len(session2.summary.unresolved_conflicts()), 0)
        ok2_after, _ = session2.confirm_constraints()
        self.assertTrue(ok2_after)

    def test_regression_4_read_file_failure_clears_old_candidate_and_blocks_pass(self) -> None:
        # ④: 读文件失败后，旧候选文本与旧结论必须清空，不能再拿旧文本判通过
        with tempfile.TemporaryDirectory() as tmpdir:
            good_file = Path(tmpdir) / "good.txt"
            good_file.write_text(DEMO_CANDIDATE_GOOD, encoding="utf-8")

            session = CheckSession()
            session.load_dialogue(DEMO_DIALOGUE)
            session.confirm_constraints()
            session.load_candidate_file(good_file)
            self.assertEqual(session.run_verification().overall_status, "ALL_PASS")

            # 删除文件后重新读取失败
            good_file.unlink()
            with self.assertRaises(FileNotFoundError):
                session.load_candidate_file(good_file)

            self.assertEqual(session.candidate_text, "")
            self.assertIsNone(session.last_report)
            rep = session.run_verification()
            self.assertEqual(rep.overall_status, "NO_CANDIDATE")

    def test_regression_5_rule_change_clears_manual_judgments_and_dialogue_switch_clears_candidate(
        self,
    ) -> None:
        # ⑤: 修改规则时清空上次人工判定；切换对话时清空旧候选及其路径
        session = CheckSession()
        session.load_dialogue("用户：写通知。\n用户：必须包含「东门」。\n用户：语气自然。")
        session.confirm_constraints()
        session.set_candidate_text("开放日请从东门入场。", file_path="/tmp/demo.txt")
        manual_rule = [r for r in session.summary.rules if r.kind == "manual"][0]
        session.set_manual_judgment(manual_rule.id, "pass")
        self.assertEqual(session.run_verification().overall_status, "ALL_PASS")

        # 修改任意规则 -> 清空上次人工判定
        inc_rule = [r for r in session.summary.rules if r.kind == "must_include"][0]
        session.edit_rule_value(inc_rule.id, "东门")
        self.assertEqual(session.manual_judgments, {})
        self.assertFalse(session.confirmed)

        # 重新确认后，由于上次人工判定已清空，应回到 PENDING 而非沿用旧的 pass
        session.confirm_constraints()
        self.assertEqual(session.run_verification().overall_status, "PENDING")

        # 切换对话 -> 清空旧候选及其路径
        session.load_dialogue("用户：写新任务。\n用户：必须包含「西门」。")
        self.assertEqual(session.candidate_text, "")
        self.assertIsNone(session.candidate_file_path)
        self.assertEqual(session.manual_judgments, {})
        self.assertIsNone(session.last_report)

    def test_disabled_rules_section_and_enabled_pass_wording(self) -> None:
        session = CheckSession()
        session.load_dialogue(DEMO_DIALOGUE)
        # 取消勾选“不得包含「手机号」”
        not_rule = [r for r in session.summary.rules if r.kind == "must_not_include"][0]
        session.toggle_rule(not_rule.id, False)

        ok, _ = session.confirm_constraints()
        self.assertTrue(ok)
        session.set_candidate_text("开放日请从东门入场，留下手机号。")
        rep = session.run_verification()

        self.assertEqual(rep.overall_status, "ALL_PASS")
        self.assertIn("已启用条件通过", rep.overall_label)
        self.assertIn("通过 2 项", rep.overall_label)
        self.assertIn("本轮未启用 1 项", rep.overall_label)
        self.assertNotIn("全部通过", rep.overall_label)
        self.assertEqual(len(rep.items), 2)
        self.assertEqual(len(rep.disabled_rules), 1)
        self.assertFalse(any(i.status == "PENDING" for i in rep.items))

        text = rep.format_text()
        self.assertIn("本轮未启用", text)
        self.assertIn("第 3 行", text)
        self.assertIn("用户：不得包含「手机号」。", text)

    def test_conflict_displays_both_raw_sentences_and_line_numbers(self) -> None:
        dialogue = """用户：写公告。
用户：必须包含「东门」。
用户：不得包含「东门」。"""
        summary = extract_summary(dialogue)
        self.assertEqual(len(summary.conflicts), 1)
        desc = summary.conflicts[0].description
        self.assertIn("第 2 行", desc)
        self.assertIn("用户：必须包含「东门」。", desc)
        self.assertIn("第 3 行", desc)
        self.assertIn("用户：不得包含「东门」。", desc)

    def test_dirty_dialogue_and_dirty_goal_block_confirm_and_copy(self) -> None:
        session = CheckSession()
        session.load_dialogue(DEMO_DIALOGUE)
        ok, _ = session.confirm_constraints()
        self.assertTrue(ok)
        can_copy, handoff = session.get_copyable_handoff()
        self.assertTrue(can_copy)
        self.assertIn("写一条开放日通知", handoff)

        # 修改对话框但未重新提取：不能确认旧规则，也不能复制
        modified_dialogue = DEMO_DIALOGUE + "\n用户：必须包含「北门」。"
        ok_confirm, msg_confirm = session.confirm_constraints(current_dialogue=modified_dialogue)
        self.assertFalse(ok_confirm)
        self.assertIn("提取", msg_confirm)
        self.assertFalse(session.confirmed)
        can_copy2, _ = session.get_copyable_handoff(current_dialogue=modified_dialogue)
        self.assertFalse(can_copy2)

        # 重新提取并确认后恢复正常
        session.load_dialogue(modified_dialogue)
        ok_re, _ = session.confirm_constraints()
        self.assertTrue(ok_re)

        # 修改目标但未点“更新目标”：不能拿旧目标复制，也不能直接确认
        can_copy_stale_goal, msg_goal = session.get_copyable_handoff(current_goal="写一份新通知")
        self.assertFalse(can_copy_stale_goal)
        self.assertIn("更新目标", msg_goal)
        ok_stale_goal, _ = session.confirm_constraints(current_goal="写一份新通知")
        self.assertFalse(ok_stale_goal)

        # 点击更新目标并重新确认后，可复制新目标
        session.set_goal("写一份新通知")
        ok_new, _ = session.confirm_constraints(current_goal="写一份新通知")
        self.assertTrue(ok_new)
        can_copy_new, handoff_new = session.get_copyable_handoff(current_goal="写一份新通知")
        self.assertTrue(can_copy_new)
        self.assertIn("写一份新通知", handoff_new)
        self.assertNotIn("写一条开放日通知", handoff_new)


if __name__ == "__main__":
    unittest.main()
