"""Context Check 第一阶段双向共享桥接（仅使用 Python 3 标准库）。

支持：
- Codex 原生钩子：UserPromptSubmit / Stop
- Antigravity 原生钩子：PreInvocation / Stop
- setup 命令：向指定新测试工作区生成本地 .codex/hooks.json 与 .agents/hooks.json（拒绝覆盖）
- 显式前缀【接续 任务名】绑定会话；未绑定不采集不分享；按工作区与任务名隔离
- 暂停/恢复、应用共享授权、解绑、撤销、清空、状态预览、冲突裁决与只读候选文件核验
- 基于文件锁与原子写入的本地持久化（写入 <workspace>/.context-check/ 且自带 .gitignore）

安全边界：
- 仅限命令行指定的单个工作区；校验 payload cwd 必须位于该工作区内。
- 绝不读取外部会话、全局设置、私有文件或凭证；绝不执行输入；绝不共享原始聊天记录。
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from typing import Any, Dict, Iterator, List, Optional, Tuple

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:
    fcntl = None  # Windows 使用 msvcrt

try:
    import msvcrt  # type: ignore[import-not-found]
except ImportError:
    msvcrt = None

from checker import (
    DialogueSnippet,
    DialogueSummary,
    Rule,
    extract_summary,
    read_utf8_file_readonly,
    verify_candidate,
)


STATE_DIR_NAME = ".context-check"
STATE_FILE_NAME = "state.json"
LOCK_FILE_NAME = "state.lock"
MAX_GOAL_CHARS = 80

_BIND_PREFIX_RE = re.compile(r"^\s*【接续\s*[:：]?\s*([^】\s]+)\s*】\s*(.*)$", re.DOTALL)
_VALID_TASK_NAME_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]{1,32}$")
_EXPLICIT_REVISE_MAX_RE = re.compile(
    r"(?:改为|改成|调整为|修改为)\s*(?:最多|不超过|至多)\s*(\d+)\s*字"
)
_EXPLICIT_GOAL_RE = re.compile(r"^\s*(?:任务目标|目标)\s*[:：]\s*(.+)$")
_CLEAR_WRITING_GOAL_RE = re.compile(r"^\s*(?:写|撰写|起草|编写|制作|生成|整理)\S+")
_SENSITIVE_RE = re.compile(
    r"(?:\b1[3-9]\d{9}\b|\b\d{17}[\dXx]\b|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|"
    r"\bsk-[A-Za-z0-9]{12,}\b|(?:密码|口令|密钥|token|secret|password|api[_-]?key)\s*[:：=])",
    re.IGNORECASE,
)
_INJECTED_MARKER = "[Context Check 任务同步｜"


def _is_valid_task_name(name: str) -> bool:
    return bool(_VALID_TASK_NAME_RE.match(str(name or "").strip()))


def _contains_sensitive_content(text: str) -> bool:
    return bool(_SENSITIVE_RE.search(str(text or "")))


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _redact_id(value: str) -> str:
    """对会话/轮次标识做轻量脱敏用于审计展示。"""
    s = str(value or "")
    if len(s) <= 8:
        return s
    return f"{s[:4]}…{s[-3:]}"


def _file_signature(file_path: Path) -> Dict[str, Any]:
    data = file_path.read_bytes()
    st = file_path.stat()
    return {
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def _is_path_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _has_symlink_escape(target: Path, workspace: Path) -> bool:
    """检查目标路径及其位于工作区内的父目录是否存在符号链接逃逸。"""
    ws_resolved = workspace.resolve()
    try:
        rel = target.relative_to(ws_resolved)
    except ValueError:
        return not _is_path_within(target, ws_resolved)
    cur = ws_resolved
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            if not _is_path_within(cur.resolve(), ws_resolved):
                return True
    return not _is_path_within(target.resolve(), ws_resolved)


def _validate_workspace_cwd(workspace: Path, payload: Dict[str, Any]) -> Tuple[bool, str]:
    """校验 hook payload 中的 cwd/workspacePath/workspacePaths 必须存在且位于指定工作区内。"""
    ws_resolved = workspace.resolve()
    raw_cwd = payload.get("cwd") or payload.get("workspacePath") or payload.get("workspace")
    if raw_cwd:
        try:
            cwd_path = Path(str(raw_cwd)).resolve()
        except Exception:
            return False, "cwd 路径无效"
        if not _is_path_within(cwd_path, ws_resolved):
            return False, "工作区校验失败：payload 路径不在指定工作区内"
        return True, ""

    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list) and ws_paths:
        for item in ws_paths:
            try:
                if _is_path_within(Path(str(item)).resolve(), ws_resolved):
                    return True, ""
            except Exception:
                continue
        return False, "工作区校验失败：workspacePaths 不包含指定工作区"

    return False, "缺少 cwd/workspacePaths，拒绝处理"


def _empty_state(workspace: Path) -> Dict[str, Any]:
    return {
        "version": 1,
        "workspace": str(workspace.resolve()),
        "bindings": {},  # "<app>:<session_id>" -> task_name
        "tasks": {},     # task_name -> task_dict
    }


def _new_task(name: str) -> Dict[str, Any]:
    now = _utc_now()
    return {
        "name": name,
        "created_at": now,
        "updated_at": now,
        "paused": False,
        "allowed_apps": ["codex", "antigravity", "dsh"],
        "goal": None,  # {"text", "source_app", "turn_id"}
        "rules": [],   # [{"id", "kind", "value", "enabled", "source_app", "turn_id", "origin"}]
        "revisions": [],  # [{"old_value", "new_value", "kind", "reason", "source_app", "turn_id"}]
        "conflicts": [],  # [{"id", "kind", "rule_ids", "description"}]
        "pending_items": [],  # [{"text", "reason", "source_app", "turn_id"}]
        "candidate_file": None,
        "last_verified_file_sig": None,
        "turn_file_baseline": {},  # "<app>:<session_id>" -> sig dict or "missing" or None
        "processed_events": [],
        "last_injected_turn": {},  # "<app>:<session_id>" -> turn_id
        "last_injected_sig": {},   # "<app>:<session_id>" -> "<turn_key>"
        "latest_turn_id": {},      # "<app>:<session_id>" -> opaque turn_id (Codex)
        "session_turn_state": {},  # "<app>:<session_id>" -> {"open": bool, "turn_key": str, "initial_steps": Any}
        "state_version": 0,
        "last_verification": None,
        "audit_log": [],
        "undo_stack": [],
        "rule_seq": 0,
    }


def _ensure_state_dir(workspace: Path) -> Path:
    ws = workspace.resolve()
    state_dir = ws / STATE_DIR_NAME
    if _has_symlink_escape(state_dir, ws):
        raise ValueError("状态目录路径通过符号链接逃出工作区，已拒绝")
    state_dir.mkdir(parents=True, exist_ok=True)
    gitignore = state_dir / ".gitignore"
    if _has_symlink_escape(gitignore, ws):
        raise ValueError(".gitignore 路径通过符号链接逃出工作区，已拒绝")
    if not gitignore.exists():
        gitignore.write_text("*\n", encoding="utf-8")
    return state_dir


def _quote_cmd_arg(value: str) -> str:
    """跨平台安全引用命令行参数（Windows 用双引号，macOS/Linux 用 shlex.quote）。"""
    if os.name == "nt":
        return subprocess.list2cmdline([value])
    return shlex.quote(value)


def _acquire_file_lock(lock_file: Any) -> None:
    if fcntl is not None:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
    elif msvcrt is not None:
        lock_file.seek(0)
        if lock_file.tell() == 0:
            lock_file.write(" ")
            lock_file.flush()
            lock_file.seek(0)
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)


def _release_file_lock(lock_file: Any) -> None:
    if fcntl is not None:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        lock_file.seek(0)
        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)


@contextmanager
def _locked_state(workspace: Path) -> Iterator[Dict[str, Any]]:
    """通过跨平台文件锁加载状态，并在退出时原子写回（并发安全）。"""
    state_dir = _ensure_state_dir(workspace)
    lock_path = state_dir / LOCK_FILE_NAME
    state_path = state_dir / STATE_FILE_NAME

    if lock_path.is_symlink() or state_path.is_symlink():
        raise ValueError("拒绝使用符号链接指向的状态或锁文件")
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        _acquire_file_lock(lock_file)
        try:
            if state_path.exists():
                state = json.loads(state_path.read_text(encoding="utf-8"))
            else:
                state = _empty_state(workspace)
            yield state
            # 原子写入，避免并发读写产生半截 JSON
            fd, tmp_name = tempfile.mkstemp(dir=str(state_dir), prefix=".state_", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
                    json.dump(state, tmp_f, ensure_ascii=False, indent=2)
                os.replace(tmp_name, state_path)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise
        finally:
            _release_file_lock(lock_file)


def _read_state_readonly(workspace: Path) -> Dict[str, Any]:
    ws = workspace.resolve()
    state_path = ws / STATE_DIR_NAME / STATE_FILE_NAME
    if _has_symlink_escape(state_path, ws):
        raise ValueError("状态文件路径通过符号链接逃出工作区，已拒绝")
    if not state_path.exists():
        return _empty_state(ws)
    return json.loads(state_path.read_text(encoding="utf-8"))


def _append_audit(task: Dict[str, Any], kind: str, app: str, session_id: str, turn_id: str, detail: str) -> None:
    """记录脱敏审计日志（不保存原始聊天正文）。"""
    task["audit_log"].append(
        {
            "time": _utc_now(),
            "kind": kind,
            "app": app,
            "session": _redact_id(session_id),
            "turn": str(turn_id or "-"),
            "detail": detail,
        }
    )
    # 保留最近 100 条，防止无限增长
    if len(task["audit_log"]) > 100:
        task["audit_log"] = task["audit_log"][-100:]


def _task_to_dialogue_summary(task: Dict[str, Any]) -> DialogueSummary:
    """将任务的结构化持久化数据转为 checker.DialogueSummary。"""
    goal = None
    if task.get("goal"):
        g = task["goal"]
        goal = DialogueSnippet(
            speaker=g.get("source_app", "用户"),
            line_no=0,
            raw_text=g["text"],
            text=g["text"],
        )

    rules: List[Rule] = []
    for r in task.get("rules", []):
        rules.append(
            Rule(
                id=r["id"],
                kind=r["kind"],
                value=r["value"],
                speaker=r.get("origin", r.get("source_app", "用户")),
                line_no=0,
                raw_text=r.get("raw_label", str(r["value"])),
                enabled=bool(r.get("enabled", True)),
            )
        )

    summary = DialogueSummary(goal=goal, rules=rules)
    summary.recompute_conflicts()
    return summary


def _sync_conflicts_on_task(task: Dict[str, Any]) -> List[Dict[str, Any]]:
    summary = _task_to_dialogue_summary(task)
    conflicts_out: List[Dict[str, Any]] = []
    for c in summary.conflicts:
        conflicts_out.append(
            {
                "id": c.id,
                "kind": c.kind,
                "rule_ids": list(c.rule_ids),
                "description": c.description,
            }
        )
    task["conflicts"] = conflicts_out
    return conflicts_out


def _unresolved_conflicts(task: Dict[str, Any]) -> List[Dict[str, Any]]:
    enabled_ids = {r["id"] for r in task.get("rules", []) if r.get("enabled", True)}
    return [
        c
        for c in task.get("conflicts", [])
        if sum(1 for rid in c["rule_ids"] if rid in enabled_ids) > 1
    ]


def _push_undo_snapshot(task: Dict[str, Any]) -> None:
    snap = {
        "goal": json.loads(json.dumps(task["goal"])),
        "rules": json.loads(json.dumps(task["rules"])),
        "revisions": json.loads(json.dumps(task["revisions"])),
        "conflicts": json.loads(json.dumps(task["conflicts"])),
        "pending_items": json.loads(json.dumps(task["pending_items"])),
        "rule_seq": task["rule_seq"],
    }
    task["undo_stack"].append(snap)
    if len(task["undo_stack"]) > 20:
        task["undo_stack"] = task["undo_stack"][-20:]


def _apply_incremental_prompt(
    task: Dict[str, Any], prompt_body: str, app: str, session_id: str, turn_id: str
) -> Dict[str, Any]:
    """从单次用户提示中增量提取结构化目标、规则、修订与歧义项。

    规则：
    - 仅提取明确、短的目标（首次）及必含/禁含/字数上限与显式修订。
    - 助手建议（如文本内出现“助手：...”）绝不转为要求。
    - 保留未受影响规则；发生变更时令旧核验失效。
    """
    body = prompt_body.strip()
    if not body:
        return {"changed": False, "new_rule_keys": set()}

    # 忽略自己注入的文本，防止回环提取
    if _INJECTED_MARKER in body:
        return {"changed": False, "new_rule_keys": set()}

    # 若检测到敏感内容，不提取也不自动传输，仅记录脱敏待核提示
    if _contains_sensitive_content(body):
        _push_undo_snapshot(task)
        task["pending_items"].append(
            {
                "text": "检测到可能敏感内容（未采集、未传输）",
                "reason": "检测到可能敏感内容，已跳过自动采集与跨应用分享",
                "source_app": app,
                "turn_id": str(turn_id),
            }
        )
        task["last_verification"] = None
        task["state_version"] = int(task.get("state_version", 0)) + 1
        task["updated_at"] = _utc_now()
        return {"changed": True, "new_rule_keys": set()}

    # 若文本未带发言人前缀，默认视作本轮用户输入；若含多行，仅首行补“用户：”
    lines = body.splitlines()
    if not re.match(r"^\s*(?:用户|user|助手|assistant)\s*[:：]", lines[0], re.IGNORECASE):
        lines[0] = f"用户：{lines[0]}"
    parsed = extract_summary("\n".join(lines))

    explicit_revise = bool(_EXPLICIT_REVISE_MAX_RE.search(body))
    origin = f"{app} / turn-{turn_id}" if turn_id else app

    def next_rule_id() -> str:
        task["rule_seq"] = int(task.get("rule_seq", 0)) + 1
        return f"R{task['rule_seq']}"

    # 目标必须为显式“目标：...”或明确写作目标，且不超过 MAX_GOAL_CHARS
    candidate_goal: Optional[str] = None
    if task["goal"] is None:
        raw_goal_text = ""
        m_exp = _EXPLICIT_GOAL_RE.match(body.splitlines()[0].strip())
        if m_exp:
            raw_goal_text = m_exp.group(1).strip().rstrip("。；;")
        elif parsed.goal is not None:
            g_cand = parsed.goal.text.strip()
            m_exp2 = _EXPLICIT_GOAL_RE.match(g_cand)
            if m_exp2:
                raw_goal_text = m_exp2.group(1).strip().rstrip("。；;")
            elif _CLEAR_WRITING_GOAL_RE.match(g_cand):
                raw_goal_text = g_cand
        if raw_goal_text and len(raw_goal_text) <= MAX_GOAL_CHARS and not _contains_sensitive_content(raw_goal_text):
            candidate_goal = raw_goal_text

    # 仅保留结构化机械规则（必含/禁含/字数上限）；未知语义不存入 manual 规则也不注入
    struct_rules = [r for r in parsed.rules if r.kind in {"must_include", "must_not_include", "max_chars"}]
    manual_rules = [r for r in parsed.rules if r.kind == "manual"]

    will_change = bool(candidate_goal or struct_rules or manual_rules or parsed.uncertain_items)
    if not will_change:
        return {"changed": False, "new_rule_keys": set()}

    _push_undo_snapshot(task)
    new_rule_keys = set()

    if candidate_goal is not None:
        task["goal"] = {"text": candidate_goal, "source_app": app, "turn_id": str(turn_id)}

    for rule in struct_rules:
        if rule.kind == "max_chars":
            limit = int(rule.value)
            existing_max = [r for r in task["rules"] if r["kind"] == "max_chars"]
            if explicit_revise and existing_max:
                old_ids = {r["id"] for r in existing_max}
                for old in existing_max:
                    task["revisions"].append(
                        {
                            "kind": "max_chars",
                            "old_value": old["value"],
                            "new_value": limit,
                            "reason": f"{origin} 显式更正：字数上限由 {old['value']} 字改为 {limit} 字",
                            "source_app": app,
                            "turn_id": str(turn_id),
                        }
                    )
                task["rules"] = [r for r in task["rules"] if r["id"] not in old_ids]
            elif any(int(r["value"]) == limit for r in existing_max):
                new_rule_keys.add(("max_chars", limit))
                continue

            rid = next_rule_id()
            task["rules"].append(
                {
                    "id": rid,
                    "kind": "max_chars",
                    "value": limit,
                    "enabled": True,
                    "source_app": app,
                    "turn_id": str(turn_id),
                    "origin": origin,
                    "raw_label": f"最多 {limit} 字",
                }
            )
            new_rule_keys.add(("max_chars", limit))

        elif rule.kind in {"must_include", "must_not_include"}:
            term = str(rule.value)
            if _contains_sensitive_content(term):
                task["pending_items"].append(
                    {
                        "text": "规则含可能敏感内容（未采集）",
                        "reason": "规则词项疑似敏感内容，已跳过采集",
                        "source_app": app,
                        "turn_id": str(turn_id),
                    }
                )
                continue
            if any(r["kind"] == rule.kind and str(r["value"]) == term for r in task["rules"]):
                new_rule_keys.add((rule.kind, term))
                continue
            rid = next_rule_id()
            label = f"必须包含「{term}」" if rule.kind == "must_include" else f"不得包含「{term}」"
            task["rules"].append(
                {
                    "id": rid,
                    "kind": rule.kind,
                    "value": term,
                    "enabled": True,
                    "source_app": app,
                    "turn_id": str(turn_id),
                    "origin": origin,
                    "raw_label": label,
                }
            )
            new_rule_keys.add((rule.kind, term))

    # 未知语义要求：不保存原文、不加入 rules、不注入，仅计入待核项
    if manual_rules:
        task["pending_items"].append(
            {
                "text": f"存在 {len(manual_rules)} 项未解析语义要求（待人工核验）",
                "reason": f"存在 {len(manual_rules)} 项无法机械解析的用户要求，仅作待核提醒，不自动共享原文",
                "source_app": app,
                "turn_id": str(turn_id),
            }
        )

    for item in parsed.uncertain_items:
        # 助手建议、否定/示例、引用、代码块均只留待确认，绝不升级为规则
        if item.kind != "unparsed_user":
            task["pending_items"].append(
                {
                    "text": item.reason,
                    "reason": f"[{item.speaker}] {item.reason}",
                    "source_app": app,
                    "turn_id": str(turn_id),
                }
            )
        else:
            if not any(p["reason"] == item.reason and p["turn_id"] == str(turn_id) for p in task["pending_items"]):
                task["pending_items"].append(
                    {
                        "text": item.reason,
                        "reason": item.reason,
                        "source_app": app,
                        "turn_id": str(turn_id),
                    }
                )

    _sync_conflicts_on_task(task)
    task["last_verification"] = None
    task["state_version"] = int(task.get("state_version", 0)) + 1
    task["updated_at"] = _utc_now()
    return {"changed": True, "new_rule_keys": new_rule_keys}


def build_trusted_injection(
    task: Dict[str, Any], target_app: str, skip_rule_keys: Optional[set] = None
) -> Optional[str]:
    """构建仅含可信现行结构化字段的注入摘要（绝不含原始聊天、助手建议或已撤销/被替代的历史数字）。"""
    if task.get("paused"):
        return None
    if target_app not in task.get("allowed_apps", []):
        return None

    skip = skip_rule_keys or set()
    unresolved = _unresolved_conflicts(task)
    conflict_rule_ids = {rid for c in unresolved for rid in c["rule_ids"]}

    active_rules = [
        r
        for r in task.get("rules", [])
        if r.get("enabled", True)
        and r.get("kind") in {"must_include", "must_not_include", "max_chars"}
        and r["id"] not in conflict_rule_ids
        and (r["kind"], r["value"]) not in skip
    ]

    if not task.get("goal") and not active_rules and not unresolved:
        return None

    lines: List[str] = [
        f"{_INJECTED_MARKER}任务：{task['name']}｜仅可信结构化约束]",
    ]
    if task.get("goal") and not _contains_sensitive_content(task["goal"]["text"]):
        lines.append(f"任务目标：{task['goal']['text']}")

    if active_rules:
        lines.append("当前生效约束：")
        for idx, r in enumerate(active_rules, start=1):
            if r["kind"] == "must_include":
                desc = f"必须包含「{r['value']}」"
            elif r["kind"] == "must_not_include":
                desc = f"不得包含「{r['value']}」"
            else:
                desc = f"最多 {r['value']} 字（去空白 Unicode 码点数）"
            lines.append(f"{idx}. {desc}")

    if unresolved:
        lines.append("待用户裁决冲突（暂未生效，请勿自行覆盖）：")
        for c in unresolved:
            lines.append(f"- {c['description']}")

    return "\n".join(lines)


def _snapshot_candidate_baseline(task: Dict[str, Any], workspace: Path) -> Any:
    """在每轮首次提交时记录指定候选文件的基线签名；无文件或不存在时返回 None/'missing'。"""
    cand_file_str = task.get("candidate_file")
    if not cand_file_str:
        return None
    cand_path = Path(cand_file_str)
    if not cand_path.is_absolute():
        cand_path = workspace / cand_path
    if _has_symlink_escape(cand_path, workspace) or not cand_path.exists():
        return "missing"
    try:
        return _file_signature(cand_path.resolve())
    except Exception:
        return "missing"


def _verify_task_with_evidence(
    task: Dict[str, Any],
    workspace: Path,
    app: str,
    session_id: str,
    turn_id: str,
    assistant_message: Optional[str] = None,
    baseline_sig: Any = None,
    manual_mode: bool = False,
) -> Dict[str, Any]:
    """用 checker.py 核验指定输出文件或可用回答；处理过期/空缺文件与越界路径，绝不误判通过。"""
    summary = _task_to_dialogue_summary(task)
    cand_file_str = task.get("candidate_file")

    # 1) 优先核验用户指定的候选输出文件
    if cand_file_str:
        cand_path = Path(cand_file_str)
        if not cand_path.is_absolute():
            cand_path = workspace / cand_path
        if _has_symlink_escape(cand_path, workspace):
            result = {
                "overall_status": "NO_EVIDENCE",
                "overall_label": "候选文件路径越界或含外部符号链接（已拒绝读取）",
                "evidence_source": "path_rejected",
                "turn_id": str(turn_id),
                "app": app,
                "report_text": "核验结论：候选文件路径越界，已拒绝读取。",
            }
            task["last_verification"] = result
            _append_audit(task, "verified", app, session_id, turn_id, "path_rejected -> NO_EVIDENCE")
            return result
        cand_path = cand_path.resolve()
        if not cand_path.exists():
            result = {
                "overall_status": "NO_EVIDENCE",
                "overall_label": "候选文件不存在（结果未知，不可通过）",
                "evidence_source": "missing_file",
                "turn_id": str(turn_id),
                "app": app,
                "report_text": "核验结论：候选文件不存在（结果未知，不可通过）",
            }
            task["last_verification"] = result
            _append_audit(task, "verified", app, session_id, turn_id, "missing_file -> NO_EVIDENCE")
            return result

        try:
            current_sig = _file_signature(cand_path)
        except Exception:
            result = {
                "overall_status": "NO_EVIDENCE",
                "overall_label": "候选文件读取失败（结果未知，不可通过）",
                "evidence_source": "read_error",
                "turn_id": str(turn_id),
                "app": app,
                "report_text": "核验结论：候选文件读取失败（结果未知，不可通过）",
            }
            task["last_verification"] = result
            _append_audit(task, "verified", app, session_id, turn_id, "read_error -> NO_EVIDENCE")
            return result

        # Stop 自动核验：若与本轮提交前基线或上一轮已核验签名一致，视为未更新，绝不误判通过
        if not manual_mode:
            if (isinstance(baseline_sig, dict) and baseline_sig == current_sig) or (
                task.get("last_verified_file_sig") == current_sig
            ):
                result = {
                    "overall_status": "STALE_CANDIDATE",
                    "overall_label": "候选文件在本轮未更新（结果未知，不可通过）",
                    "evidence_source": "stale_file",
                    "turn_id": str(turn_id),
                    "app": app,
                    "report_text": "核验结论：候选文件相对于本轮提交前未更新，结果未知，不能显示通过。",
                }
                task["last_verification"] = result
                _append_audit(task, "verified", app, session_id, turn_id, "stale_file -> STALE_CANDIDATE")
                return result

        try:
            content = read_utf8_file_readonly(cand_path)
        except Exception:
            result = {
                "overall_status": "NO_EVIDENCE",
                "overall_label": "候选文件 UTF-8 解码失败（结果未知，不可通过）",
                "evidence_source": "decode_error",
                "turn_id": str(turn_id),
                "app": app,
                "report_text": "核验结论：候选文件不是有效 UTF-8 文本，结果未知，不可通过。",
            }
            task["last_verification"] = result
            _append_audit(task, "verified", app, session_id, turn_id, "decode_error -> NO_EVIDENCE")
            return result

        report = verify_candidate(summary=summary, confirmed=True, candidate_text=content)
        task["last_verified_file_sig"] = current_sig
        result = {
            "overall_status": report.overall_status,
            "overall_label": report.overall_label,
            "evidence_source": f"candidate_file:{cand_path.name}",
            "turn_id": str(turn_id),
            "app": app,
            "report_text": report.format_text(),
        }
        task["last_verification"] = result
        _append_audit(
            task, "verified", app, session_id, turn_id, f"file:{cand_path.name} -> {report.overall_status}"
        )
        return result

    # 2) 未指定文件时，若收到可用回答正文（如 Codex Stop 的 last_assistant_message），仅作为证据核验
    if assistant_message and assistant_message.strip():
        report = verify_candidate(summary=summary, confirmed=True, candidate_text=assistant_message)
        result = {
            "overall_status": report.overall_status,
            "overall_label": report.overall_label,
            "evidence_source": "assistant_message",
            "turn_id": str(turn_id),
            "app": app,
            "report_text": report.format_text(),
        }
        task["last_verification"] = result
        _append_audit(
            task, "verified", app, session_id, turn_id, f"assistant_message -> {report.overall_status}"
        )
        return result

    # 3) 既无文件也无回答正文（如 Antigravity Stop 或空回复）：明确标未知，绝不假设通过
    result = {
        "overall_status": "NO_EVIDENCE",
        "overall_label": "未取得回复正文且未指定候选文件（结果未知，不可通过）",
        "evidence_source": "missing",
        "turn_id": str(turn_id),
        "app": app,
        "report_text": "核验结论：未取得回复正文且未指定更新后的候选文件，结果未知，不能显示通过。",
    }
    task["last_verification"] = result
    _append_audit(task, "verified", app, session_id, turn_id, "missing -> NO_EVIDENCE")
    return result


# ---------- 原生 Hook 事件处理 ----------


def handle_hook(app: str, event: str, workspace: Path, payload: Dict[str, Any]) -> Dict[str, Any]:
    """统一处理 Codex 与 Antigravity 原生 hook 事件。"""
    ok_ws, _err = _validate_workspace_cwd(workspace, payload)
    if not ok_ws:
        return {}

    if app in {"codex", "dsh"}:
        session_id = str(payload.get("session_id") or "")
        turn_id = str(payload.get("turn_id") or "")
        prompt = str(payload.get("prompt") or "")
        assistant_message = (
            payload.get("last_assistant_message")
            if payload.get("last_assistant_message") is not None
            else payload.get("assistant_message")
        )
        initial_steps = None
    elif app == "antigravity":
        session_id = str(payload.get("conversationId") or payload.get("session_id") or "")
        turn_id = str(payload.get("invocationNum") if payload.get("invocationNum") is not None else "")
        prompt = str(payload.get("lastUserInput") or payload.get("prompt") or "")
        assistant_message = None  # Antigravity 原生 Stop 无回复正文
        initial_steps = payload.get("initialNumSteps")
    else:
        return {}

    if not session_id:
        return {}

    session_key = f"{app}:{session_id}"

    with _locked_state(workspace) as state:
        # 1) 提交前事件（Codex/DSH UserPromptSubmit / Antigravity PreInvocation）
        if (app in {"codex", "dsh"} and event == "UserPromptSubmit") or (
            app == "antigravity" and event == "PreInvocation"
        ):
            # 忽略自身注入的文本，防止回环绑定或提取
            if _INJECTED_MARKER in prompt:
                return {}

            bind_match = _BIND_PREFIX_RE.match(prompt)
            if bind_match:
                task_name = bind_match.group(1).strip()
                if not _is_valid_task_name(task_name):
                    return {}
                prompt_body = bind_match.group(2).strip()
                existing_task = state["tasks"].get(task_name)
                if existing_task is not None and app not in existing_task.get("allowed_apps", []):
                    # 已被禁用的 app 拒绝绑定写入与分享
                    return {}
                state["bindings"][session_key] = task_name
                if task_name not in state["tasks"]:
                    state["tasks"][task_name] = _new_task(task_name)
                task = state["tasks"][task_name]
                _append_audit(task, "bind", app, session_id, turn_id, f"绑定任务：{task_name}")
            else:
                task_name = state["bindings"].get(session_key)
                if not task_name or task_name not in state["tasks"]:
                    return {}
                prompt_body = prompt
                task = state["tasks"][task_name]

            if task.get("paused"):
                _append_audit(task, "paused_skip", app, session_id, turn_id, "任务已暂停，跳过采集与注入")
                return {}

            if app not in task.get("allowed_apps", []):
                _append_audit(task, "denied_app", app, session_id, turn_id, f"应用 {app} 未授权，拒绝写入与分享")
                return {}

            if app in {"codex", "dsh"}:
                event_key = f"{app}:UserPromptSubmit:{session_id}:{turn_id}"
                if turn_id and event_key in task["processed_events"]:
                    return {}
                if turn_id:
                    task["processed_events"].append(event_key)
                    if len(task["processed_events"]) > 300:
                        task["processed_events"] = task["processed_events"][-300:]
                    # 不透明 UUID：直接记录最近一次提交的 turn_id，不解析尾数
                    task.setdefault("latest_turn_id", {})[session_key] = turn_id
                    effective_turn = turn_id
                else:
                    # 若 dsh 桥接未提供 turn_id，使用轮次周期计数器跟踪开放轮次
                    turn_states = task.setdefault("session_turn_state", {})
                    tstate = turn_states.get(session_key)
                    next_seq = int((tstate or {}).get("seq", 0)) + 1
                    turn_key = f"{app}-{next_seq}"
                    turn_states[session_key] = {
                        "open": True,
                        "turn_key": turn_key,
                        "initial_steps": None,
                        "seq": next_seq,
                        "retry_triggered": False,
                    }
                    effective_turn = turn_key
                # 有 turn_id 时也重置该轮的 retry_triggered 标记
                if turn_id:
                    task.setdefault("session_turn_state", {})[session_key] = {
                        "open": True,
                        "turn_key": turn_id,
                        "initial_steps": None,
                        "seq": int(task.get("session_turn_state", {}).get(session_key, {}).get("seq", 0)) + 1,
                        "retry_triggered": False,
                    }
            else:
                # Antigravity：invocationNum > 0 必为同轮工具调用后的续调，直接跳过防重注
                raw_inv = payload.get("invocationNum")
                if raw_inv is not None:
                    try:
                        if int(raw_inv) > 0:
                            return {}
                    except (TypeError, ValueError):
                        pass

                # invocationNum == 0（或缺失）时，结合 Stop 周期与 initialNumSteps 判定新用户轮次
                turn_states = task.setdefault("session_turn_state", {})
                tstate = turn_states.get(session_key)
                is_new_turn = False
                if tstate is None or not tstate.get("open"):
                    is_new_turn = True
                elif (
                    initial_steps is not None
                    and tstate.get("initial_steps") is not None
                    and initial_steps != tstate.get("initial_steps")
                ):
                    is_new_turn = True

                if not is_new_turn:
                    return {}

                next_seq = int((tstate or {}).get("seq", 0)) + 1
                turn_key = (
                    f"ag-{next_seq}-steps-{initial_steps}"
                    if initial_steps is not None
                    else f"ag-{next_seq}"
                )
                turn_states[session_key] = {
                    "open": True,
                    "turn_key": turn_key,
                    "initial_steps": initial_steps,
                    "seq": next_seq,
                }
                effective_turn = turn_key

            # 新轮次首次提交：记录候选文件基线并清空旧轮次核验结论
            task.setdefault("turn_file_baseline", {})[session_key] = _snapshot_candidate_baseline(
                task, workspace
            )
            task["last_verification"] = None

            inc = _apply_incremental_prompt(task, prompt_body, app, session_id, effective_turn)
            _append_audit(
                task,
                "received",
                app,
                session_id,
                effective_turn,
                f"规则数={len(task['rules'])}，变更={inc['changed']}",
            )

            injected_text = build_trusted_injection(
                task, target_app=app, skip_rule_keys=inc["new_rule_keys"]
            )
            if not injected_text:
                return {}

            task.setdefault("last_injected_turn", {})[session_key] = effective_turn
            _append_audit(task, "injected", app, session_id, effective_turn, f"已向 {app} 注入可信摘要")

            if app in {"codex", "dsh"}:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "additionalContext": injected_text,
                    }
                }
            return {
                "injectSteps": [
                    {
                        "userMessage": injected_text,
                    }
                ]
            }

        # 2) 结束事件（Codex Stop / Antigravity Stop）
        if event == "Stop":
            task_name = state["bindings"].get(session_key)
            if not task_name or task_name not in state["tasks"]:
                return {}
            task = state["tasks"][task_name]

            if task.get("paused"):
                _append_audit(task, "paused_skip", app, session_id, turn_id, "任务已暂停，跳过 Stop 核验")
                return {}

            if app not in task.get("allowed_apps", []):
                _append_audit(task, "denied_app", app, session_id, turn_id, f"应用 {app} 未授权，拒绝 Stop 核验")
                return {}

            if app in {"codex", "dsh"}:
                turn_states = task.setdefault("session_turn_state", {})
                tstate = turn_states.get(session_key)
                if turn_id:
                    event_key = f"{app}:Stop:{session_id}:{turn_id}"
                    already_retrying = bool(payload.get("stop_hook_active")) or bool(
                        (tstate or {}).get("retry_triggered")
                    )
                    if event_key in task["processed_events"] and not already_retrying:
                        return {}
                    expected_turn_id = task.get("latest_turn_id", {}).get(session_key)
                    if expected_turn_id is None or turn_id != expected_turn_id:
                        _append_audit(
                            task,
                            "stale_turn_ignored",
                            app,
                            session_id,
                            turn_id,
                            "忽略未知或迟到的 Stop（与当前会话最近提交 turn_id 不匹配）",
                        )
                        return {}
                    if event_key not in task["processed_events"]:
                        task["processed_events"].append(event_key)
                        if len(task["processed_events"]) > 300:
                            task["processed_events"] = task["processed_events"][-300:]
                    effective_turn = turn_id
                else:
                    if app == "codex":
                        _append_audit(
                            task,
                            "stale_turn_ignored",
                            app,
                            session_id,
                            turn_id,
                            "忽略缺少 turn_id 的 Codex Stop",
                        )
                        return {}
                    if tstate is None or not tstate.get("open"):
                        _append_audit(
                            task,
                            "stale_turn_ignored",
                            app,
                            session_id,
                            turn_id,
                            "忽略无对应开放轮次或重复的 DSH Stop",
                        )
                        return {}
                    tstate["open"] = False
                    effective_turn = str(tstate.get("turn_key") or "dsh-stop")
            else:
                turn_states = task.setdefault("session_turn_state", {})
                tstate = turn_states.get(session_key)
                if tstate is None or not tstate.get("open"):
                    _append_audit(
                        task,
                        "stale_turn_ignored",
                        app,
                        session_id,
                        turn_id,
                        "忽略无对应开放轮次或重复的 Antigravity Stop",
                    )
                    return {}
                tstate["open"] = False
                effective_turn = str(tstate.get("turn_key") or turn_id or "ag-stop")

            baseline_sig = task.get("turn_file_baseline", {}).get(session_key)
            ver_res = _verify_task_with_evidence(
                task=task,
                workspace=workspace,
                app=app,
                session_id=session_id,
                turn_id=effective_turn,
                assistant_message=str(assistant_message) if assistant_message is not None else None,
                baseline_sig=baseline_sig,
                manual_mode=False,
            )

            # Antigravity / DSH 输出核验失败时，自动要求模型先重读原文件并重新生成（每轮最多 1 次防死循环）
            if app in {"antigravity", "dsh"}:
                term_reason = str(payload.get("terminationReason") or "")
                already_retrying = (
                    bool(payload.get("continuationActive"))
                    or bool(payload.get("stop_hook_active"))
                    or bool((tstate or {}).get("retry_triggered"))
                )
                if (
                    ver_res.get("overall_status") in {"FAIL", "FAIL_AND_PENDING"}
                    and not already_retrying
                    and term_reason not in {"USER_CANCELED", "ERROR"}
                ):
                    if tstate is not None:
                        tstate["open"] = True
                        tstate["retry_triggered"] = True
                    # 更新基线为当前失败版本，确保二次生成必须真正修改文件
                    task.setdefault("turn_file_baseline", {})[session_key] = (
                        _snapshot_candidate_baseline(task, workspace)
                    )
                    if task.get("candidate_file"):
                        cand_name = Path(task["candidate_file"]).name
                        instruction = f"请先重新阅读原文文件「{cand_name}」，对照未通过原因修改并重新生成写回该文件。"
                    else:
                        cand_name = "当前回复"
                        instruction = "仅修正本轮回复，重新生成符合约束的答案。不要读写文件。"
                    retry_reason = f"核验未通过。{instruction}\n{ver_res['report_text']}"
                    _append_audit(
                        task,
                        "retry_requested",
                        app,
                        session_id,
                        effective_turn,
                        f"核验失败，触发二次重读原文并重新生成（{cand_name}）",
                    )
                    decision = "continue" if app == "antigravity" else "block"
                    return {
                        "decision": decision,
                        "reason": retry_reason,
                    }

            return {}

    return {}


# ---------- Setup 与管理命令 ----------


def setup_workspace_hooks(workspace: Path) -> Tuple[Path, Path, Path, Path]:
    """向指定新测试工作区生成 Codex、Antigravity 与 DeepSeek harness (dsh) 钩子配置，拒绝覆盖与符号链接逃逸。"""
    ws = workspace.resolve()
    ws.mkdir(parents=True, exist_ok=True)

    codex_dir = ws / ".codex"
    agents_dir = ws / ".agents"
    dsh_dir = ws / ".dsh"
    codex_file = codex_dir / "hooks.json"
    agents_file = agents_dir / "hooks.json"
    dsh_file = dsh_dir / "hooks.json"
    dsh_patch_file = dsh_dir / "cordis.patch.yml"

    for p in (codex_dir, codex_file, agents_dir, agents_file, dsh_dir, dsh_file, dsh_patch_file):
        if _has_symlink_escape(p, ws):
            raise ValueError(f"目标配置路径通过符号链接逃出工作区，已拒绝：{p}")

    existing = [p for p in (codex_file, agents_file, dsh_file, dsh_patch_file) if p.exists()]
    if existing:
        paths_str = ", ".join(str(p) for p in existing)
        raise FileExistsError(f"拒绝覆盖已有钩子配置：{paths_str}")

    python_bin = _quote_cmd_arg(str(Path(sys.executable).resolve()))
    bridge_script = _quote_cmd_arg(str(Path(__file__).resolve()))
    ws_quoted = _quote_cmd_arg(str(ws))

    def cmd(app: str, event: str) -> str:
        return f"{python_bin} {bridge_script} hook --app {app} --event {event} --workspace {ws_quoted}"

    codex_cfg = {
        "hooks": {
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": cmd("codex", "UserPromptSubmit")}]}],
            "Stop": [{"hooks": [{"type": "command", "command": cmd("codex", "Stop")}]}],
        }
    }
    # Antigravity App 工作区 .agents/hooks.json 官方结构：顶层为自定义名到事件映射，无内层 hooks
    agents_cfg = {
        "context-check": {
            "PreInvocation": [{"type": "command", "command": cmd("antigravity", "PreInvocation")}],
            "Stop": [{"type": "command", "command": cmd("antigravity", "Stop")}],
        }
    }
    # DeepSeek harness (dsh) 兼容桥接钩子（供 @deepseek-ai/dsh-hooks-codex 或 dsh-hooks-claude-code 挂载）
    dsh_cfg = {
        "hooks": {
            "UserPromptSubmit": [{"matcher": "", "hooks": [{"type": "command", "command": cmd("dsh", "UserPromptSubmit")}]}],
            "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": cmd("dsh", "Stop")}]}],
        }
    }
    dsh_patch_yml = (
        "# 供 DeepSeek Harness (dsh) 挂载 Context Check 双向钩子的配置片段\n"
        "- id: context-check-dsh-hooks\n"
        "  name: '@deepseek-ai/dsh-hooks-codex'\n"
        "  config:\n"
        "    configPath: './.dsh/hooks.json'\n"
        "    projectDir: '.'\n"
    )

    codex_dir.mkdir(parents=True, exist_ok=True)
    agents_dir.mkdir(parents=True, exist_ok=True)
    dsh_dir.mkdir(parents=True, exist_ok=True)
    codex_file.write_text(json.dumps(codex_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    agents_file.write_text(json.dumps(agents_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    dsh_file.write_text(json.dumps(dsh_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    dsh_patch_file.write_text(dsh_patch_yml, encoding="utf-8")
    _ensure_state_dir(ws)
    return codex_file, agents_file, dsh_file, dsh_patch_file


def format_redacted_status(workspace: Path, task_name: Optional[str] = None) -> str:
    state = _read_state_readonly(workspace)
    tasks = state.get("tasks", {})
    bindings = state.get("bindings", {})

    lines: List[str] = [f"工作区：{state.get('workspace', str(workspace.resolve()))}"]
    if not tasks:
        lines.append("当前无已绑定任务。")
        return "\n".join(lines)

    target_names = [task_name] if task_name else sorted(tasks.keys())
    for name in target_names:
        task = tasks.get(name)
        if not task:
            lines.append(f"未找到任务：{name}")
            continue
        bound_sessions = [
            f"{k.split(':', 1)[0]}:{_redact_id(k.split(':', 1)[1])}"
            for k, v in bindings.items()
            if v == name
        ]
        lines.append("")
        lines.append(f"=== 任务：{name} ===")
        lines.append(f"状态：{'已暂停' if task.get('paused') else '运行中'} | 允许共享应用：{', '.join(task.get('allowed_apps', [])) or '无'}")
        lines.append(f"已绑定会话：{', '.join(bound_sessions) or '无'}")
        lines.append(f"任务目标：{task['goal']['text'] if task.get('goal') else '（未指定）'}")
        lines.append(f"候选文件：{task.get('candidate_file') or '（未指定）'}")

        lines.append("当前规则：")
        if not task.get("rules"):
            lines.append("  （无）")
        else:
            for r in task["rules"]:
                flag = "启用" if r.get("enabled", True) else "未启用"
                lines.append(f"  - [{r['id']}｜{flag}] {r.get('raw_label', r['value'])}（来源：{r.get('origin', r.get('source_app'))}）")

        if task.get("revisions"):
            lines.append("更正记录：")
            for rev in task["revisions"]:
                lines.append(f"  - {rev['reason']}")

        unresolved = _unresolved_conflicts(task)
        if unresolved:
            lines.append("未解决冲突：")
            for c in unresolved:
                lines.append(f"  - [{c['id']}] {c['description']}")

        if task.get("pending_items"):
            lines.append(f"待核/参考项（共 {len(task['pending_items'])} 条）：")
            for p in task["pending_items"][-5:]:
                lines.append(f"  - {p['reason']}")

        lv = task.get("last_verification")
        if lv:
            lines.append(f"最近核验：{lv['overall_label']}（证据：{lv['evidence_source']}，轮次：{lv['turn_id']}）")
        else:
            lines.append("最近核验：（暂无）")

        if task.get("audit_log"):
            lines.append("脱敏审计日志（最近 5 条）：")
            for entry in task["audit_log"][-5:]:
                lines.append(
                    f"  - {entry['time']} [{entry['kind']}] {entry['app']}/{entry['session']} turn={entry['turn']} {entry['detail']}"
                )

    return "\n".join(lines)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Context Check 第一阶段本地双向共享桥接")
    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="向指定新测试工作区生成本地 .codex/hooks.json 与 .agents/hooks.json")
    p_setup.add_argument("--workspace", required=True, help="目标测试工作区路径")

    p_hook = sub.add_parser("hook", help="由原生 hook 调用（stdin JSON -> stdout JSON）")
    p_hook.add_argument("--app", required=True, choices=["codex", "antigravity", "dsh"])
    p_hook.add_argument("--event", required=True, choices=["UserPromptSubmit", "PreInvocation", "Stop"])
    p_hook.add_argument("--workspace", required=True)

    p_status = sub.add_parser("status", help="查看脱敏任务状态与审计日志")
    p_status.add_argument("--workspace", required=True)
    p_status.add_argument("--task", default=None)
    p_status.add_argument("--json", action="store_true", dest="as_json")

    p_preview = sub.add_parser("preview", help="预览即将分享给指定应用的可信摘要")
    p_preview.add_argument("--workspace", required=True)
    p_preview.add_argument("--task", required=True)
    p_preview.add_argument("--app", default="antigravity", choices=["codex", "antigravity", "dsh"])

    for name, help_text in [("pause", "暂停任务采集与共享"), ("resume", "恢复任务采集与共享")]:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--workspace", required=True)
        p.add_argument("--task", required=True)

    for name, help_text in [("allow-app", "允许向指定应用共享"), ("deny-app", "禁止向指定应用共享")]:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--workspace", required=True)
        p.add_argument("--task", required=True)
        p.add_argument("--app", required=True, choices=["codex", "antigravity", "dsh"])

    p_unbind = sub.add_parser("unbind", help="解绑指定会话")
    p_unbind.add_argument("--workspace", required=True)
    p_unbind.add_argument("--app", required=True, choices=["codex", "antigravity", "dsh"])
    p_unbind.add_argument("--session", required=True)

    p_undo = sub.add_parser("undo", help="撤销最近一次规则/目标增量变更")
    p_undo.add_argument("--workspace", required=True)
    p_undo.add_argument("--task", required=True)

    p_clear = sub.add_parser("clear", help="清空指定任务或整个工作区的本地共享记录")
    p_clear.add_argument("--workspace", required=True)
    p_clear.add_argument("--task", default=None)

    p_file = sub.add_parser("set-file", help="为任务指定待核验的只读输出文本文件")
    p_file.add_argument("--workspace", required=True)
    p_file.add_argument("--task", required=True)
    p_file.add_argument("--file", required=True)

    p_res = sub.add_parser("resolve-conflict", help="裁决冲突，仅保留指定规则 ID")
    p_res.add_argument("--workspace", required=True)
    p_res.add_argument("--task", required=True)
    p_res.add_argument("--keep", required=True)

    p_ver = sub.add_parser("verify", help="手动用 checker.py 核验指定候选文件")
    p_ver.add_argument("--workspace", required=True)
    p_ver.add_argument("--task", required=True)
    p_ver.add_argument("--file", default=None)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    workspace = Path(args.workspace).resolve()

    if args.command == "setup":
        try:
            codex_f, agents_f, dsh_f, dsh_patch_f = setup_workspace_hooks(workspace)
        except (FileExistsError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(
            "已生成钩子配置：\n"
            f"- {codex_f}\n"
            f"- {agents_f}\n"
            f"- {dsh_f}\n"
            f"- {dsh_patch_f}"
        )
        return 0

    if args.command == "hook":
        raw = sys.stdin.read().strip()
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            print("{}")
            return 0
        if args.app == "dsh" and not _BIND_PREFIX_RE.match(str(payload.get("prompt") or "")):
            state = _read_state_readonly(workspace)
            if f"dsh:{payload.get('session_id')}" not in state["bindings"]:
                print("{}")
                return 0
        out = handle_hook(args.app, args.event, workspace, payload)
        print(json.dumps(out, ensure_ascii=False))
        return 0

    if args.command == "status":
        if args.as_json:
            state = _read_state_readonly(workspace)
            if args.task:
                print(json.dumps(state.get("tasks", {}).get(args.task), ensure_ascii=False, indent=2))
            else:
                print(json.dumps(state, ensure_ascii=False, indent=2))
        else:
            print(format_redacted_status(workspace, args.task))
        return 0

    if args.command == "preview":
        state = _read_state_readonly(workspace)
        task = state.get("tasks", {}).get(args.task)
        if not task:
            print(f"未找到任务：{args.task}", file=sys.stderr)
            return 1
        text = build_trusted_injection(task, target_app=args.app)
        if not text:
            print(f"当前不会向 {args.app} 共享摘要（任务已暂停、未授权或无生效约束）。")
        else:
            print(text)
        return 0

    with _locked_state(workspace) as state:
        if args.command in {"pause", "resume"}:
            task = state["tasks"].get(args.task)
            if not task:
                print(f"未找到任务：{args.task}", file=sys.stderr)
                return 1
            task["paused"] = args.command == "pause"
            _append_audit(task, "control", "cli", "-", "-", f"paused={task['paused']}")
            print(f"任务「{args.task}」已{'暂停' if task['paused'] else '恢复'}。")
            return 0

        if args.command in {"allow-app", "deny-app"}:
            task = state["tasks"].get(args.task)
            if not task:
                print(f"未找到任务：{args.task}", file=sys.stderr)
                return 1
            allowed = set(task.get("allowed_apps", []))
            if args.command == "allow-app":
                allowed.add(args.app)
            else:
                allowed.discard(args.app)
            task["allowed_apps"] = sorted(allowed)
            _append_audit(task, "control", "cli", "-", "-", f"allowed_apps={task['allowed_apps']}")
            print(f"任务「{args.task}」当前允许共享应用：{', '.join(task['allowed_apps']) or '无'}")
            return 0

        if args.command == "unbind":
            key = f"{args.app}:{args.session}"
            removed = state["bindings"].pop(key, None)
            if removed and removed in state["tasks"]:
                _append_audit(state["tasks"][removed], "control", "cli", args.session, "-", "已解绑会话")
            print(f"已解绑：{key}" if removed else f"未找到绑定：{key}")
            return 0

        if args.command == "undo":
            task = state["tasks"].get(args.task)
            if not task:
                print(f"未找到任务：{args.task}", file=sys.stderr)
                return 1
            if not task.get("undo_stack"):
                print("没有可撤销的变更。")
                return 1
            snap = task["undo_stack"].pop()
            for k in ("goal", "rules", "revisions", "conflicts", "pending_items", "rule_seq"):
                task[k] = snap[k]
            task["last_verification"] = None
            task["state_version"] = int(task.get("state_version", 0)) + 1
            _append_audit(task, "control", "cli", "-", "-", "已撤销最近一次变更")
            print(f"已撤销任务「{args.task}」的最近一次变更。")
            return 0

        if args.command == "clear":
            if args.task:
                state["tasks"].pop(args.task, None)
                state["bindings"] = {k: v for k, v in state["bindings"].items() if v != args.task}
                print(f"已清空任务「{args.task}」。")
            else:
                state["tasks"] = {}
                state["bindings"] = {}
                print("已清空当前工作区所有本地共享记录。")
            return 0

        if args.command == "set-file":
            task = state["tasks"].get(args.task)
            if not task:
                print(f"未找到任务：{args.task}", file=sys.stderr)
                return 1
            file_path = Path(args.file)
            if not file_path.is_absolute():
                file_path = workspace / file_path
            if _has_symlink_escape(file_path, workspace):
                print(f"拒绝指向工作区外或含外部符号链接的候选路径：{file_path}", file=sys.stderr)
                return 1
            file_path = file_path.resolve()
            task["candidate_file"] = str(file_path)
            task["last_verified_file_sig"] = None
            task["last_verification"] = None
            _append_audit(task, "control", "cli", "-", "-", f"指定候选文件：{file_path.name}")
            print(f"已为任务「{args.task}」指定候选文件：{file_path}")
            return 0

        if args.command == "resolve-conflict":
            task = state["tasks"].get(args.task)
            if not task:
                print(f"未找到任务：{args.task}", file=sys.stderr)
                return 1
            target_conflict = None
            for c in task.get("conflicts", []):
                if args.keep in c["rule_ids"]:
                    target_conflict = c
                    break
            if not target_conflict:
                print(f"未找到包含规则 {args.keep} 的冲突。", file=sys.stderr)
                return 1
            _push_undo_snapshot(task)
            for r in task["rules"]:
                if r["id"] in target_conflict["rule_ids"]:
                    r["enabled"] = r["id"] == args.keep
            _sync_conflicts_on_task(task)
            task["last_verification"] = None
            _append_audit(task, "control", "cli", "-", "-", f"裁决冲突保留 {args.keep}")
            print(f"已裁决冲突，仅保留规则 {args.keep}。")
            return 0

        if args.command == "verify":
            task = state["tasks"].get(args.task)
            if not task:
                print(f"未找到任务：{args.task}", file=sys.stderr)
                return 1
            if args.file:
                file_path = Path(args.file)
                if not file_path.is_absolute():
                    file_path = workspace / file_path
                if _has_symlink_escape(file_path, workspace):
                    print(f"拒绝指向工作区外或含外部符号链接的候选路径：{file_path}", file=sys.stderr)
                    return 1
                file_path = file_path.resolve()
                task["candidate_file"] = str(file_path)
            res = _verify_task_with_evidence(
                task, workspace, "cli", "-", "manual", manual_mode=True
            )
            print(res["report_text"])
            return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
