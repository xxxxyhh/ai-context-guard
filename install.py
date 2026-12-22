"""Context Check 一键安装与卸载向导（仅使用 Python 3 标准库 + Tkinter）。

使用方式：
- macOS：直接双击同目录的「一键安装.command」
- 命令行 / PyCharm：运行 `python3 install.py`
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import List, Optional, Tuple

from bridge import _quote_cmd_arg, setup_workspace_hooks


PROJECT_DIR = Path(__file__).resolve().parent
BRIDGE_PATH = PROJECT_DIR / "bridge.py"
DSH_PLUGIN_DIR = PROJECT_DIR / "dsh-plugin"


def install_antigravity_plugin(
    workspace: Path, home_dir: Optional[Path] = None, python_bin: Optional[str] = None
) -> Path:
    """将 Context Check 安装为 Antigravity 全局可开关插件（~/.gemini/config/plugins/context-check）。"""
    home = (home_dir or Path.home()).resolve()
    ws = workspace.resolve()
    py = _quote_cmd_arg(str(Path(python_bin or sys.executable).resolve()))
    br = _quote_cmd_arg(str(BRIDGE_PATH.resolve()))
    wsq = _quote_cmd_arg(str(ws))

    plugin_dir = home / ".gemini" / "config" / "plugins" / "context-check"
    plugin_dir.mkdir(parents=True, exist_ok=True)

    plugin_json = {
        "name": "context-check",
        "displayName": "Context Check",
        "version": "0.1.0",
        "description": "跨 AI 工具的任务约束同步与核验插件：自动提取明确约束、按任务注入现行可信规则，并在回复结束时核验指定输出文件（失败时触发重读原文并重写）。",
        "suggestedPrompts": [
            "【接续 南馆通知】 写通知，必须包含「南馆」，不得包含「姓名」，最多 12 字。",
            "【接续 南馆通知】 请按当前生效约束改写 notice.txt。",
            "查看当前项目里所有已绑定任务的约束和最近核验状态。",
        ],
    }
    hooks_json = {
        "context-check": {
            "PreInvocation": [
                {
                    "type": "command",
                    "command": f"{py} {br} hook --app antigravity --event PreInvocation --workspace {wsq}",
                }
            ],
            "Stop": [
                {
                    "type": "command",
                    "command": f"{py} {br} hook --app antigravity --event Stop --workspace {wsq}",
                }
            ],
        }
    }
    readme = (
        "# Context Check（Antigravity 可开关插件）\n\n"
        "在 Antigravity 插件列表里可随时一键开启、关闭或卸载。\n"
        f"当前绑定工作区：`{ws}`\n"
    )

    (plugin_dir / "plugin.json").write_text(
        json.dumps(plugin_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (plugin_dir / "hooks.json").write_text(
        json.dumps(hooks_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (plugin_dir / "README.md").write_text(readme, encoding="utf-8")
    return plugin_dir


def uninstall_antigravity_plugin(home_dir: Optional[Path] = None) -> bool:
    home = (home_dir or Path.home()).resolve()
    plugin_dir = home / ".gemini" / "config" / "plugins" / "context-check"
    if plugin_dir.exists():
        shutil.rmtree(plugin_dir)
        return True
    return False


def install_dsh_desktop_plugin(home_dir: Optional[Path] = None) -> Tuple[bool, str]:
    """将 dsh-plugin 注册到 DeepSeek Harness.app 的 desktop profile（自动备份原 package.json）。"""
    home = (home_dir or Path.home()).resolve()
    desktop_dir = home / ".dsh" / "profiles" / "desktop"
    pkg_path = desktop_dir / "package.json"
    if not pkg_path.exists():
        return False, f"未检测到 DeepSeek Harness desktop 配置（{pkg_path}），已跳过。"

    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    if "dsh-ai-context-guard" in pkg.get("dependencies", {}):
        return False, "已通过 DSH 安装 dsh-ai-context-guard，跳过旧版本地链接，避免重复加载。"
    bak_path = desktop_dir / "package.json.bak"
    if not bak_path.exists():
        shutil.copy2(pkg_path, bak_path)

    node_modules = desktop_dir / "node_modules"
    node_modules.mkdir(parents=True, exist_ok=True)
    link_path = node_modules / "context-check-dsh"
    if link_path.is_symlink() or link_path.exists():
        if link_path.is_symlink() or link_path.is_file():
            link_path.unlink()
        else:
            shutil.rmtree(link_path)
    try:
        link_path.symlink_to(DSH_PLUGIN_DIR.resolve(), target_is_directory=True)
    except OSError:
        # Windows 未开启开发者模式/管理员权限时无符号链接权限，自动降级为目录复制
        shutil.copytree(DSH_PLUGIN_DIR.resolve(), link_path)
        for module in ("bridge.py", "checker.py"):
            shutil.copy2(PROJECT_DIR / module, link_path / module)

    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    pkg.setdefault("dependencies", {})["context-check-dsh"] = f"link:{DSH_PLUGIN_DIR.resolve()}"
    bundles = pkg.setdefault("dsh", {}).setdefault("profile", {}).setdefault("bundles", [])
    if "context-check-dsh" not in bundles:
        bundles.append("context-check-dsh")
    pkg_path.write_text(json.dumps(pkg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True, f"已安装到 DeepSeek Harness desktop（{pkg_path}）。"


def uninstall_dsh_desktop_plugin(home_dir: Optional[Path] = None) -> Tuple[bool, str]:
    """从 DeepSeek Harness desktop profile 安全移除 context-check-dsh（不影响其他插件）。"""
    home = (home_dir or Path.home()).resolve()
    desktop_dir = home / ".dsh" / "profiles" / "desktop"
    pkg_path = desktop_dir / "package.json"
    link_path = desktop_dir / "node_modules" / "context-check-dsh"

    changed = False
    if link_path.is_symlink() or link_path.exists():
        if link_path.is_symlink() or link_path.is_file():
            link_path.unlink()
        else:
            shutil.rmtree(link_path)
        changed = True

    if pkg_path.exists():
        pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
        deps = pkg.get("dependencies")
        if isinstance(deps, dict) and "context-check-dsh" in deps:
            deps.pop("context-check-dsh", None)
            changed = True
        bundles = pkg.get("dsh", {}).get("profile", {}).get("bundles")
        if isinstance(bundles, list) and "context-check-dsh" in bundles:
            pkg["dsh"]["profile"]["bundles"] = [b for b in bundles if b != "context-check-dsh"]
            changed = True
        if changed:
            pkg_path.write_text(json.dumps(pkg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return changed, "已从 DeepSeek Harness desktop 卸载 context-check-dsh。" if changed else "DeepSeek Harness 中未安装该插件。"


class InstallerApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Context Check — 一键安装与卸载")
        self.root.geometry("620x400")
        self.root.resizable(False, False)

        self.workspace_var = tk.StringVar(value=str(PROJECT_DIR))
        self.opt_agy = tk.BooleanVar(value=True)
        self.opt_dsh = tk.BooleanVar(value=False)
        self.opt_ws_hooks = tk.BooleanVar(value=False)

        self._build_ui()

    def _build_ui(self) -> None:
        frame = ttk.Frame(self.root, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            frame,
            text="Context Check 一键安装向导",
            font=("TkDefaultFont", 15, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            frame,
            text="选择需要同步规矩的项目目录，勾选要接入的 AI 软件，点一下即可完成安装（随时可一键卸载）。",
            wraplength=570,
        ).pack(anchor="w", pady=(4, 12))

        ws_row = ttk.Frame(frame)
        ws_row.pack(fill=tk.X, pady=(0, 12))
        ttk.Label(ws_row, text="目标项目目录：").pack(side=tk.LEFT)
        ttk.Entry(ws_row, textvariable=self.workspace_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 6)
        )
        ttk.Button(ws_row, text="选择目录", command=self.on_pick_workspace).pack(side=tk.LEFT)

        opt_box = ttk.LabelFrame(frame, text="选择要安装/卸载的组件", padding=10)
        opt_box.pack(fill=tk.X, pady=(0, 12))

        ttk.Checkbutton(
            opt_box,
            text="Antigravity 可开关插件（写入 ~/.gemini/config/plugins/context-check）",
            variable=self.opt_agy,
        ).pack(anchor="w", pady=2)
        ttk.Checkbutton(
            opt_box,
            text="DSH 旧版本地链接（已安装 dsh-ai-context-guard 时无需勾选）",
            variable=self.opt_dsh,
        ).pack(anchor="w", pady=2)
        ttk.Checkbutton(
            opt_box,
            text="同时在目标项目目录生成工作区级钩子（.codex / .agents / .dsh，不覆盖已有配置）",
            variable=self.opt_ws_hooks,
        ).pack(anchor="w", pady=2)

        btn_row = ttk.Frame(frame)
        btn_row.pack(fill=tk.X, pady=(0, 10))
        ttk.Button(btn_row, text="一键安装", command=self.on_install).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btn_row, text="一键卸载插件", command=self.on_uninstall).pack(
            side=tk.LEFT, padx=(0, 8)
        )
        ttk.Button(btn_row, text="关闭", command=self.root.destroy).pack(side=tk.RIGHT)

        self.log_text = tk.Text(frame, height=7, wrap=tk.WORD, state=tk.DISABLED)
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _log(self, lines: List[str]) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.insert("1.0", "\n".join(lines))
        self.log_text.configure(state=tk.DISABLED)

    def on_pick_workspace(self) -> None:
        picked = filedialog.askdirectory(
            title="选择要接入 Context Check 的项目目录", initialdir=self.workspace_var.get()
        )
        if picked:
            self.workspace_var.set(picked)

    def on_install(self) -> None:
        ws = Path(self.workspace_var.get().strip()).expanduser().resolve()
        if not ws.exists() or not ws.is_dir():
            messagebox.showwarning("目录无效", "请选择一个已存在的项目目录。")
            return

        logs: List[str] = []
        if self.opt_agy.get():
            try:
                p = install_antigravity_plugin(ws)
                logs.append(f"[成功] Antigravity 插件已安装：{p}")
            except Exception as exc:
                logs.append(f"[失败] Antigravity 插件安装出错：{exc}")

        if self.opt_dsh.get():
            try:
                ok, msg = install_dsh_desktop_plugin()
                logs.append(f"[{'成功' if ok else '跳过'}] {msg}")
            except Exception as exc:
                logs.append(f"[失败] DeepSeek Harness 插件安装出错：{exc}")

        if self.opt_ws_hooks.get():
            try:
                setup_workspace_hooks(ws)
                logs.append(f"[成功] 已在目标目录生成工作区钩子：{ws}")
            except Exception as exc:
                logs.append(f"[提示] 工作区钩子未生成：{exc}")

        if not logs:
            logs.append("未勾选任何安装项。")
        else:
            logs.append("")
            logs.append("完成！重启 Antigravity / DeepSeek Harness.app 后即可在插件列表里随时开关。")
        self._log(logs)

    def on_uninstall(self) -> None:
        logs: List[str] = []
        if self.opt_agy.get():
            removed = uninstall_antigravity_plugin()
            logs.append(
                "[成功] 已卸载 Antigravity 插件。" if removed else "[跳过] 未检测到已安装的 Antigravity 插件。"
            )
        if self.opt_dsh.get():
            ok, msg = uninstall_dsh_desktop_plugin()
            logs.append(f"[{'成功' if ok else '跳过'}] {msg}")
        if not logs:
            logs.append("请先勾选需要卸载的插件。")
        else:
            logs.append("")
            logs.append("卸载完成，重启对应软件后生效。")
        self._log(logs)


def main() -> None:
    root = tk.Tk()
    InstallerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
