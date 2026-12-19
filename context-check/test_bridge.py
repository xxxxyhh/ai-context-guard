"""Context Check 第一阶段双向共享桥接测试（仅使用 Python 标准库 unittest）。

使用临时目录可重放测试：
- setup 官方事件结构（.agents/hooks.json 无内层 hooks）、绝对路径、拒绝覆盖与符号链接逃逸
- Codex 不透明 UUID turn_id 配对、重复转发去重、未知/迟到 Stop 不影响当前轮次或其他会话
- Antigravity invocationNum 重置 + initialNumSteps + Stop 周期、防重复注入与忽略自身注入
- 缺失/越界 cwd 拒收、禁用 app 拒绝写入与分享、任务名校验、未知语义不存入 manual、敏感内容不传输
- set-file 每轮提交前基线检查（旧成品未更新首轮 Stop 须为 STALE_CANDIDATE）、手动 verify 保留
- 6 个方案核心场景与并发写锁
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import bridge


BRIDGE_PATH = Path(__file__).resolve().parent / "bridge.py"


def run_cli(*args: str, stdin_json: dict | None = None) -> subprocess.CompletedProcess:
    input_text = json.dumps(stdin_json, ensure_ascii=False) if stdin_json is not None else None
    return subprocess.run(
        [sys.executable, str(BRIDGE_PATH), *args],
        input=input_text,
        text=True,
        capture_output=True,
        check=False,
    )


class TestSetupAndSecurity(unittest.TestCase):
    def test_setup_official_agents_structure_and_refuses_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir) / "sandbox-ws"
            res = run_cli("setup", "--workspace", str(ws))
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            codex_hooks = ws / ".codex" / "hooks.json"
            agents_hooks = ws / ".agents" / "hooks.json"
            dsh_hooks = ws / ".dsh" / "hooks.json"
            dsh_patch = ws / ".dsh" / "cordis.patch.yml"
            gitignore = ws / ".context-check" / ".gitignore"
            self.assertTrue(codex_hooks.exists())
            self.assertTrue(agents_hooks.exists())
            self.assertTrue(dsh_hooks.exists())
            self.assertTrue(dsh_patch.exists())
            self.assertEqual(gitignore.read_text(encoding="utf-8").strip(), "*")

            codex_cfg = json.loads(codex_hooks.read_text(encoding="utf-8"))
            agents_cfg = json.loads(agents_hooks.read_text(encoding="utf-8"))
            dsh_cfg = json.loads(dsh_hooks.read_text(encoding="utf-8"))
            dsh_cmd = dsh_cfg["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
            self.assertIn("--app dsh --event UserPromptSubmit", dsh_cmd)
            self.assertIn("@deepseek-ai/dsh-hooks-codex", dsh_patch.read_text(encoding="utf-8"))

            # Codex 保留 hooks 包装结构
            codex_cmd = codex_cfg["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
            self.assertIn(str(Path(sys.executable).resolve()), codex_cmd)
            self.assertIn(str(BRIDGE_PATH), codex_cmd)
            self.assertIn(str(ws.resolve()), codex_cmd)

            # Antigravity 官方工作区结构：顶层自定名 -> 事件映射，无内层 hooks
            self.assertIn("context-check", agents_cfg)
            self.assertNotIn("hooks", agents_cfg)
            ag_pre = agents_cfg["context-check"]["PreInvocation"]
            ag_stop = agents_cfg["context-check"]["Stop"]
            self.assertEqual(ag_pre[0]["type"], "command")
            self.assertNotIn("hooks", ag_pre[0])
            self.assertIn("--app antigravity --event PreInvocation", ag_pre[0]["command"])
            self.assertEqual(ag_stop[0]["type"], "command")
            self.assertNotIn("hooks", ag_stop[0])
            self.assertIn("--app antigravity --event Stop", ag_stop[0]["command"])

            # 拒绝覆盖已有配置
            res2 = run_cli("setup", "--workspace", str(ws))
            self.assertNotEqual(res2.returncode, 0)
            self.assertIn("拒绝覆盖", res2.stderr)

    def test_symlink_escape_rejected_for_setup_state_and_candidate_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            ws = Path(tmp1) / "ws"
            ws.mkdir()
            outside = Path(tmp2)
            outside_file = outside / "secret.txt"
            outside_file.write_text("秘密", encoding="utf-8")

            # .agents 为指向外部的符号链接 -> setup 拒绝
            (ws / ".agents").symlink_to(outside)
            res = run_cli("setup", "--workspace", str(ws))
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("符号链接", res.stderr)

            # .context-check 为指向外部的符号链接 -> 拒绝写入
            ws2 = Path(tmp1) / "ws2"
            ws2.mkdir()
            (ws2 / ".context-check").symlink_to(outside)
            with self.assertRaises(ValueError):
                bridge.handle_hook(
                    "codex",
                    "UserPromptSubmit",
                    ws2,
                    {
                        "session_id": "s1",
                        "turn_id": "t1",
                        "cwd": str(ws2),
                        "prompt": "【接续 逃逸测试】 必须包含「南馆」。",
                    },
                )

            # set-file 指向外部文件或符号链接 -> 拒绝
            ws3 = Path(tmp1) / "ws3"
            ws3.mkdir()
            bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws3,
                {
                    "session_id": "s1",
                    "turn_id": "t1",
                    "cwd": str(ws3),
                    "prompt": "【接续 路径校验】 必须包含「南馆」。",
                },
            )
            r_rel = run_cli(
                "set-file", "--workspace", str(ws3), "--task", "路径校验", "--file", str(outside_file)
            )
            self.assertNotEqual(r_rel.returncode, 0)

            link_file = ws3 / "escape.txt"
            link_file.symlink_to(outside_file)
            r_sym = run_cli(
                "set-file", "--workspace", str(ws3), "--task", "路径校验", "--file", str(link_file)
            )
            self.assertNotEqual(r_sym.returncode, 0)

    def test_missing_or_outside_cwd_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            ws = Path(tmp1)
            outside = Path(tmp2)

            # 缺少 cwd 拒收
            out_missing = bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "s1",
                    "turn_id": "uuid-1",
                    "prompt": "【接续 缺失路径】 必须包含「南馆」。",
                },
            )
            self.assertEqual(out_missing, {})
            self.assertEqual(bridge._read_state_readonly(ws)["tasks"], {})

            # 越界 cwd 拒收
            out_outside = bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "s1",
                    "turn_id": "uuid-2",
                    "cwd": str(outside),
                    "prompt": "【接续 越界测试】 必须包含「南馆」。",
                },
            )
            self.assertEqual(out_outside, {})
            self.assertEqual(bridge._read_state_readonly(ws)["tasks"], {})

            # 仅传 Antigravity workspacePaths 数组且命中工作区时允许接收
            bridge.handle_hook(
                "antigravity",
                "PreInvocation",
                ws,
                {
                    "conversationId": "ag-ws-paths",
                    "invocationNum": 0,
                    "workspacePaths": [str(ws)],
                    "lastUserInput": "【接续 路径数组】 必须包含「南馆」。",
                },
            )
            self.assertIn("路径数组", bridge._read_state_readonly(ws)["tasks"])

    def test_invalid_task_name_and_sensitive_content_and_unbound(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)

            # 未绑定会话
            out_u = bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {"session_id": "unbound", "turn_id": "u1", "cwd": str(ws), "prompt": "必须包含「东门」。"},
            )
            self.assertEqual(out_u, {})

            # 非法任务名（含特殊符号/路径分隔符）
            out_bad_name = bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "s-bad",
                    "turn_id": "u2",
                    "cwd": str(ws),
                    "prompt": "【接续 ../bad/name】 必须包含「东门」。",
                },
            )
            self.assertEqual(out_bad_name, {})
            self.assertEqual(bridge._read_state_readonly(ws)["tasks"], {})

            # 敏感内容（手机号/邮箱/密钥）不自动采集或注入
            bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "s-sec",
                    "turn_id": "u3",
                    "cwd": str(ws),
                    "prompt": "【接续 敏感任务】 写通知，联系人 13812345678，密钥：sk-abcdefghijklmnop",
                },
            )
            st = bridge._read_state_readonly(ws)["tasks"]["敏感任务"]
            self.assertIsNone(st["goal"])
            self.assertEqual(st["rules"], [])
            self.assertTrue(st["pending_items"])
            preview = bridge.build_trusted_injection(st, "antigravity")
            self.assertIsNone(preview)

    def test_unknown_semantic_not_saved_as_manual_or_injected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "s-sem",
                    "turn_id": "u1",
                    "cwd": str(ws),
                    "prompt": "【接续 语义任务】 写通知，必须包含「南馆」，语气温暖自然且贴近内部同学口吻。",
                },
            )
            task = bridge._read_state_readonly(ws)["tasks"]["语义任务"]
            self.assertEqual([r["kind"] for r in task["rules"]], ["must_include"])
            self.assertTrue(task["pending_items"])
            injected = bridge.build_trusted_injection(task, "antigravity")
            self.assertIsNotNone(injected)
            assert injected is not None
            self.assertIn("南馆", injected)
            self.assertNotIn("语气温暖自然", injected)


class TestSixPlanScenariosAndTurnTracking(unittest.TestCase):
    def test_scenario_1_bidirectional_no_history_injection_and_ag_turn_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            out_file = ws / "notice.txt"

            # 1) Codex 首轮绑定并提出三条约束
            bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "codex-s1",
                    "turn_id": "uuid-aaa-111",
                    "cwd": str(ws),
                    "prompt": "【接续 南馆通知】 写通知，必须包含「南馆」，不得包含「姓名」，最多 30 字。",
                },
            )
            # Stop 收到助手建议 50 字（绝不能转为用户要求）
            bridge.handle_hook(
                "codex",
                "Stop",
                ws,
                {
                    "session_id": "codex-s1",
                    "turn_id": "uuid-aaa-111",
                    "cwd": str(ws),
                    "last_assistant_message": "建议改成 50 字。",
                },
            )

            # 2) Codex 第二轮显式改为最多 12 字；注入中不带历史数字 30 或助手数字 50
            out2 = bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "codex-s1",
                    "turn_id": "uuid-bbb-222",
                    "cwd": str(ws),
                    "prompt": "改为最多 12 字。",
                },
            )
            ctx2 = out2["hookSpecificOutput"]["additionalContext"]
            self.assertIn("南馆", ctx2)
            self.assertIn("姓名", ctx2)
            self.assertNotIn("30", ctx2)
            self.assertNotIn("50", ctx2)

            # 3) Antigravity PreInvocation：invocationNum=0, initialNumSteps=10 首次注入
            run_cli("set-file", "--workspace", str(ws), "--task", "南馆通知", "--file", str(out_file))
            ag_t1_call0 = bridge.handle_hook(
                "antigravity",
                "PreInvocation",
                ws,
                {
                    "conversationId": "ag-conv-1",
                    "invocationNum": 0,
                    "initialNumSteps": 10,
                    "cwd": str(ws),
                    "lastUserInput": "【接续 南馆通知】 请输出到文件。",
                },
            )
            injected = ag_t1_call0["injectSteps"][0]["userMessage"]
            self.assertIn("必须包含「南馆」", injected)
            self.assertIn("不得包含「姓名」", injected)
            self.assertIn("最多 12 字", injected)
            self.assertNotIn("30", injected)
            self.assertNotIn("50", injected)

            # 同轮内工具调用后的续调模型调用（invocationNum=1，即使 initialNumSteps 增长为 12）不重复注入
            ag_t1_call1 = bridge.handle_hook(
                "antigravity",
                "PreInvocation",
                ws,
                {
                    "conversationId": "ag-conv-1",
                    "invocationNum": 1,
                    "initialNumSteps": 12,
                    "cwd": str(ws),
                    "lastUserInput": "【接续 南馆通知】 请输出到文件。",
                },
            )
            self.assertEqual(ag_t1_call1, {})

            # 忽略自己注入的文本
            ag_echo = bridge.handle_hook(
                "antigravity",
                "PreInvocation",
                ws,
                {
                    "conversationId": "ag-conv-1",
                    "invocationNum": 0,
                    "initialNumSteps": 11,
                    "cwd": str(ws),
                    "lastUserInput": injected,
                },
            )
            self.assertEqual(ag_echo, {})

            # 写入合格文件后 Stop -> 通过
            out_file.write_text("请前往南馆。", encoding="utf-8")
            bridge.handle_hook(
                "antigravity",
                "Stop",
                ws,
                {"conversationId": "ag-conv-1", "invocationNum": 1, "cwd": str(ws)},
            )
            st1 = bridge._read_state_readonly(ws)["tasks"]["南馆通知"]
            self.assertEqual(st1["last_verification"]["overall_status"], "ALL_PASS")

            # 下一用户轮次 invocationNum 重置为 0，initialNumSteps 变为 14 -> 应当重新注入并清空旧 ALL_PASS
            ag_t2_call0 = bridge.handle_hook(
                "antigravity",
                "PreInvocation",
                ws,
                {
                    "conversationId": "ag-conv-1",
                    "invocationNum": 0,
                    "initialNumSteps": 14,
                    "cwd": str(ws),
                    "lastUserInput": "请再润色一下。",
                },
            )
            self.assertIn("injectSteps", ag_t2_call0)
            st2 = bridge._read_state_readonly(ws)["tasks"]["南馆通知"]
            self.assertIsNone(st2["last_verification"])

    def test_scenario_2_unrelated_task_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "s-south",
                    "turn_id": "u1",
                    "cwd": str(ws),
                    "prompt": "【接续 南馆通知】 必须包含「南馆」。",
                },
            )
            out_other = bridge.handle_hook(
                "antigravity",
                "PreInvocation",
                ws,
                {
                    "conversationId": "ag-other",
                    "invocationNum": 0,
                    "cwd": str(ws),
                    "lastUserInput": "【接续 导出检查】 检验文件",
                },
            )
            injected = out_other.get("injectSteps", [{}])[0].get("userMessage", "")
            self.assertNotIn("南馆", injected)
            self.assertNotIn("检验员", injected)

    def test_scenario_3_opaque_uuid_pairing_duplicate_and_cross_session_late_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            # 两个会话绑定同一任务；turn_id 为不透明 UUID（尾数无顺序意义）
            bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "s-a",
                    "turn_id": "99999999-aaaa-bbbb-cccc-000000000999",
                    "cwd": str(ws),
                    "prompt": "【接续 配对测试】 写通知，必须包含「东门」。",
                },
            )
            # 同一会话提交新轮次（UUID 尾数更小 0001）
            bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "s-a",
                    "turn_id": "11111111-aaaa-bbbb-cccc-000000000001",
                    "cwd": str(ws),
                    "prompt": "继续",
                },
            )
            # 当前轮次完成（通过）
            bridge.handle_hook(
                "codex",
                "Stop",
                ws,
                {
                    "session_id": "s-a",
                    "turn_id": "11111111-aaaa-bbbb-cccc-000000000001",
                    "cwd": str(ws),
                    "last_assistant_message": "请从东门入场。",
                },
            )
            st1 = bridge._read_state_readonly(ws)["tasks"]["配对测试"]
            audit_len = len(st1["audit_log"])
            self.assertEqual(st1["last_verification"]["overall_status"], "ALL_PASS")

            # 重复转发同一 Stop -> 不重复计数
            bridge.handle_hook(
                "codex",
                "Stop",
                ws,
                {
                    "session_id": "s-a",
                    "turn_id": "11111111-aaaa-bbbb-cccc-000000000001",
                    "cwd": str(ws),
                    "last_assistant_message": "坏回答",
                },
            )
            st_dup = bridge._read_state_readonly(ws)["tasks"]["配对测试"]
            self.assertEqual(len(st_dup["audit_log"]), audit_len)
            self.assertEqual(st_dup["last_verification"]["overall_status"], "ALL_PASS")

            # 迟到的旧 UUID（尾数 999 更大但已不是最近提交）-> 忽略，不得覆盖结果
            bridge.handle_hook(
                "codex",
                "Stop",
                ws,
                {
                    "session_id": "s-a",
                    "turn_id": "99999999-aaaa-bbbb-cccc-000000000999",
                    "cwd": str(ws),
                    "last_assistant_message": "迟到的旧坏回答",
                },
            )
            # 未知会话或未知 turn_id 的 Stop -> 忽略
            bridge.handle_hook(
                "codex",
                "Stop",
                ws,
                {
                    "session_id": "s-a",
                    "turn_id": "unknown-uuid",
                    "cwd": str(ws),
                    "last_assistant_message": "未知坏回答",
                },
            )
            st_after = bridge._read_state_readonly(ws)["tasks"]["配对测试"]
            self.assertEqual(st_after["last_verification"]["overall_status"], "ALL_PASS")
            self.assertEqual(
                st_after["last_verification"]["turn_id"],
                "11111111-aaaa-bbbb-cccc-000000000001",
            )

    def test_scenario_4_conflict_displays_sources_and_resolves(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "s4",
                    "turn_id": "u1",
                    "cwd": str(ws),
                    "prompt": "【接续 冲突任务】 写通知，必须包含「东门」。",
                },
            )
            bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "s4",
                    "turn_id": "u2",
                    "cwd": str(ws),
                    "prompt": "不得包含「东门」。",
                },
            )
            bridge.handle_hook(
                "codex",
                "Stop",
                ws,
                {
                    "session_id": "s4",
                    "turn_id": "u2",
                    "cwd": str(ws),
                    "last_assistant_message": "请从东门入场。",
                },
            )
            task = bridge._read_state_readonly(ws)["tasks"]["冲突任务"]
            self.assertEqual(len(task["conflicts"]), 1)
            self.assertEqual(task["last_verification"]["overall_status"], "CONFLICT")

            keep_id = task["conflicts"][0]["rule_ids"][0]
            self.assertEqual(
                run_cli("resolve-conflict", "--workspace", str(ws), "--task", "冲突任务", "--keep", keep_id).returncode,
                0,
            )
            bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {"session_id": "s4", "turn_id": "u3", "cwd": str(ws), "prompt": "再检查"},
            )
            bridge.handle_hook(
                "codex",
                "Stop",
                ws,
                {
                    "session_id": "s4",
                    "turn_id": "u3",
                    "cwd": str(ws),
                    "last_assistant_message": "请从东门入场。",
                },
            )
            self.assertEqual(
                bridge._read_state_readonly(ws)["tasks"]["冲突任务"]["last_verification"]["overall_status"],
                "ALL_PASS",
            )

    def test_scenario_5_baseline_stale_old_file_on_first_stop_and_manual_verify(self) -> None:
        """提交前已存在的旧成品未更新，首次 Stop 必须返回 STALE_CANDIDATE；手动 verify 仍可核验。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            out_file = ws / "draft.txt"
            out_file.write_text("请从东门入场。", encoding="utf-8")

            # 创建任务并 set-file 指向已存在的旧合格文件
            bridge.handle_hook(
                "antigravity",
                "PreInvocation",
                ws,
                {
                    "conversationId": "ag5",
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "cwd": str(ws),
                    "lastUserInput": "【接续 基线核验】 写通知，必须包含「东门」。",
                },
            )
            run_cli("set-file", "--workspace", str(ws), "--task", "基线核验", "--file", str(out_file))
            bridge.handle_hook(
                "antigravity",
                "Stop",
                ws,
                {"conversationId": "ag5", "invocationNum": 0, "cwd": str(ws)},
            )

            # 新一轮提交：此时记录旧成品的 baseline_sig；本轮不修改文件 -> 首次 Stop 必须是 STALE_CANDIDATE
            bridge.handle_hook(
                "antigravity",
                "PreInvocation",
                ws,
                {
                    "conversationId": "ag5",
                    "invocationNum": 0,
                    "initialNumSteps": 5,
                    "cwd": str(ws),
                    "lastUserInput": "请重新生成一份。",
                },
            )
            bridge.handle_hook(
                "antigravity",
                "Stop",
                ws,
                {"conversationId": "ag5", "invocationNum": 0, "cwd": str(ws)},
            )
            st = bridge._read_state_readonly(ws)["tasks"]["基线核验"]
            self.assertEqual(st["last_verification"]["overall_status"], "STALE_CANDIDATE")

            # 手动 verify 仍可显式核验已有文件
            ver = run_cli("verify", "--workspace", str(ws), "--task", "基线核验")
            self.assertEqual(ver.returncode, 0)
            self.assertIn("已启用条件通过", ver.stdout)

    def test_antigravity_stop_forces_reread_and_retry_once_on_fail(self) -> None:
        """Antigravity 输出核验失败时，Stop 返回 decision=continue 要求重读原文并重写；最多触发 1 次。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            out_file = ws / "meow.txt"

            bridge.handle_hook(
                "antigravity",
                "PreInvocation",
                ws,
                {
                    "conversationId": "ag-retry",
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "cwd": str(ws),
                    "lastUserInput": "【接续 喵重试】 写一句话，必须包含「喵」。",
                },
            )
            run_cli("set-file", "--workspace", str(ws), "--task", "喵重试", "--file", str(out_file))

            # 首次写入不含「喵」的失败内容 -> Stop 应返回 decision=continue 并提示重读原文
            out_file.write_text("今天天气很好。", encoding="utf-8")
            stop1 = bridge.handle_hook(
                "antigravity",
                "Stop",
                ws,
                {
                    "conversationId": "ag-retry",
                    "cwd": str(ws),
                    "terminationReason": "NO_TOOL_CALL",
                    "continuationActive": False,
                },
            )
            self.assertEqual(stop1.get("decision"), "continue")
            self.assertIn("重新阅读原文", stop1.get("reason", ""))
            self.assertIn("喵", stop1.get("reason", ""))

            # 二次重写为包含「喵」的内容 -> 第二次 Stop 应通过并返回 {}
            out_file.write_text("今天天气很好喵。", encoding="utf-8")
            stop2 = bridge.handle_hook(
                "antigravity",
                "Stop",
                ws,
                {
                    "conversationId": "ag-retry",
                    "cwd": str(ws),
                    "terminationReason": "NO_TOOL_CALL",
                    "continuationActive": True,
                },
            )
            self.assertEqual(stop2, {})
            st = bridge._read_state_readonly(ws)["tasks"]["喵重试"]
            self.assertEqual(st["last_verification"]["overall_status"], "ALL_PASS")

            # 新一轮再次连续两次失败 -> 第二次带 continuationActive=True 不再死循环
            bridge.handle_hook(
                "antigravity",
                "PreInvocation",
                ws,
                {
                    "conversationId": "ag-retry",
                    "invocationNum": 0,
                    "initialNumSteps": 8,
                    "cwd": str(ws),
                    "lastUserInput": "再写一句。",
                },
            )
            out_file.write_text("第一遍仍不含关键词。", encoding="utf-8")
            s_fail_1 = bridge.handle_hook(
                "antigravity",
                "Stop",
                ws,
                {"conversationId": "ag-retry", "cwd": str(ws), "continuationActive": False},
            )
            self.assertEqual(s_fail_1.get("decision"), "continue")

            out_file.write_text("第二遍还是不含关键词。", encoding="utf-8")
            s_fail_2 = bridge.handle_hook(
                "antigravity",
                "Stop",
                ws,
                {"conversationId": "ag-retry", "cwd": str(ws), "continuationActive": True},
            )
            self.assertEqual(s_fail_2, {})

    def test_dsh_bidirectional_sync_and_fail_block_retry(self) -> None:
        """Antigravity -> DeepSeek harness (dsh) 接续注入，及 dsh Stop 失败返回 block 要求重读原文并重写。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            out_file = ws / "dsh_notice.txt"

            # 1) Antigravity 建立任务与约束
            bridge.handle_hook(
                "antigravity",
                "PreInvocation",
                ws,
                {
                    "conversationId": "ag-src",
                    "invocationNum": 0,
                    "initialNumSteps": 1,
                    "cwd": str(ws),
                    "lastUserInput": "【接续 南馆通知】 写通知，必须包含「南馆」，不得包含「姓名」，最多 12 字。",
                },
            )
            bridge.handle_hook("antigravity", "Stop", ws, {"conversationId": "ag-src", "cwd": str(ws)})
            run_cli("set-file", "--workspace", str(ws), "--task", "南馆通知", "--file", str(out_file))

            # 2) DeepSeek harness (dsh) 接续同一任务（无 turn_id 也兼容）-> 自动注入约束
            dsh_in = bridge.handle_hook(
                "dsh",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "dsh-s1",
                    "cwd": str(ws),
                    "prompt": "【接续 南馆通知】 请输出到 dsh_notice.txt",
                },
            )
            ctx = dsh_in["hookSpecificOutput"]["additionalContext"]
            self.assertIn("必须包含「南馆」", ctx)
            self.assertIn("不得包含「姓名」", ctx)
            self.assertIn("最多 12 字", ctx)

            # 3) dsh 首次写入违规内容 -> Stop 返回 decision=block 要求重读原文并重写
            out_file.write_text("北馆欢迎，请留姓名。", encoding="utf-8")
            dsh_stop1 = bridge.handle_hook(
                "dsh",
                "Stop",
                ws,
                {"session_id": "dsh-s1", "cwd": str(ws), "stop_hook_active": False},
            )
            self.assertEqual(dsh_stop1.get("decision"), "block")
            self.assertIn("重新阅读原文", dsh_stop1.get("reason", ""))

            # 4) dsh 二次重写合格内容 -> Stop 通过并返回 {}
            out_file.write_text("南馆今日开放。", encoding="utf-8")
            dsh_stop2 = bridge.handle_hook(
                "dsh",
                "Stop",
                ws,
                {"session_id": "dsh-s1", "cwd": str(ws), "stop_hook_active": True},
            )
            self.assertEqual(dsh_stop2, {})
            st = bridge._read_state_readonly(ws)["tasks"]["南馆通知"]
            self.assertEqual(st["last_verification"]["overall_status"], "ALL_PASS")

    def test_scenario_6_pause_deny_app_rejects_write_and_share_and_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "s6",
                    "turn_id": "u1",
                    "cwd": str(ws),
                    "prompt": "【接续 隐私任务】 写摘要，必须包含「南馆」。",
                },
            )

            # 禁用 Antigravity：拒绝写入新规则 AND 拒绝分享
            self.assertEqual(
                run_cli("deny-app", "--workspace", str(ws), "--task", "隐私任务", "--app", "antigravity").returncode,
                0,
            )
            ag_denied = bridge.handle_hook(
                "antigravity",
                "PreInvocation",
                ws,
                {
                    "conversationId": "ag6",
                    "invocationNum": 0,
                    "cwd": str(ws),
                    "lastUserInput": "【接续 隐私任务】 不得包含「手机号」。",
                },
            )
            self.assertEqual(ag_denied, {})
            self.assertEqual(len(bridge._read_state_readonly(ws)["tasks"]["隐私任务"]["rules"]), 1)

            # 暂停任务：不采集也不分享
            self.assertEqual(run_cli("pause", "--workspace", str(ws), "--task", "隐私任务").returncode, 0)
            codex_p = bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {
                    "session_id": "s6",
                    "turn_id": "u2",
                    "cwd": str(ws),
                    "prompt": "不得包含「手机号」。",
                },
            )
            self.assertEqual(codex_p, {})
            self.assertEqual(len(bridge._read_state_readonly(ws)["tasks"]["隐私任务"]["rules"]), 1)

            # 恢复、undo、status、preview、unbind、clear
            run_cli("resume", "--workspace", str(ws), "--task", "隐私任务")
            bridge.handle_hook(
                "codex",
                "UserPromptSubmit",
                ws,
                {"session_id": "s6", "turn_id": "u3", "cwd": str(ws), "prompt": "不得包含「手机号」。"},
            )
            self.assertEqual(len(bridge._read_state_readonly(ws)["tasks"]["隐私任务"]["rules"]), 2)
            self.assertEqual(run_cli("undo", "--workspace", str(ws), "--task", "隐私任务").returncode, 0)
            self.assertEqual(len(bridge._read_state_readonly(ws)["tasks"]["隐私任务"]["rules"]), 1)
            self.assertEqual(run_cli("status", "--workspace", str(ws), "--task", "隐私任务").returncode, 0)
            self.assertEqual(run_cli("preview", "--workspace", str(ws), "--task", "隐私任务", "--app", "codex").returncode, 0)
            self.assertEqual(
                run_cli("unbind", "--workspace", str(ws), "--app", "codex", "--session", "s6").returncode, 0
            )
            self.assertEqual(run_cli("clear", "--workspace", str(ws)).returncode, 0)
            self.assertEqual(bridge._read_state_readonly(ws)["tasks"], {})

            # 并发写入安全
            def worker(idx: int) -> None:
                bridge.handle_hook(
                    "codex",
                    "UserPromptSubmit",
                    ws,
                    {
                        "session_id": f"conc-{idx}",
                        "turn_id": f"uuid-{idx}",
                        "cwd": str(ws),
                        "prompt": f"【接续 并发任务】 必须包含「词{idx}」。",
                    },
                )

            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(worker, range(12)))
            self.assertEqual(len(bridge._read_state_readonly(ws)["tasks"]["并发任务"]["rules"]), 12)


if __name__ == "__main__":
    unittest.main()
