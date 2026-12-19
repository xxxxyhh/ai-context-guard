"""Context Check 桌面原型（仅使用 Python 3 标准库 + Tkinter）。

在 PyCharm 或终端中直接运行本文件即可启动：
    python3 main.py
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sys
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Dict, Optional, Tuple

from checker import (
    CheckSession,
    DEMO_CANDIDATE_BAD,
    DEMO_CANDIDATE_GOOD,
    DEMO_DIALOGUE,
    VerificationReport,
    read_utf8_file_readonly,
)


RULE_KIND_LABELS = {
    "must_include": "必须包含",
    "must_not_include": "不得包含",
    "max_chars": "最多字数",
    "manual": "语义/人工判断",
}

LABEL_TO_RULE_KIND = {v: k for k, v in RULE_KIND_LABELS.items()}


class ContextCheckApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Context Check — 跨 AI 对话约束核验（试验版）")
        self.root.geometry("1240x820")
        self.root.minsize(980, 680)

        self.session = CheckSession()
        self._rule_vars: Dict[str, tk.BooleanVar] = {}
        self._suppress_dialogue_event = False
        self._suppress_candidate_event = False
        self._suppress_goal_event = False

        # 候选文件变更复查状态（仅监控用户显式选择的单个文件，退出即停，只读）
        self._watch_enabled_var = tk.BooleanVar(value=False)
        self._watch_after_id: Optional[str] = None
        self._last_file_sig: Optional[Tuple[int, int]] = None

        self._build_ui()
        self._bind_shortcuts()
        self._refresh_all()

    def _bind_shortcuts(self) -> None:
        """绑定不与复制粘贴冲突的快捷键（macOS 用 Command，其他平台用 Ctrl）。"""
        mod = "Command" if sys.platform == "darwin" else "Control"
        shortcuts = [
            ("1", self.on_load_demo),
            ("2", self.on_extract),
            ("3", self.on_confirm),
            ("4", self.on_fill_good_demo),
            ("5", self.on_fill_bad_demo),
        ]
        for key, handler in shortcuts:
            self.root.bind_all(
                f"<{mod}-Key-{key}>",
                lambda _e, fn=handler: (fn(), "break")[1],
            )

    def _build_ui(self) -> None:
        # 顶部工具栏
        top = ttk.Frame(self.root, padding=(10, 8))
        top.pack(fill=tk.X)

        ttk.Button(top, text="载入演示样例", command=self.on_load_demo).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(top, text="打开对话文件", command=self.on_open_dialogue_file).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(top, text="提取摘要草稿", command=self.on_extract).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(top, text="重置全部", command=self.on_reset).pack(side=tk.LEFT, padx=(0, 12))

        self.status_var = tk.StringVar(value="就绪：请粘贴或打开对话，然后点击“提取摘要草稿”。")
        ttk.Label(top, textvariable=self.status_var).pack(side=tk.LEFT)

        ttk.Separator(self.root, orient=tk.HORIZONTAL).pack(fill=tk.X)

        # 主体左右分栏
        paned = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=10, pady=8)

        left = ttk.Frame(paned)
        right = ttk.Frame(paned)
        paned.add(left, weight=1)
        paned.add(right, weight=1)

        self._build_left_panel(left)
        self._build_right_panel(right)

    def _build_left_panel(self, parent: ttk.Frame) -> None:
        # 1. 对话输入区
        dlg_frame = ttk.LabelFrame(parent, text="1. 对话文本（支持 用户：/助手：/User:/Assistant:）", padding=6)
        dlg_frame.pack(fill=tk.BOTH, expand=False, pady=(0, 8))

        self.dialogue_text = tk.Text(dlg_frame, height=8, wrap=tk.WORD, font=("TkDefaultFont", 11))
        dlg_scroll = ttk.Scrollbar(dlg_frame, orient=tk.VERTICAL, command=self.dialogue_text.yview)
        self.dialogue_text.configure(yscrollcommand=dlg_scroll.set)
        self.dialogue_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        dlg_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.dialogue_text.bind("<<Modified>>", self._on_dialogue_modified)

        # 2. 结构化摘要草稿与约束确认
        summary_frame = ttk.LabelFrame(parent, text="2. 摘要草稿、约束编辑与确认", padding=6)
        summary_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        # 任务目标行
        goal_row = ttk.Frame(summary_frame)
        goal_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(goal_row, text="任务目标：").pack(side=tk.LEFT)
        self.goal_var = tk.StringVar()
        self.goal_var.trace_add("write", self._on_goal_var_changed)
        self.goal_entry = ttk.Entry(goal_row, textvariable=self.goal_var)
        self.goal_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 6))
        ttk.Button(goal_row, text="更新目标", command=self.on_update_goal).pack(side=tk.LEFT)
        self.goal_source_var = tk.StringVar(value="")
        ttk.Label(goal_row, textvariable=self.goal_source_var).pack(side=tk.LEFT, padx=(6, 0))

        # 冲突提示区（动态填充）
        self.conflict_frame = ttk.Frame(summary_frame)
        self.conflict_frame.pack(fill=tk.X, pady=(0, 4))

        # 约束勾选与编辑区（带滚动条）
        rules_box = ttk.Frame(summary_frame)
        rules_box.pack(fill=tk.BOTH, expand=True, pady=(0, 6))

        self.rules_canvas = tk.Canvas(rules_box, height=130, highlightthickness=0)
        rules_scroll = ttk.Scrollbar(rules_box, orient=tk.VERTICAL, command=self.rules_canvas.yview)
        self.rules_inner = ttk.Frame(self.rules_canvas)
        self.rules_inner.bind(
            "<Configure>",
            lambda _e: self.rules_canvas.configure(scrollregion=self.rules_canvas.bbox("all")),
        )
        self.rules_canvas.create_window((0, 0), window=self.rules_inner, anchor="nw")
        self.rules_canvas.configure(yscrollcommand=rules_scroll.set)
        self.rules_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        rules_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        # 手动添加约束栏
        add_row = ttk.Frame(summary_frame)
        add_row.pack(fill=tk.X, pady=(0, 6))
        self.new_rule_kind = tk.StringVar(value="必须包含")
        ttk.Combobox(
            add_row,
            textvariable=self.new_rule_kind,
            values=list(RULE_KIND_LABELS.values()),
            state="readonly",
            width=12,
        ).pack(side=tk.LEFT, padx=(0, 6))
        self.new_rule_val = tk.StringVar()
        ttk.Entry(add_row, textvariable=self.new_rule_val).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6)
        )
        ttk.Button(add_row, text="添加约束", command=self.on_add_rule).pack(side=tk.LEFT)

        # 更正记录与不确定项
        ttk.Label(summary_frame, text="更正记录与不确定项（助手建议 / 引用 / 代码块 / 来源不明 / 待确认）：").pack(
            anchor="w"
        )
        notes_box = ttk.Frame(summary_frame)
        notes_box.pack(fill=tk.BOTH, expand=False, pady=(2, 6))
        self.notes_text = tk.Text(notes_box, height=6, wrap=tk.WORD, state=tk.DISABLED)
        notes_scroll = ttk.Scrollbar(notes_box, orient=tk.VERTICAL, command=self.notes_text.yview)
        self.notes_text.configure(yscrollcommand=notes_scroll.set)
        self.notes_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        notes_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        # 确认按钮行
        confirm_row = ttk.Frame(summary_frame)
        confirm_row.pack(fill=tk.X, pady=(0, 4))
        ttk.Button(
            confirm_row, text="确认当前约束并生成任务说明", command=self.on_confirm
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(confirm_row, text="复制任务说明", command=self.on_copy_handoff).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(confirm_row, text="导出任务说明", command=self.on_export_handoff).pack(side=tk.LEFT)
        self.confirm_badge_var = tk.StringVar(value="状态：未确认")
        ttk.Label(confirm_row, textvariable=self.confirm_badge_var).pack(side=tk.RIGHT)

        # 可复制的任务说明（独立于核验报告）
        handoff_frame = ttk.LabelFrame(
            parent, text="可复制给任意 AI 的简短任务说明（与核验报告分离）", padding=6
        )
        handoff_frame.pack(fill=tk.BOTH, expand=False)
        self.handoff_text = tk.Text(handoff_frame, height=6, wrap=tk.WORD, state=tk.DISABLED)
        self.handoff_text.pack(fill=tk.BOTH, expand=True)

    def _build_right_panel(self, parent: ttk.Frame) -> None:
        # 3. 候选结果输入区
        cand_frame = ttk.LabelFrame(parent, text="3. 候选结果（粘贴文本或选择只读 UTF-8 文件）", padding=6)
        cand_frame.pack(fill=tk.BOTH, expand=False, pady=(0, 8))

        cand_btns = ttk.Frame(cand_frame)
        cand_btns.pack(fill=tk.X, pady=(0, 4))
        ttk.Button(cand_btns, text="选择候选文件", command=self.on_open_candidate_file).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(cand_btns, text="填入示例反例", command=self.on_fill_bad_demo).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(cand_btns, text="填入示例正例", command=self.on_fill_good_demo).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(cand_btns, text="执行核验", command=self.on_verify).pack(side=tk.RIGHT)

        watch_row = ttk.Frame(cand_frame)
        watch_row.pack(fill=tk.X, pady=(0, 4))
        ttk.Checkbutton(
            watch_row,
            text="监控所选候选文件变更并自动复查（退出即停，只读不写回）",
            variable=self._watch_enabled_var,
            command=self.on_toggle_watch,
        ).pack(side=tk.LEFT)
        self.candidate_source_var = tk.StringVar(value="来源：粘贴文本")
        ttk.Label(watch_row, textvariable=self.candidate_source_var).pack(side=tk.RIGHT)

        cand_box = ttk.Frame(cand_frame)
        cand_box.pack(fill=tk.BOTH, expand=True)
        self.candidate_text = tk.Text(cand_box, height=9, wrap=tk.WORD, font=("TkDefaultFont", 11))
        cand_scroll = ttk.Scrollbar(cand_box, orient=tk.VERTICAL, command=self.candidate_text.yview)
        self.candidate_text.configure(yscrollcommand=cand_scroll.set)
        self.candidate_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        cand_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.candidate_text.bind("<<Modified>>", self._on_candidate_modified)

        # 4. 核验报告区（与任务说明分离）
        report_frame = ttk.LabelFrame(parent, text="4. 逐项核验报告（独立于任务说明）", padding=6)
        report_frame.pack(fill=tk.BOTH, expand=True)

        self.verdict_label = tk.Label(
            report_frame,
            text="尚未核验",
            font=("TkDefaultFont", 12, "bold"),
            anchor="w",
            padx=10,
            pady=6,
            bg="#e2e8f0",
            fg="#1e293b",
        )
        self.verdict_label.pack(fill=tk.X, pady=(0, 6))

        # 语义类条件人工判断区
        self.manual_frame = ttk.Frame(report_frame)
        self.manual_frame.pack(fill=tk.X, pady=(0, 6))

        rep_box = ttk.Frame(report_frame)
        rep_box.pack(fill=tk.BOTH, expand=True)
        self.report_text = tk.Text(
            rep_box, wrap=tk.WORD, state=tk.DISABLED, font=("TkDefaultFont", 11)
        )
        rep_scroll = ttk.Scrollbar(rep_box, orient=tk.VERTICAL, command=self.report_text.yview)
        self.report_text.configure(yscrollcommand=rep_scroll.set)
        self.report_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        rep_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        rep_bottom = ttk.Frame(report_frame)
        rep_bottom.pack(fill=tk.X, pady=(6, 0))
        ttk.Button(rep_bottom, text="复制核验报告", command=self.on_copy_report).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(rep_bottom, text="导出核验报告", command=self.on_export_report).pack(side=tk.LEFT)

    # ---------- 事件回调 ----------

    def _on_dialogue_modified(self, _event: object = None) -> None:
        if self._suppress_dialogue_event:
            self.dialogue_text.edit_modified(False)
            return
        if self.dialogue_text.edit_modified():
            self.dialogue_text.edit_modified(False)
            current = self.dialogue_text.get("1.0", tk.END).rstrip("\n")
            if self.session.mark_dialogue_dirty(current):
                self._refresh_confirmation_and_report()
                self.status_var.set("对话已修改：旧确认与旧结论已失效，请重新点击“提取摘要草稿”。")

    def _on_goal_var_changed(self, *_args: object) -> None:
        if self._suppress_goal_event:
            return
        if self.session.mark_goal_dirty(self.goal_var.get()):
            self._refresh_confirmation_and_report()
            self.status_var.set("任务目标已修改但未更新：请点击“更新目标”并重新确认。")

    def _on_candidate_modified(self, _event: object = None) -> None:
        if self._suppress_candidate_event:
            self.candidate_text.edit_modified(False)
            return
        if self.candidate_text.edit_modified():
            self.candidate_text.edit_modified(False)
            current = self.candidate_text.get("1.0", tk.END).rstrip("\n")
            self.session.set_candidate_text(current, file_path=None)
            self.candidate_source_var.set("来源：粘贴文本")
            self._stop_watch()
            self._watch_enabled_var.set(False)
            if self.session.confirmed:
                self.session.run_verification()
            self._refresh_report_only()

    def on_load_demo(self) -> None:
        self._stop_watch()
        self._watch_enabled_var.set(False)
        self._set_text_widget(self.dialogue_text, DEMO_DIALOGUE, suppress="dialogue")
        self.session.load_dialogue(DEMO_DIALOGUE)
        self._set_text_widget(self.candidate_text, DEMO_CANDIDATE_BAD, suppress="candidate")
        self.session.set_candidate_text(DEMO_CANDIDATE_BAD, file_path=None)
        self.candidate_source_var.set("来源：演示反例")
        self._refresh_all()
        self.status_var.set("已载入演示样例：请查看摘要草稿并点击“确认当前约束并生成任务说明”。")

    def on_open_dialogue_file(self) -> None:
        path = filedialog.askopenfilename(
            title="选择 UTF-8 对话文件（只读）",
            filetypes=[("文本或 Markdown", "*.txt *.md"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            content = read_utf8_file_readonly(path)
        except Exception as exc:
            messagebox.showerror("读取失败", f"无法以 UTF-8 读取所选对话文件：\n{exc}")
            return
        self._stop_watch()
        self._watch_enabled_var.set(False)
        self._set_text_widget(self.dialogue_text, content, suppress="dialogue")
        self.session.load_dialogue(content)
        self._set_text_widget(self.candidate_text, "", suppress="candidate")
        self.candidate_source_var.set("来源：粘贴文本")
        self._refresh_all()
        self.status_var.set(f"已载入对话文件（只读）：{Path(path).name}，旧候选与旧结论已清空，请核对约束后确认。")

    def on_extract(self) -> None:
        self._stop_watch()
        self._watch_enabled_var.set(False)
        raw = self.dialogue_text.get("1.0", tk.END).rstrip("\n")
        self.session.load_dialogue(raw)
        self._set_text_widget(self.candidate_text, "", suppress="candidate")
        self.candidate_source_var.set("来源：粘贴文本")
        self._refresh_all()
        self.status_var.set("已重新提取摘要草稿（旧确认、旧候选与旧结果已清空），请核对并确认约束。")

    def on_reset(self) -> None:
        self._stop_watch()
        self._watch_enabled_var.set(False)
        self.session.reset()
        self._set_text_widget(self.dialogue_text, "", suppress="dialogue")
        self._set_text_widget(self.candidate_text, "", suppress="candidate")
        self.candidate_source_var.set("来源：粘贴文本")
        self._refresh_all()
        self.status_var.set("已重置全部内容，可开始新任务。")

    def on_update_goal(self) -> None:
        self.session.set_goal(self.goal_var.get())
        self._refresh_all()
        self.status_var.set("任务目标已更新，请重新确认约束。")

    def on_toggle_rule(self, rule_id: str) -> None:
        var = self._rule_vars.get(rule_id)
        if var is None:
            return
        self.session.toggle_rule(rule_id, bool(var.get()))
        self._refresh_all()
        self.status_var.set("约束启用状态已变化，请重新确认约束。")

    def on_edit_rule(self, rule_id: str) -> None:
        rule = self.session.summary.get_rule(rule_id)
        if rule is None:
            return
        prompt = f"编辑规则（{RULE_KIND_LABELS.get(rule.kind, rule.kind)}）："
        new_val = simpledialog.askstring(
            "编辑约束", prompt, initialvalue=str(rule.value), parent=self.root
        )
        if new_val is None:
            return
        try:
            self.session.edit_rule_value(rule_id, new_val)
        except Exception as exc:
            messagebox.showwarning("输入无效", str(exc))
            return
        self._refresh_all()
        self.status_var.set("规则已编辑，旧确认与旧结论已失效，请重新确认。")

    def on_add_rule(self) -> None:
        kind = LABEL_TO_RULE_KIND.get(self.new_rule_kind.get(), "must_include")
        val = self.new_rule_val.get().strip()
        if not val:
            messagebox.showwarning("提示", "请输入约束内容。")
            return
        try:
            self.session.add_manual_rule(kind, val)
        except Exception as exc:
            messagebox.showwarning("输入无效", str(exc))
            return
        self.new_rule_val.set("")
        self._refresh_all()
        self.status_var.set("已添加自定义约束，请重新确认。")

    def on_resolve_conflict(self, conflict_id: str, keep_rule_id: str) -> None:
        self.session.resolve_conflict_keep(conflict_id, keep_rule_id)
        self._refresh_all()
        self.status_var.set("已选择冲突保留项，请重新确认约束。")

    def on_confirm(self) -> None:
        current_dialogue = self.dialogue_text.get("1.0", tk.END).rstrip("\n")
        current_goal = self.goal_var.get()
        ok, msg = self.session.confirm_constraints(
            current_dialogue=current_dialogue, current_goal=current_goal
        )
        if not ok:
            messagebox.showwarning("无法确认", msg)
            self._refresh_confirmation_and_report()
            return
        self.status_var.set(msg)
        # 若已有候选文本，确认后顺便自动执行一次核验
        if self.session.candidate_text.strip():
            self.session.run_verification()
        self._refresh_confirmation_and_report()

    def on_copy_handoff(self) -> None:
        current_dialogue = self.dialogue_text.get("1.0", tk.END).rstrip("\n")
        current_goal = self.goal_var.get()
        ok, result = self.session.get_copyable_handoff(
            current_dialogue=current_dialogue, current_goal=current_goal
        )
        if not ok:
            messagebox.showinfo("提示", result)
            self._refresh_confirmation_and_report()
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(result)
        self.status_var.set("已复制简短任务说明到剪贴板。")

    def on_export_handoff(self) -> None:
        current_dialogue = self.dialogue_text.get("1.0", tk.END).rstrip("\n")
        current_goal = self.goal_var.get()
        ok, result = self.session.get_copyable_handoff(
            current_dialogue=current_dialogue, current_goal=current_goal
        )
        if not ok:
            messagebox.showinfo("提示", result)
            self._refresh_confirmation_and_report()
            return
        path = filedialog.asksaveasfilename(
            title="导出任务说明（UTF-8）",
            defaultextension=".md",
            initialfile="task-handoff.md",
            filetypes=[("Markdown", "*.md"), ("纯文本", "*.txt"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            Path(path).write_text(result + "\n", encoding="utf-8")
        except Exception as exc:
            messagebox.showerror("导出失败", f"无法写入任务说明文件：\n{exc}")
            return
        self.status_var.set(f"已导出任务说明：{Path(path).name}")

    def on_copy_report(self) -> None:
        if self.session.last_report is None:
            messagebox.showinfo("提示", "当前尚无核验报告。")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self.session.last_report.format_text())
        self.status_var.set("已复制核验报告到剪贴板。")

    def on_export_report(self) -> None:
        if self.session.last_report is None:
            messagebox.showinfo("提示", "当前尚无核验报告。")
            return
        path = filedialog.asksaveasfilename(
            title="导出核验报告（UTF-8）",
            defaultextension=".md",
            initialfile="check-report.md",
            filetypes=[("Markdown", "*.md"), ("纯文本", "*.txt"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            Path(path).write_text(self.session.last_report.format_text() + "\n", encoding="utf-8")
        except Exception as exc:
            messagebox.showerror("导出失败", f"无法写入核验报告文件：\n{exc}")
            return
        self.status_var.set(f"已导出核验报告：{Path(path).name}")

    def on_fill_bad_demo(self) -> None:
        self._stop_watch()
        self._watch_enabled_var.set(False)
        self._set_text_widget(self.candidate_text, DEMO_CANDIDATE_BAD, suppress="candidate")
        self.session.set_candidate_text(DEMO_CANDIDATE_BAD, file_path=None)
        self.candidate_source_var.set("来源：演示反例")
        if self.session.confirmed:
            self.session.run_verification()
        self._refresh_report_only()

    def on_fill_good_demo(self) -> None:
        self._stop_watch()
        self._watch_enabled_var.set(False)
        self._set_text_widget(self.candidate_text, DEMO_CANDIDATE_GOOD, suppress="candidate")
        self.session.set_candidate_text(DEMO_CANDIDATE_GOOD, file_path=None)
        self.candidate_source_var.set("来源：演示正例")
        if self.session.confirmed:
            self.session.run_verification()
        self._refresh_report_only()

    def on_open_candidate_file(self) -> None:
        path = filedialog.askopenfilename(
            title="选择候选结果 UTF-8 文件（只读）",
            filetypes=[("文本或 Markdown", "*.txt *.md"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            content = self.session.load_candidate_file(path)
            st = Path(path).stat()
            self._last_file_sig = (st.st_mtime_ns, st.st_size)
        except Exception as exc:
            self._set_text_widget(self.candidate_text, "", suppress="candidate")
            self.candidate_source_var.set("来源：读取失败")
            self._last_file_sig = None
            self._refresh_report_only()
            messagebox.showerror("读取失败", f"无法以 UTF-8 读取候选文件，已清空旧候选与旧结论：\n{exc}")
            return
        self._set_text_widget(self.candidate_text, content, suppress="candidate")
        self.candidate_source_var.set(f"文件（只读）：{Path(path).name}")
        if self.session.confirmed:
            self.session.run_verification()
        self._refresh_report_only()
        if self._watch_enabled_var.get():
            self._schedule_watch()

    def on_verify(self) -> None:
        raw_cand = self.candidate_text.get("1.0", tk.END).rstrip("\n")
        self.session.set_candidate_text(raw_cand, file_path=self.session.candidate_file_path)
        self.session.run_verification()
        self._refresh_report_only()

    def on_set_manual_verdict(self, rule_id: str, verdict: str) -> None:
        self.session.set_manual_judgment(rule_id, verdict)
        self.session.run_verification()
        self._refresh_report_only()

    # ---------- 可关闭的候选文件变更复查（退出即停，只读） ----------

    def on_toggle_watch(self) -> None:
        if self._watch_enabled_var.get():
            if not self.session.candidate_file_path:
                messagebox.showinfo("提示", "请先通过“选择候选文件”选定一个本地 UTF-8 文件，再开启变更复查。")
                self._watch_enabled_var.set(False)
                return
            self._schedule_watch()
            self.status_var.set(
                f"已开启变更复查（只读）：{Path(self.session.candidate_file_path).name}"
            )
        else:
            self._stop_watch()
            self.status_var.set("已关闭候选文件变更复查。")

    def _schedule_watch(self) -> None:
        self._stop_watch()
        self._watch_after_id = self.root.after(1000, self._poll_candidate_file)

    def _stop_watch(self) -> None:
        if self._watch_after_id is not None:
            try:
                self.root.after_cancel(self._watch_after_id)
            except Exception:
                pass
            self._watch_after_id = None

    def _poll_candidate_file(self) -> None:
        self._watch_after_id = None
        if not self._watch_enabled_var.get() or not self.session.candidate_file_path:
            return
        path = Path(self.session.candidate_file_path)
        try:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
            if sig != self._last_file_sig:
                content = self.session.load_candidate_file(path)
                self._last_file_sig = sig
                self._set_text_widget(self.candidate_text, content, suppress="candidate")
                if self.session.confirmed:
                    self.session.run_verification()
                self._refresh_report_only()
                now = datetime.now().strftime("%H:%M:%S")
                self.status_var.set(f"检测到候选文件变更，已于 {now} 自动复查（只读）。")
        except Exception as exc:
            # 读失败时清空旧候选文本与旧结论，防止拿旧文本判通过
            self.session.candidate_text = ""
            self.session.manual_judgments = {}
            self.session.last_report = None
            self._last_file_sig = None
            self._set_text_widget(self.candidate_text, "", suppress="candidate")
            self._refresh_report_only()
            self.status_var.set(f"候选文件读取失败，已清空旧候选与旧结论：{exc}")
        finally:
            if self._watch_enabled_var.get():
                self._schedule_watch()

    # ---------- 界面刷新 ----------

    def _set_text_widget(
        self, widget: tk.Text, content: str, suppress: Optional[str] = None
    ) -> None:
        was_disabled = str(widget.cget("state")) == tk.DISABLED
        if was_disabled:
            widget.configure(state=tk.NORMAL)
        if suppress == "dialogue":
            self._suppress_dialogue_event = True
        elif suppress == "candidate":
            self._suppress_candidate_event = True
        try:
            widget.delete("1.0", tk.END)
            widget.insert("1.0", content)
            widget.edit_modified(False)
        finally:
            if suppress == "dialogue":
                self._suppress_dialogue_event = False
            elif suppress == "candidate":
                self._suppress_candidate_event = False
            if was_disabled:
                widget.configure(state=tk.DISABLED)

    def _refresh_all(self) -> None:
        summary = self.session.summary
        self._suppress_goal_event = True
        try:
            if summary.goal is not None:
                self.goal_var.set(summary.goal.text)
                src = (
                    f"第 {summary.goal.line_no} 行 · {summary.goal.speaker}"
                    if summary.goal.line_no > 0
                    else summary.goal.speaker
                )
                self.goal_source_var.set(src)
            else:
                self.goal_var.set("")
                self.goal_source_var.set("")
        finally:
            self._suppress_goal_event = False

        # 刷新冲突区
        for child in self.conflict_frame.winfo_children():
            child.destroy()
        unresolved = summary.unresolved_conflicts()
        for conflict in unresolved:
            box = ttk.Frame(self.conflict_frame)
            box.pack(fill=tk.X, pady=2)
            tk.Label(
                box,
                text=f"⚠ 冲突：{conflict.description}",
                fg="#b91c1c",
                bg="#fef2f2",
                anchor="w",
                justify=tk.LEFT,
                wraplength=520,
                padx=6,
                pady=3,
            ).pack(fill=tk.X)
            btn_bar = ttk.Frame(box)
            btn_bar.pack(fill=tk.X, pady=(2, 2))
            for rid in conflict.rule_ids:
                rule = summary.get_rule(rid)
                if rule is not None:
                    ttk.Button(
                        btn_bar,
                        text=f"仅保留：{rule.display_text()}（{rule.short_source()}）",
                        command=lambda cid=conflict.id, keep=rid: self.on_resolve_conflict(cid, keep),
                    ).pack(side=tk.LEFT, padx=(0, 6))

        # 刷新规则列表
        for child in self.rules_inner.winfo_children():
            child.destroy()
        self._rule_vars.clear()

        if not summary.rules:
            ttk.Label(
                self.rules_inner,
                text="（暂无提取到的约束规则；可从对话提取或下方手动添加）",
            ).pack(anchor="w", padx=4, pady=4)
        else:
            for rule in summary.rules:
                row = ttk.Frame(self.rules_inner)
                row.pack(fill=tk.X, pady=2)
                var = tk.BooleanVar(value=rule.enabled)
                self._rule_vars[rule.id] = var
                cb = ttk.Checkbutton(
                    row,
                    text=f"{rule.display_text()}   [{rule.short_source()}]",
                    variable=var,
                    command=lambda rid=rule.id: self.on_toggle_rule(rid),
                )
                cb.pack(side=tk.LEFT, fill=tk.X, expand=True)
                ttk.Button(
                    row, text="编辑", width=5, command=lambda rid=rule.id: self.on_edit_rule(rid)
                ).pack(side=tk.RIGHT, padx=(4, 0))

        # 刷新更正记录与不确定项
        note_lines = []
        if summary.revisions:
            note_lines.append("【显式更正记录】")
            for rev in summary.revisions:
                note_lines.append(
                    f"- {rev.reason}\n"
                    f"  旧规则（第 {rev.old_rule.line_no} 行 · {rev.old_rule.speaker}）：{rev.old_rule.raw_text}\n"
                    f"  新规则（第 {rev.new_rule.line_no} 行 · {rev.new_rule.speaker}）：{rev.new_rule.raw_text}"
                )
        if summary.uncertain_items:
            if note_lines:
                note_lines.append("")
            note_lines.append("【不确定项 / 助手建议 / 待确认】")
            for item in summary.uncertain_items:
                preview = item.raw_text.replace("\n", " / ")
                note_lines.append(
                    f"- [{item.line_label()} · {item.speaker}] {item.reason}\n"
                    f"  原句：{preview}"
                )
        if not note_lines:
            note_lines.append("（暂无更正记录或不确定项）")
        self._set_text_widget(self.notes_text, "\n".join(note_lines))

        self._refresh_confirmation_and_report()

    def _refresh_confirmation_and_report(self) -> None:
        if self.session.confirmed:
            self.confirm_badge_var.set("状态：已确认")
            self._set_text_widget(self.handoff_text, self.session.handoff_text)
        else:
            self.confirm_badge_var.set("状态：未确认（修改对话或规则后需重新确认）")
            self._set_text_widget(
                self.handoff_text, "（确认约束后将在此生成可复制给任意 AI 的简短任务说明）"
            )
        self._refresh_report_only()

    def _refresh_report_only(self) -> None:
        for child in self.manual_frame.winfo_children():
            child.destroy()

        report: Optional[VerificationReport] = self.session.last_report
        if report is None:
            self.verdict_label.configure(text="尚未核验", bg="#e2e8f0", fg="#1e293b")
            self._set_text_widget(
                self.report_text, "（确认约束并输入候选结果后，点击“执行核验”查看逐项报告）"
            )
            return

        color_map = {
            "ALL_PASS": ("#dcfce7", "#166534"),
            "FAIL": ("#fee2e2", "#991b1b"),
            "FAIL_AND_PENDING": ("#fee2e2", "#991b1b"),
            "CONFLICT": ("#fee2e2", "#991b1b"),
            "PENDING": ("#fef3c7", "#92400e"),
            "NEEDS_CONFIRMATION": ("#fef3c7", "#92400e"),
            "NO_RULES": ("#fef3c7", "#92400e"),
            "NO_CANDIDATE": ("#fef3c7", "#92400e"),
        }
        bg, fg = color_map.get(report.overall_status, ("#e2e8f0", "#1e293b"))
        self.verdict_label.configure(text=report.overall_label, bg=bg, fg=fg)

        # 为语义类条件展示人工判定按钮
        manual_items = [item for item in report.items if item.rule_kind == "manual"]
        if manual_items:
            ttk.Label(self.manual_frame, text="语义条件人工判断：").pack(anchor="w")
            for item in manual_items:
                row = ttk.Frame(self.manual_frame)
                row.pack(fill=tk.X, pady=2)
                ttk.Label(row, text=f"{item.expected}（{item.actual}）").pack(
                    side=tk.LEFT, fill=tk.X, expand=True
                )
                ttk.Button(
                    row,
                    text="人工通过",
                    width=8,
                    command=lambda rid=item.rule_id: self.on_set_manual_verdict(rid, "pass"),
                ).pack(side=tk.RIGHT, padx=(4, 0))
                ttk.Button(
                    row,
                    text="人工不通过",
                    width=10,
                    command=lambda rid=item.rule_id: self.on_set_manual_verdict(rid, "fail"),
                ).pack(side=tk.RIGHT, padx=(4, 0))
                ttk.Button(
                    row,
                    text="重置待核",
                    width=8,
                    command=lambda rid=item.rule_id: self.on_set_manual_verdict(rid, "pending"),
                ).pack(side=tk.RIGHT)

        self._set_text_widget(self.report_text, report.format_text())


def main() -> None:
    root = tk.Tk()
    app = ContextCheckApp(root)
    root.protocol("WM_DELETE_WINDOW", lambda: (app._stop_watch(), root.destroy()))
    root.mainloop()


if __name__ == "__main__":
    main()
