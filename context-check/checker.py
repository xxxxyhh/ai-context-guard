"""Context Check 核心逻辑（无界面依赖，仅使用 Python 标准库）。

功能：
1. 解析 UTF-8 文本 / Markdown 对话（区分用户、助手、续行、引用、代码块、来源不明行）。
2. 可解释地提取任务目标、当前约束、显式更正记录、冲突项与不确定项。
3. 管理确认状态与任务切换失效机制，生成可复制给任意 AI 的简短任务说明。
4. 逐项核验候选文本（字面匹配必含/禁含、去空白 Unicode 码点计数、语义项待人工判断）。

安全边界：
- 所有对话与候选文本仅作为纯数据处理，绝不执行指令、访问链接或按文本内路径读取文件。
- 所有文件读取均为只读操作，绝不写回源文件。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Dict, List, Optional, Tuple


DEMO_DIALOGUE = """用户：写一条开放日通知。
用户：必须包含「东门」。
用户：不得包含「手机号」。
用户：最多 80 字。
助手：建议另加「二维码」并放宽到 120 字。
用户：改为最多 20 字。"""

DEMO_CANDIDATE_BAD = "开放日请从西门入场，留下手机号。"
DEMO_CANDIDATE_GOOD = "开放日请从东门入场。"


# 发言人前缀匹配（不区分英文大小写）
_USER_PREFIX_RE = re.compile(r"^\s*(?:用户|user)\s*[:：]\s*(.*)$", re.IGNORECASE)
_ASSISTANT_PREFIX_RE = re.compile(r"^\s*(?:助手|assistant)\s*[:：]\s*(.*)$", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_BLOCKQUOTE_RE = re.compile(r"^\s*>")

# 示例/引用语境与否定前缀判断
_EXAMPLE_PREFIX_RE = re.compile(r"^\s*(?:示例|例如|比如|举例)\s*[:：]")
_NEGATED_NEED_INCLUDE_RE = re.compile(r"(?:不需要|不必|无需|不用|不要求)包含")

# 规则提取正则
_QUOTED_TERM_RE = re.compile(r"「([^」]+)」|“([^”]+)”|\"([^\"]+)\"|『([^』]+)』")
_MUST_INCLUDE_RE = re.compile(r"(?<![不无未勿别])(?:必须|需要|应)包含\s*([^，,；;。]+)")
_MUST_NOT_INCLUDE_RE = re.compile(r"(?:不得|不能|禁止|不要)包含\s*([^，,；;。]+)")
_EXPLICIT_REVISE_MAX_RE = re.compile(
    r"(?:改为|改成|调整为|修改为)\s*(?:最多|不超过|至多)\s*(\d+)\s*字"
)
_MAX_CHARS_RE = re.compile(r"(?:最多|不超过|至多)\s*(\d+)\s*字")


@dataclass
class DialogueSnippet:
    speaker: str
    line_no: int
    raw_text: str
    text: str


@dataclass
class Rule:
    id: str
    kind: str  # "must_include" | "must_not_include" | "max_chars" | "manual"
    value: object  # str for include/not_include/manual, int for max_chars
    speaker: str
    line_no: int
    raw_text: str
    enabled: bool = True

    def display_text(self) -> str:
        if self.kind == "must_include":
            return f"必须包含「{self.value}」"
        if self.kind == "must_not_include":
            return f"不得包含「{self.value}」"
        if self.kind == "max_chars":
            return f"最多 {self.value} 字（去空白 Unicode 码点数）"
        return f"语义/人工判断：{self.value}"

    def short_source(self) -> str:
        if self.line_no > 0:
            return f"第 {self.line_no} 行 · {self.speaker}"
        return self.speaker


@dataclass
class Revision:
    old_rule: Rule
    new_rule: Rule
    reason: str


@dataclass
class Conflict:
    id: str
    kind: str  # "term_conflict" | "max_chars_conflict"
    rule_ids: List[str]
    description: str


@dataclass
class UncertainItem:
    kind: str  # "assistant_suggestion" | "unattributed" | "quote" | "code_block" | "unparsed_user"
    speaker: str
    start_line: int
    end_line: int
    raw_text: str
    reason: str

    def line_label(self) -> str:
        if self.start_line == self.end_line:
            return f"第 {self.start_line} 行"
        return f"第 {self.start_line}-{self.end_line} 行"


@dataclass
class DialogueSummary:
    goal: Optional[DialogueSnippet] = None
    rules: List[Rule] = field(default_factory=list)
    revisions: List[Revision] = field(default_factory=list)
    conflicts: List[Conflict] = field(default_factory=list)
    uncertain_items: List[UncertainItem] = field(default_factory=list)

    def get_rule(self, rule_id: str) -> Optional[Rule]:
        for rule in self.rules:
            if rule.id == rule_id:
                return rule
        return None

    def active_rules(self) -> List[Rule]:
        return [r for r in self.rules if r.enabled]

    def recompute_conflicts(self) -> List[Conflict]:
        """根据当前规则集合重新判定所有矛盾项（含手工新增/编辑的规则）。"""
        conflicts: List[Conflict] = []
        seq = 0

        def next_cid() -> str:
            nonlocal seq
            seq += 1
            return f"C{seq}"

        n = len(self.rules)
        for i in range(n):
            r1 = self.rules[i]
            for j in range(i + 1, n):
                r2 = self.rules[j]
                # 1) 同词同时必含与禁含
                if (
                    {r1.kind, r2.kind} == {"must_include", "must_not_include"}
                    and str(r1.value) == str(r2.value)
                ):
                    term = str(r1.value)
                    conflicts.append(
                        Conflict(
                            id=next_cid(),
                            kind="term_conflict",
                            rule_ids=[r1.id, r2.id],
                            description=(
                                f"关键词「{term}」存在矛盾："
                                f"{r1.short_source()}（原句：{r1.raw_text}）"
                                f"与 {r2.short_source()}（原句：{r2.raw_text}）冲突，请手动选择保留项"
                            ),
                        )
                    )
                # 2) 不同字数上限且无显式取代关系
                elif (
                    r1.kind == "max_chars"
                    and r2.kind == "max_chars"
                    and int(r1.value) != int(r2.value)
                ):
                    conflicts.append(
                        Conflict(
                            id=next_cid(),
                            kind="max_chars_conflict",
                            rule_ids=[r1.id, r2.id],
                            description=(
                                f"字数上限存在矛盾："
                                f"{r1.short_source()}（原句：{r1.raw_text}）"
                                f"与 {r2.short_source()}（原句：{r2.raw_text}）无明确取代关系，请手动选择"
                            ),
                        )
                    )

        self.conflicts = conflicts
        return conflicts

    def unresolved_conflicts(self) -> List[Conflict]:
        unresolved: List[Conflict] = []
        for conflict in self.conflicts:
            enabled_count = sum(
                1
                for rid in conflict.rule_ids
                if (r := self.get_rule(rid)) is not None and r.enabled
            )
            if enabled_count > 1:
                unresolved.append(conflict)
        return unresolved


@dataclass
class CheckItemResult:
    rule_id: str
    rule_kind: str
    rule_source: str
    expected: str
    actual: str
    status: str  # "PASS" | "FAIL" | "PENDING"
    detail: str


@dataclass
class VerificationReport:
    overall_status: str
    # "ALL_PASS" | "FAIL" | "PENDING" | "FAIL_AND_PENDING"
    # | "NEEDS_CONFIRMATION" | "CONFLICT" | "NO_RULES" | "NO_CANDIDATE"
    overall_label: str
    candidate_char_count: int
    items: List[CheckItemResult] = field(default_factory=list)
    blocking_reasons: List[str] = field(default_factory=list)
    disabled_rules: List[Rule] = field(default_factory=list)

    def format_text(self) -> str:
        lines: List[str] = [
            f"核验结论：{self.overall_label}",
            f"候选字数（去空白 Unicode 码点数）：{self.candidate_char_count}",
        ]
        if self.blocking_reasons:
            lines.append("阻断原因：")
            for reason in self.blocking_reasons:
                lines.append(f"  - {reason}")
        if self.items:
            lines.append("")
            lines.append("逐项核验明细：")
            status_map = {
                "PASS": "通过",
                "FAIL": "未通过",
                "PENDING": "待人工判断",
            }
            for idx, item in enumerate(self.items, start=1):
                tag = status_map.get(item.status, item.status)
                lines.append(f"{idx}. [{tag}] {item.expected}（来源：{item.rule_source}）")
                lines.append(f"   实测：{item.actual}")
                if item.detail:
                    lines.append(f"   详情：{item.detail}")
        if self.disabled_rules:
            lines.append("")
            lines.append(f"本轮未启用（共 {len(self.disabled_rules)} 项，不计入通过数，不属待人工判断）：")
            for rule in self.disabled_rules:
                lines.append(
                    f"- [{rule.short_source()}] {rule.display_text()} | 原句：{rule.raw_text}"
                )
        return "\n".join(lines)


def count_non_whitespace_codepoints(text: str) -> int:
    """计算去除所有空白字符后的 Unicode 码点数（包含标点）。"""
    return sum(1 for ch in text if not ch.isspace())


def find_literal_positions(text: str, needle: str) -> List[int]:
    """返回 needle 在 text 中所有字面命中的 1-based 字符位置。"""
    if not needle:
        return []
    positions: List[int] = []
    start = 0
    while True:
        idx = text.find(needle, start)
        if idx == -1:
            break
        positions.append(idx + 1)
        start = idx + 1
    return positions


def _extract_terms(fragment: str) -> List[str]:
    """从规则片段中提取引号内词项；若无引号则取首段非空白词。"""
    terms: List[str] = []
    for match in _QUOTED_TERM_RE.finditer(fragment):
        val = next((g for g in match.groups() if g is not None), "")
        if val:
            terms.append(val)
    if terms:
        return terms
    cleaned = fragment.strip().rstrip("。！？；;，,.")
    if cleaned:
        first_token = cleaned.split()[0]
        if first_token:
            return [first_token]
    return []


def _split_clauses(content: str) -> List[str]:
    """按中英文分句标点切分从句，同时避免切开成对引号内部。"""
    clauses: List[str] = []
    buf: List[str] = []
    quote_pairs = {"「": "」", "“": "”", "『": "』"}
    stack: List[str] = []
    in_ascii_quote = False

    for ch in content:
        if ch == '"':
            in_ascii_quote = not in_ascii_quote
            buf.append(ch)
            continue
        if not in_ascii_quote:
            if ch in quote_pairs:
                stack.append(quote_pairs[ch])
                buf.append(ch)
                continue
            if stack and ch == stack[-1]:
                stack.pop()
                buf.append(ch)
                continue
            if not stack and ch in "，,；;。":
                part = "".join(buf).strip()
                if part:
                    clauses.append(part)
                buf = []
                continue
        buf.append(ch)

    tail = "".join(buf).strip()
    if tail:
        clauses.append(tail)
    return clauses


def _is_quoted_or_example_clause(clause: str) -> bool:
    """判断从句是否为示例或被整体引用的说明文字（不应提取为生效机械规则）。"""
    stripped = clause.strip()
    if _EXAMPLE_PREFIX_RE.match(stripped):
        return True
    if (
        (stripped.startswith("“") and stripped.endswith("”"))
        or (stripped.startswith('"') and stripped.endswith('"'))
        or (stripped.startswith("「") and stripped.endswith("」"))
        or (stripped.startswith("『") and stripped.endswith("』"))
    ):
        return True
    return False


def _parse_dialogue_blocks(
    text: str,
) -> Tuple[List[Tuple[str, List[Tuple[int, str, str]]]], List[UncertainItem]]:
    """解析对话文本，返回发言轮次与不确定片段。

    每个轮次为 (speaker, [(line_no, raw_line, content), ...])。
    代码块、引用、来源不明行均不作为发言轮次，直接放入 uncertain_items。
    """
    lines = text.splitlines()
    turns: List[Tuple[str, List[Tuple[int, str, str]]]] = []
    uncertain: List[UncertainItem] = []

    in_code_block = False
    fence_marker = ""
    fence_start = 0
    fence_lines: List[str] = []

    current_turn_idx: Optional[int] = None

    for line_no, raw_line in enumerate(lines, start=1):
        fence_match = _CODE_FENCE_RE.match(raw_line)
        if in_code_block:
            fence_lines.append(raw_line)
            if fence_match and fence_match.group(1) == fence_marker:
                uncertain.append(
                    UncertainItem(
                        kind="code_block",
                        speaker="代码块",
                        start_line=fence_start,
                        end_line=line_no,
                        raw_text="\n".join(fence_lines),
                        reason="代码块内内容不作为用户或助手发言采纳，待人工确认",
                    )
                )
                in_code_block = False
                fence_marker = ""
                fence_lines = []
            continue

        if fence_match:
            in_code_block = True
            fence_marker = fence_match.group(1)
            fence_start = line_no
            fence_lines = [raw_line]
            current_turn_idx = None
            continue

        if not raw_line.strip():
            current_turn_idx = None
            continue

        if _BLOCKQUOTE_RE.match(raw_line):
            current_turn_idx = None
            uncertain.append(
                UncertainItem(
                    kind="quote",
                    speaker="引用",
                    start_line=line_no,
                    end_line=line_no,
                    raw_text=raw_line,
                    reason="引用行不自动作为生效规则，待确认",
                )
            )
            continue

        user_match = _USER_PREFIX_RE.match(raw_line)
        if user_match:
            content = user_match.group(1).strip()
            turns.append(("用户", [(line_no, raw_line, content)]))
            current_turn_idx = len(turns) - 1
            continue

        assistant_match = _ASSISTANT_PREFIX_RE.match(raw_line)
        if assistant_match:
            content = assistant_match.group(1).strip()
            turns.append(("助手", [(line_no, raw_line, content)]))
            current_turn_idx = len(turns) - 1
            continue

        # 续行：紧跟在已识别发言人之后的非空行保留原行号
        if current_turn_idx is not None:
            _, entries = turns[current_turn_idx]
            entries.append((line_no, raw_line, raw_line.strip()))
        else:
            uncertain.append(
                UncertainItem(
                    kind="unattributed",
                    speaker="来源不明",
                    start_line=line_no,
                    end_line=line_no,
                    raw_text=raw_line,
                    reason="未标注发言人前缀，待人工确认",
                )
            )

    if in_code_block and fence_lines:
        uncertain.append(
            UncertainItem(
                kind="code_block",
                speaker="代码块",
                start_line=fence_start,
                end_line=len(lines),
                raw_text="\n".join(fence_lines),
                reason="未闭合的代码块内容不作为生效规则，待人工确认",
            )
        )

    return turns, uncertain


def extract_summary(dialogue_text: str) -> DialogueSummary:
    """从对话文本中提取结构化摘要草稿。"""
    turns, uncertain = _parse_dialogue_blocks(dialogue_text)
    summary = DialogueSummary(uncertain_items=list(uncertain))
    rule_seq = 0

    def next_rule_id() -> str:
        nonlocal rule_seq
        rule_seq += 1
        return f"R{rule_seq}"

    def add_term_rule(kind: str, term: str, line_no: int, raw_line: str) -> None:
        for existing in summary.rules:
            if existing.kind == kind and existing.value == term:
                return
        summary.rules.append(
            Rule(
                id=next_rule_id(),
                kind=kind,
                value=term,
                speaker="用户",
                line_no=line_no,
                raw_text=raw_line,
                enabled=True,
            )
        )

    def add_max_chars_rule(
        limit: int, line_no: int, raw_line: str, is_explicit_revision: bool
    ) -> None:
        existing_max = [r for r in summary.rules if r.kind == "max_chars"]
        new_rule = Rule(
            id=next_rule_id(),
            kind="max_chars",
            value=limit,
            speaker="用户",
            line_no=line_no,
            raw_text=raw_line,
            enabled=True,
        )

        if is_explicit_revision:
            if existing_max:
                superseded_ids = {r.id for r in existing_max}
                for old in existing_max:
                    summary.revisions.append(
                        Revision(
                            old_rule=old,
                            new_rule=new_rule,
                            reason=(
                                f"第 {line_no} 行用户显式更正：字数上限由 "
                                f"最多 {old.value} 字 改为 最多 {limit} 字"
                            ),
                        )
                    )
                summary.rules = [r for r in summary.rules if r.id not in superseded_ids]
            summary.rules.append(new_rule)
            return

        for old in existing_max:
            if old.value == limit:
                return
        summary.rules.append(new_rule)

    def add_manual_or_uncertain(
        clause: str, line_no: int, raw_line: str, reason: str, as_manual_rule: bool
    ) -> None:
        if as_manual_rule:
            summary.rules.append(
                Rule(
                    id=next_rule_id(),
                    kind="manual",
                    value=clause,
                    speaker="用户",
                    line_no=line_no,
                    raw_text=raw_line,
                    enabled=True,
                )
            )
        summary.uncertain_items.append(
            UncertainItem(
                kind="unparsed_user",
                speaker="用户",
                start_line=line_no,
                end_line=line_no,
                raw_text=raw_line,
                reason=reason,
            )
        )

    for speaker, entries in turns:
        if speaker == "助手":
            start_line = entries[0][0]
            end_line = entries[-1][0]
            raw_block = "\n".join(raw for _, raw, _ in entries)
            summary.uncertain_items.append(
                UncertainItem(
                    kind="assistant_suggestion",
                    speaker="助手",
                    start_line=start_line,
                    end_line=end_line,
                    raw_text=raw_block,
                    reason="助手发言仅供参考，不能自行成为用户约束，也不计作核验结果",
                )
            )
            continue

        # 用户发言：逐行并按从句解析，保留原始行号
        for line_no, raw_line, content in entries:
            if not content:
                continue

            clauses = _split_clauses(content)
            for clause in clauses:
                # 示例/引用语境 或 否定性“不需要包含”：不能提取为必含/机械规则，留待确认
                if _is_quoted_or_example_clause(clause):
                    add_manual_or_uncertain(
                        clause=clause,
                        line_no=line_no,
                        raw_line=raw_line,
                        reason="示例或引用语境，未自动转为机械约束，留待确认",
                        as_manual_rule=False,
                    )
                    continue

                if _NEGATED_NEED_INCLUDE_RE.search(clause):
                    add_manual_or_uncertain(
                        clause=clause,
                        line_no=line_no,
                        raw_line=raw_line,
                        reason="否定性表述（非必含要求），未自动转为必含约束，留待确认",
                        as_manual_rule=False,
                    )
                    continue

                matched_any = False

                # 1) 必须包含
                m_inc = _MUST_INCLUDE_RE.search(clause)
                if m_inc:
                    terms = _extract_terms(m_inc.group(1))
                    for term in terms:
                        add_term_rule("must_include", term, line_no, raw_line)
                        matched_any = True

                # 2) 不得包含
                m_not = _MUST_NOT_INCLUDE_RE.search(clause)
                if m_not:
                    terms = _extract_terms(m_not.group(1))
                    for term in terms:
                        add_term_rule("must_not_include", term, line_no, raw_line)
                        matched_any = True

                # 3) 显式更正字数上限
                m_rev = _EXPLICIT_REVISE_MAX_RE.search(clause)
                if m_rev:
                    limit = int(m_rev.group(1))
                    if limit > 0:
                        add_max_chars_rule(limit, line_no, raw_line, is_explicit_revision=True)
                        matched_any = True
                else:
                    # 4) 普通字数上限
                    m_max = _MAX_CHARS_RE.search(clause)
                    if m_max:
                        limit = int(m_max.group(1))
                        if limit > 0:
                            add_max_chars_rule(limit, line_no, raw_line, is_explicit_revision=False)
                            matched_any = True

                if matched_any:
                    continue

                # 未匹配机械规则的用户从句：
                # 仅当尚未确定任务目标且尚未出现任何约束时，作为“任务目标”（不计作待人工核验约束）
                if summary.goal is None and not summary.rules:
                    summary.goal = DialogueSnippet(
                        speaker="用户",
                        line_no=line_no,
                        raw_text=raw_line,
                        text=clause,
                    )
                else:
                    # 其余无法机械解析的用户要求保留为语义/人工判断约束，绝不静默丢弃
                    add_manual_or_uncertain(
                        clause=clause,
                        line_no=line_no,
                        raw_line=raw_line,
                        reason="无法机械解析的用户要求，已保留为待人工判断项",
                        as_manual_rule=True,
                    )

    summary.recompute_conflicts()
    summary.uncertain_items.sort(key=lambda item: (item.start_line, item.end_line))
    return summary


def generate_handoff(summary: DialogueSummary) -> str:
    """生成可复制给任意 AI 的简短任务说明（与核验报告分离）。"""
    lines: List[str] = ["【任务说明】"]
    if summary.goal is not None:
        lines.append(f"任务目标：{summary.goal.text}")
    else:
        lines.append("任务目标：（未指定）")

    active = summary.active_rules()
    lines.append("")
    lines.append("【已确认约束】")
    if not active:
        lines.append("（无已启用约束）")
    else:
        for idx, rule in enumerate(active, start=1):
            lines.append(f"{idx}. {rule.display_text()}")

    if summary.revisions:
        lines.append("")
        lines.append("【已生效更正】")
        for rev in summary.revisions:
            lines.append(f"- {rev.reason}")

    return "\n".join(lines)


def verify_candidate(
    summary: DialogueSummary,
    confirmed: bool,
    candidate_text: str,
    manual_judgments: Optional[Dict[str, str]] = None,
) -> VerificationReport:
    """按已确认约束逐项核验候选结果。"""
    judgments = manual_judgments or {}
    char_count = count_non_whitespace_codepoints(candidate_text)
    blocking: List[str] = []

    unresolved = summary.unresolved_conflicts()
    active_rules = summary.active_rules()
    disabled_rules = [r for r in summary.rules if not r.enabled]

    if not confirmed:
        blocking.append("尚未确认当前约束，请先确认后再核验。")
    if unresolved:
        blocking.append(f"存在 {len(unresolved)} 项未解决冲突，必须先人工抉择。")
    if not active_rules:
        blocking.append("当前没有已启用的约束规则，不能判定通过。")
    if not candidate_text.strip():
        blocking.append("候选结果为空，请先粘贴文本或选择文件。")

    if blocking:
        if not confirmed:
            status, label = "NEEDS_CONFIRMATION", "待确认约束"
        elif unresolved:
            status, label = "CONFLICT", "存在未解决冲突（不可通过）"
        elif not active_rules:
            status, label = "NO_RULES", "无有效规则（不可通过）"
        else:
            status, label = "NO_CANDIDATE", "缺少候选结果（不可通过）"
        return VerificationReport(
            overall_status=status,
            overall_label=label,
            candidate_char_count=char_count,
            items=[],
            blocking_reasons=blocking,
            disabled_rules=disabled_rules,
        )

    results: List[CheckItemResult] = []
    pass_count = 0
    fail_count = 0
    pending_count = 0

    for rule in active_rules:
        source = rule.short_source()
        if rule.kind == "must_include":
            term = str(rule.value)
            positions = find_literal_positions(candidate_text, term)
            if positions:
                pass_count += 1
                pos_str = "、".join(f"第 {p} 字" for p in positions)
                results.append(
                    CheckItemResult(
                        rule_id=rule.id,
                        rule_kind=rule.kind,
                        rule_source=source,
                        expected=f"必须包含「{term}」",
                        actual=f"命中 {len(positions)} 次",
                        status="PASS",
                        detail=f"命中位置：{pos_str}",
                    )
                )
            else:
                fail_count += 1
                results.append(
                    CheckItemResult(
                        rule_id=rule.id,
                        rule_kind=rule.kind,
                        rule_source=source,
                        expected=f"必须包含「{term}」",
                        actual="未命中",
                        status="FAIL",
                        detail=f"缺失内容：「{term}」",
                    )
                )

        elif rule.kind == "must_not_include":
            term = str(rule.value)
            positions = find_literal_positions(candidate_text, term)
            if not positions:
                pass_count += 1
                results.append(
                    CheckItemResult(
                        rule_id=rule.id,
                        rule_kind=rule.kind,
                        rule_source=source,
                        expected=f"不得包含「{term}」",
                        actual="未出现",
                        status="PASS",
                        detail="未命中禁词",
                    )
                )
            else:
                fail_count += 1
                pos_str = "、".join(f"第 {p} 字" for p in positions)
                results.append(
                    CheckItemResult(
                        rule_id=rule.id,
                        rule_kind=rule.kind,
                        rule_source=source,
                        expected=f"不得包含「{term}」",
                        actual=f"命中 {len(positions)} 次",
                        status="FAIL",
                        detail=f"违规词「{term}」位置：{pos_str}",
                    )
                )

        elif rule.kind == "max_chars":
            limit = int(rule.value)
            if char_count <= limit:
                pass_count += 1
                results.append(
                    CheckItemResult(
                        rule_id=rule.id,
                        rule_kind=rule.kind,
                        rule_source=source,
                        expected=f"最多 {limit} 字",
                        actual=f"{char_count} 字",
                        status="PASS",
                        detail=f"符合上限（剩余额度 {limit - char_count} 字）",
                    )
                )
            else:
                fail_count += 1
                results.append(
                    CheckItemResult(
                        rule_id=rule.id,
                        rule_kind=rule.kind,
                        rule_source=source,
                        expected=f"最多 {limit} 字",
                        actual=f"{char_count} 字",
                        status="FAIL",
                        detail=f"超出上限 {char_count - limit} 字",
                    )
                )

        else:  # manual / semantic
            verdict = judgments.get(rule.id, "pending")
            if verdict == "pass":
                pass_count += 1
                results.append(
                    CheckItemResult(
                        rule_id=rule.id,
                        rule_kind=rule.kind,
                        rule_source=source,
                        expected=f"语义条件：{rule.value}",
                        actual="人工判定：通过",
                        status="PASS",
                        detail="已由人工确认满足该语义条件",
                    )
                )
            elif verdict == "fail":
                fail_count += 1
                results.append(
                    CheckItemResult(
                        rule_id=rule.id,
                        rule_kind=rule.kind,
                        rule_source=source,
                        expected=f"语义条件：{rule.value}",
                        actual="人工判定：未通过",
                        status="FAIL",
                        detail="已由人工判定不满足该语义条件",
                    )
                )
            else:
                pending_count += 1
                results.append(
                    CheckItemResult(
                        rule_id=rule.id,
                        rule_kind=rule.kind,
                        rule_source=source,
                        expected=f"语义条件：{rule.value}",
                        actual="尚未人工判定",
                        status="PENDING",
                        detail="需由人工阅读候选内容后决定是否通过",
                    )
                )

    if fail_count > 0 and pending_count > 0:
        overall_status = "FAIL_AND_PENDING"
        overall_label = f"未通过（{fail_count} 项失败，{pending_count} 项待人工判断）"
    elif fail_count > 0:
        overall_status = "FAIL"
        overall_label = f"未通过（{fail_count} 项失败，{pass_count} 项通过）"
    elif pending_count > 0:
        overall_status = "PENDING"
        overall_label = f"待人工判断（{pass_count} 项通过，{pending_count} 项待核）"
    else:
        overall_status = "ALL_PASS"
        overall_label = (
            f"已启用条件通过（通过 {pass_count} 项，本轮未启用 {len(disabled_rules)} 项）"
        )

    return VerificationReport(
        overall_status=overall_status,
        overall_label=overall_label,
        candidate_char_count=char_count,
        items=results,
        blocking_reasons=[],
        disabled_rules=disabled_rules,
    )


def read_utf8_file_readonly(file_path: str | Path) -> str:
    """严格只读地读取用户显式选择的 UTF-8 文件。"""
    path = Path(file_path)
    with path.open("r", encoding="utf-8") as f:
        return f.read()


class CheckSession:
    """管理单个核验会话的状态与失效规则（防串任务）。

    - 切换对话：旧约束、旧确认、旧任务说明、旧候选及其路径、旧人工判定、旧核验结论全部清空。
    - 规则或目标变化：旧确认、旧任务说明、旧人工判定与旧核验结论全部失效，并重新判定冲突。
    - 候选内容变化：保留规则确认，仅重置人工判定并重新核验。
    """

    def __init__(self) -> None:
        self.dialogue_text: str = ""
        self.summary: DialogueSummary = DialogueSummary()
        self.confirmed: bool = False
        self.dialogue_dirty: bool = False
        self.goal_dirty: bool = False
        self.handoff_text: str = ""
        self.candidate_text: str = ""
        self.candidate_file_path: Optional[str] = None
        self.manual_judgments: Dict[str, str] = {}
        self.last_report: Optional[VerificationReport] = None
        self._custom_seq: int = 0

    def reset(self) -> None:
        """彻底清空当前会话（切换任务时使用）。"""
        self.dialogue_text = ""
        self.summary = DialogueSummary()
        self.confirmed = False
        self.dialogue_dirty = False
        self.goal_dirty = False
        self.handoff_text = ""
        self.candidate_text = ""
        self.candidate_file_path = None
        self.manual_judgments = {}
        self.last_report = None
        self._custom_seq = 0

    def load_dialogue(self, text: str) -> DialogueSummary:
        """载入新对话并解析；自动清空旧约束、旧确认、旧候选及其路径与旧核验结论。"""
        self.dialogue_text = text
        self.summary = extract_summary(text)
        self.confirmed = False
        self.dialogue_dirty = False
        self.goal_dirty = False
        self.handoff_text = ""
        self.candidate_text = ""
        self.candidate_file_path = None
        self.manual_judgments = {}
        self.last_report = None
        return self.summary

    def mark_dialogue_dirty(self, current_text: str) -> bool:
        """对话输入框被编辑但尚未重新提取时，标记失效并禁止确认旧规则。"""
        is_dirty = current_text != self.dialogue_text
        self.dialogue_dirty = is_dirty
        if is_dirty:
            self._invalidate_confirmation()
        return is_dirty

    def mark_goal_dirty(self, current_goal_text: str) -> bool:
        """目标输入框被编辑但尚未点击“更新目标”时，标记失效并禁止复制旧目标。"""
        saved_goal = self.summary.goal.text if self.summary.goal else ""
        is_dirty = current_goal_text.strip() != saved_goal
        self.goal_dirty = is_dirty
        if is_dirty:
            self._invalidate_confirmation()
        return is_dirty

    def _invalidate_confirmation(self) -> None:
        """规则或目标变化后，旧确认、任务说明、人工判定与核验结论全部失效。"""
        self.confirmed = False
        self.handoff_text = ""
        self.manual_judgments = {}
        self.last_report = None

    def set_goal(self, goal_text: str) -> None:
        cleaned = goal_text.strip()
        if cleaned:
            line_no = self.summary.goal.line_no if self.summary.goal else 0
            speaker = self.summary.goal.speaker if self.summary.goal else "手动编辑"
            self.summary.goal = DialogueSnippet(
                speaker=speaker,
                line_no=line_no,
                raw_text=cleaned,
                text=cleaned,
            )
        else:
            self.summary.goal = None
        self.goal_dirty = False
        self._invalidate_confirmation()

    def toggle_rule(self, rule_id: str, enabled: bool) -> bool:
        rule = self.summary.get_rule(rule_id)
        if rule is None:
            return False
        if rule.enabled != enabled:
            rule.enabled = enabled
            self.summary.recompute_conflicts()
            self._invalidate_confirmation()
        return True

    def edit_rule_value(self, rule_id: str, new_value: object) -> bool:
        rule = self.summary.get_rule(rule_id)
        if rule is None:
            return False
        if rule.kind == "max_chars":
            val = int(new_value)
            if val <= 0:
                raise ValueError("字数上限必须为正整数")
            rule.value = val
        else:
            val_str = str(new_value).strip()
            if not val_str:
                raise ValueError("规则内容不能为空")
            rule.value = val_str
        self.summary.recompute_conflicts()
        self._invalidate_confirmation()
        return True

    def add_manual_rule(self, kind: str, value: object) -> Rule:
        if kind not in {"must_include", "must_not_include", "max_chars", "manual"}:
            raise ValueError(f"不支持的规则类型：{kind}")
        parsed_val: object
        if kind == "max_chars":
            parsed_val = int(value)
            if parsed_val <= 0:
                raise ValueError("字数上限必须为正整数")
        else:
            parsed_val = str(value).strip()
            if not parsed_val:
                raise ValueError("规则内容不能为空")

        self._custom_seq += 1
        rule = Rule(
            id=f"U{self._custom_seq}",
            kind=kind,
            value=parsed_val,
            speaker="手动添加",
            line_no=0,
            raw_text=str(parsed_val),
            enabled=True,
        )
        self.summary.rules.append(rule)
        self.summary.recompute_conflicts()
        self._invalidate_confirmation()
        return rule

    def resolve_conflict_keep(self, conflict_id: str, keep_rule_id: str) -> bool:
        """解决冲突：仅保留指定规则，禁用同一冲突中的其他规则。"""
        target = None
        for conflict in self.summary.conflicts:
            if conflict.id == conflict_id:
                target = conflict
                break
        if target is None or keep_rule_id not in target.rule_ids:
            return False
        for rid in target.rule_ids:
            rule = self.summary.get_rule(rid)
            if rule is not None:
                rule.enabled = rid == keep_rule_id
        self.summary.recompute_conflicts()
        self._invalidate_confirmation()
        return True

    def confirm_constraints(
        self,
        current_dialogue: Optional[str] = None,
        current_goal: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """确认当前约束并生成可复制任务说明。"""
        if current_dialogue is not None and current_dialogue != self.dialogue_text:
            self.dialogue_dirty = True
        if self.dialogue_dirty:
            self._invalidate_confirmation()
            return False, "对话文本已修改，请先点击“提取摘要草稿”重新提取后再确认。"

        if current_goal is not None:
            saved_goal = self.summary.goal.text if self.summary.goal else ""
            if current_goal.strip() != saved_goal:
                self.goal_dirty = True
        if self.goal_dirty:
            self._invalidate_confirmation()
            return False, "任务目标已修改但尚未点击“更新目标”，请先更新目标后再确认。"

        self.summary.recompute_conflicts()
        unresolved = self.summary.unresolved_conflicts()
        if unresolved:
            self.confirmed = False
            self.handoff_text = ""
            return False, f"仍有 {len(unresolved)} 项未解决冲突，请先选择保留项。"
        if not self.summary.active_rules():
            self.confirmed = False
            self.handoff_text = ""
            return False, "当前没有已启用的约束规则，请先勾选或添加至少一条约束。"
        self.confirmed = True
        self.handoff_text = generate_handoff(self.summary)
        return True, "约束已确认，可复制任务说明或直接核验候选结果。"

    def get_copyable_handoff(
        self,
        current_dialogue: Optional[str] = None,
        current_goal: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """返回可复制的任务说明；若未确认或存在未同步的对话/目标修改则拒绝复制。"""
        if current_dialogue is not None and current_dialogue != self.dialogue_text:
            self.dialogue_dirty = True
        if self.dialogue_dirty:
            self._invalidate_confirmation()
            return False, "对话文本已修改，请先重新提取并确认约束后再复制。"

        if current_goal is not None:
            saved_goal = self.summary.goal.text if self.summary.goal else ""
            if current_goal.strip() != saved_goal:
                self.goal_dirty = True
        if self.goal_dirty:
            self._invalidate_confirmation()
            return False, "任务目标已修改但尚未点击“更新目标”，请先更新目标并重新确认后再复制。"

        if not self.confirmed or not self.handoff_text:
            return False, "请先确认当前约束后再复制任务说明。"
        return True, self.handoff_text

    def set_candidate_text(self, text: str, file_path: Optional[str] = None) -> None:
        """更新候选内容：不影响规则确认状态，仅清空旧人工判定并待重新核验。"""
        if text != self.candidate_text:
            self.manual_judgments = {}
            self.last_report = None
        self.candidate_text = text
        self.candidate_file_path = file_path

    def load_candidate_file(self, file_path: str | Path) -> str:
        """只读载入用户显式选择的候选文件。读失败时清空旧候选文本与旧结论并抛出异常。"""
        try:
            content = read_utf8_file_readonly(file_path)
        except Exception:
            self.candidate_text = ""
            self.manual_judgments = {}
            self.last_report = None
            raise
        self.set_candidate_text(content, file_path=str(file_path))
        return content

    def set_manual_judgment(self, rule_id: str, verdict: str) -> None:
        if verdict not in {"pass", "fail", "pending"}:
            raise ValueError("人工判定仅支持 pass / fail / pending")
        self.manual_judgments[rule_id] = verdict

    def run_verification(self) -> VerificationReport:
        self.summary.recompute_conflicts()
        self.last_report = verify_candidate(
            summary=self.summary,
            confirmed=self.confirmed,
            candidate_text=self.candidate_text,
            manual_judgments=self.manual_judgments,
        )
        return self.last_report
