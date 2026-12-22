# AI Context Guard（Context Check 试验版）

[English](README.md) | 简体中文

AI Context Guard 在同一工作目录内同步你明确绑定的任务。它能记住必含词、禁用词、字数上限和后续更正，核对回复或你指定的候选文件。

## DeepSeek Harness 快速安装

插件通过 GitHub 分发，未发布到 npm。在 DSH 的插件管理器选择添加插件，粘贴下面的 GitHub 地址，确认安装并按提示重启。若已安装旧版 `context-check-dsh`，请先停用旧版，以免重复处理。

```text
github:xxxxyhh/ai-context-guard
```

也可用官方命令行安装到桌面配置。使用命令行对话时，把 `desktop` 换成对应的 `headless` 或 `tui`。

```sh
dsh plugin --profile desktop add github:xxxxyhh/ai-context-guard
```

1. 打开一个测试目录，发送「【接续 展会】写一则通知，必须包含「南厅」，最多 18 字。」
2. 在同一会话发送「改为最多 9 字。」
3. 在同一目录新开会话，发送「【接续 展会】按上次要求再写一条。」检查回复中是否有“南厅”，长度是否在 9 字以内。

只用 DSH 时不需要下载源码。插件通过 DSH 自带或系统的 Python 3 运行，找不到解释器时可将 `CONTEXT_CHECK_PYTHON` 设为 Python 3 的绝对路径。若无反应，先核对安装的配置、工作目录和任务名。使用 DSH 0.2.1-rc.2 的 `agent/pre-step` 和 `agent/turn-stopping` 事件。一次核验失败最多触发一次追加请求，可能消耗模型额度。未指定文件时只要求重写回答。

任务信息保存在工作目录的 `.context-check/state.json`，未加密。注入的摘要会进入 DSH 会话并发送给所选模型。仅在可信工作区使用，不要填入秘密。卸载可在插件管理器操作，也可运行 `dsh plugin --profile desktop remove dsh-ai-context-guard`。卸载保留任务文件。

## 源码版与其他客户端

下文介绍完整 GitHub 项目，包含桌面核验工具、Codex 和 Antigravity 的接入方式。

## 文件结构

- `main.py`：Tkinter 中文桌面界面入口（PyCharm 打开目录后可直接运行）
- `install.py`、`一键安装.command`（macOS）、`一键安装.bat`（Windows）：双击即可打开的图形化一键安装/卸载向导（自动安装 Antigravity 与 DeepSeek Harness 可开关插件）
- `checker.py`：独立于界面的解析、摘要提取、会话状态与逐项核验逻辑
- `bridge.py`：第一阶段 Antigravity / Codex / DeepSeek harness (`dsh`) 原生钩子三端双向共享桥接（仅当前指定工作区、无网络）
- `dsh-plugin/`：零外部依赖的 DeepSeek harness Cordis 插件包（`package.json`、`index.mjs`、`cordis.patch.yml`、`test_plugin.mjs`）
- `test_checker.py`：核心检查逻辑 `unittest` 单元测试与回归测试
- `test_bridge.py`：双向共享桥接、官方 hook 协议、安全校验与 6 个方案场景测试
- `BRIEF.md`、`插件接入方案.md`：原始设计与方案说明（未改动）

## 启动与一键安装

### 0. 下载方式
- **方式 A（网页直接下源码）**：点击页面上方绿色 **`<> Code`** 按钮 → **`Download ZIP`**，下载后解压。
- **方式 B（Git 克隆）**：
  ```bash
  git clone https://github.com/xxxxyhh/ai-context-guard.git
  cd ai-context-guard
  ```

### 1. 源码版安装向导
- **macOS**：直接双击目录里的 **`一键安装.command`**
- **Windows**：直接双击目录里的 **`一键安装.bat`**（自动优先调用 `py -3`，无需手动配路径）
- **Linux / 命令行**：运行 `python3 install.py`

选择目标项目目录，勾选需要的客户端，点击「一键安装」。DSH 的旧版本地链接默认关闭。

### 2. 启动桌面核验原型

在仓库根目录下直接运行：

```bash
python3 main.py
```

或在 PyCharm 中打开本目录后直接运行 `main.py`（无需任何命令行参数或环境变量）。

## 快速演示步骤

1. 点击顶部 **载入演示样例**，左侧会自动填入虚构的开放日通知对话并提取摘要草稿：
   - 任务目标：`写一条开放日通知`（第 1 行，不会导致示例长期停留在待核状态）
   - 当前约束：`必须包含「东门」`、`不得包含「手机号」`、`最多 20 字`
   - 更正记录：保留 `最多 80 字 -> 最多 20 字` 的依据
   - 不确定项：保留助手建议（`二维码` 与 `120 字` 从未生效）
2. 点击 **确认当前约束并生成任务说明**，可点 **复制任务说明**、**导出任务说明**（保存为 UTF-8 `.md`/`.txt`），或直接点 **一键导入 GPT**（自动用默认浏览器打开 ChatGPT 并把已确认约束预填进输入框，同时复制到剪贴板兜底；任务说明与核验报告分开展示，核验报告也支持一键复制和导出）。
3. 在右侧候选结果区：
   - 点击 **填入示例反例**（`开放日请从西门入场，留下手机号。`）并核验：报告缺 `东门`、命中禁词 `手机号` 及位置，且不要求 `二维码`。
   - 点击 **填入示例正例**（`开放日请从东门入场。`）并核验：显示 **已启用条件通过（通过 3 项，本轮未启用 0 项）**。
   - 若确认前取消勾选了部分规则，报告末尾会单列 **本轮未启用**（附原句与行号），不计入通过数，也不会与“待人工判断”混淆。
4. 如需自动复查本地文件，可先点 **选择候选文件**（只读 UTF-8），再勾选 **监控所选候选文件变更并自动复查**（退出应用即停止，读失败时清空旧候选与旧结论，绝不写回源文件）。

## 防误确认与界面说明

- **状态同步保护**：修改对话文本后必须重新点击 **提取摘要草稿** 才能确认；修改任务目标后必须点击 **更新目标** 并重新确认后才能复制任务说明，避免沿用旧规则或旧目标。
- **冲突与语义审慎**：存在冲突时展示双方原句与行号由用户抉择；语义条件默认待核，未确认前不可复制任务说明；整体成功表述为“已启用条件通过（通过 X 项，本轮未启用 Y 项）”，不暗示全部用户原意均已满足。
- **深色模式适配**：只读文本区与状态标签均跟随系统配色（仅顶部状态条与冲突提示条使用显式配对的前景/背景色），兼容 macOS 浅色与深色模式。

## 快捷键（不与复制粘贴冲突）

macOS 使用 `Command`，Windows / Linux 使用 `Ctrl`：

- `Command/Ctrl + 1`：载入演示样例
- `Command/Ctrl + 2`：提取摘要草稿
- `Command/Ctrl + 3`：确认当前约束并生成任务说明
- `Command/Ctrl + 4`：填入示例正例
- `Command/Ctrl + 5`：填入示例反例

## 第一阶段双向共享桥接（`bridge.py`）

仅使用 Python 3 标准库与本地文件锁持久化，数据保存在 `<工作区>/.context-check/`（自动写入 `.gitignore` 防止入库）。建议先在独立的测试工作区试用，确认顺手后再接入正式项目。

### 1. 生成新测试工作区钩子配置

```bash
python3 bridge.py setup --workspace /path/to/new-test-workspace
```

会以绝对路径生成：
- `.codex/hooks.json`（Codex 原生 `UserPromptSubmit` / `Stop`）
- `.agents/hooks.json`（Antigravity 官方工作区结构：顶层 `context-check` 映射 `PreInvocation` / `Stop`，无内层 `hooks`）
- `.dsh/hooks.json` 与 `.dsh/cordis.patch.yml`（DeepSeek harness 兼容桥接配置，供 `@deepseek-ai/dsh-hooks-codex` 挂载）

若目标配置已存在，或 `.codex` / `.agents` / `.dsh` / `.context-check` 通过符号链接逃出工作区，`setup` 会拒绝写入。

### 2. 绑定任务与日常使用

- 在 Codex、Antigravity 或 DSH 的任意新会话首句加上显式前缀：`【接续 任务名】`（任务名限 1–32 位中英文、数字、`_`、`-`）。
- 一次绑定后，后续普通消息自动增量同步；未绑定会话不采集、不分享。
- 仅提取显式目标（`目标：...` 或明确写作目标）和结构化规则（必含/禁含/字数上限及显式修订）；助手建议、未知语义和疑似敏感内容（手机号、邮箱、密钥等）不会自动写入规则或跨应用注入。
- 跨应用注入仅包含现行生效的可信结构化约束，不带历史被替代数字、不带原始聊天记录。

### 3. 常用检查与控制命令

```bash
# 查看脱敏状态与审计日志
python3 bridge.py status --workspace /path/to/new-test-workspace --task 南馆通知

# 预览即将共享给指定应用的可信摘要
python3 bridge.py preview --workspace /path/to/new-test-workspace --task 南馆通知 --app antigravity

# 指定只读候选输出文件（拒绝指向工作区外或经符号链接逃逸）
python3 bridge.py set-file --workspace /path/to/new-test-workspace --task 南馆通知 --file notice.txt

# 手动核验已有候选文件（不受 Stop 未更新基线拦截）
python3 bridge.py verify --workspace /path/to/new-test-workspace --task 南馆通知

# 暂停/恢复、禁用/允许某个应用（禁用后拒绝写入与分享）
python3 bridge.py pause --workspace /path/to/new-test-workspace --task 南馆通知
python3 bridge.py resume --workspace /path/to/new-test-workspace --task 南馆通知
python3 bridge.py deny-app --workspace /path/to/new-test-workspace --task 南馆通知 --app antigravity
python3 bridge.py allow-app --workspace /path/to/new-test-workspace --task 南馆通知 --app antigravity

# 裁决冲突、解绑、撤销与清空
python3 bridge.py resolve-conflict --workspace /path/to/new-test-workspace --task 南馆通知 --keep R1
python3 bridge.py unbind --workspace /path/to/new-test-workspace --app codex --session <session_id>
python3 bridge.py undo --workspace /path/to/new-test-workspace --task 南馆通知
python3 bridge.py clear --workspace /path/to/new-test-workspace --task 南馆通知
```

### 4. 轮次配对与核验边界

- **Antigravity 轮次周期**：`invocationNum` 每轮可能重置为 0，桥接结合 `initialNumSteps` 与 `Stop` 周期判定新轮次，同轮重复模型调用不重提、不重注，并忽略自身注入的文本。
- **Codex 轮次配对**：`turn_id` 视为不透明 UUID，仅按会话最近收到的提交 ID 配对 `Stop`；重复转发去重，未知或迟到的 `Stop` 不得覆盖当前轮次或其他会话结果。
- **基线与过期保护**：每轮首次提交会记录指定候选文件的基线签名并清空旧轮次结论；`Stop` 时若文件相对本轮基线未更新，或未取得回复正文，必须返回未知（`STALE_CANDIDATE` / `NO_EVIDENCE`），绝不假设通过。
- **失败强制重读并二次生成**：Antigravity（返回 `decision: "continue"`）与 DeepSeek harness（返回 `decision: "block"`）在输出文件核验失败时，会自动要求模型先重读原文并重新生成写回；通过 `continuationActive` / `stop_hook_active` 与轮次状态限制每轮最多自动返工 1 次，防止死循环。
- **路径与 `cwd` 校验**：缺少 `cwd` / `workspacePaths` 或不在指定工作区内的 hook 事件一律拒收；状态目录、配置文件与候选文件均检查符号链接逃逸。

## 运行测试

```bash
# Python 核心与三端桥接单测
python3 -m unittest -v

# DeepSeek harness Cordis 插件端到端测试（仅用 Node.js 内置模块，无需 npm install）
node --test dsh-plugin/test_plugin.mjs
```

### 可开关插件安装方式（Antigravity / DeepSeek harness）

- **Antigravity**：在 `~/.gemini/config/plugins/context-check/` 放入 `plugin.json` 与 `hooks.json`（内容由 `bridge.py setup` 生成的 `.agents/hooks.json` 复用），重启后即可在插件列表里随时一键开启、关闭或卸载。
- DSH 用户请优先使用本页开头的 GitHub 安装方式。旧版本地链接仅用于开发。

## 现有限制与边界

- **提取规则范围**：当前采用可解释的规则式提取，覆盖“必须包含”“不得包含”“最多 N 字”“改为最多 N 字”等常见句式及单行多从句；无法机械解析的用户要求（如“语气自然”）会保留为语义项交由人工判断，不承诺任意自然语言都能精确解析。
- **匹配与计数口径**：必含/禁含为严格字面匹配；字数为去除所有空白字符后的 Unicode 码点数（含标点）。
- **数据安全边界**：对话与候选文本仅作为纯数据处理，不执行指令、不访问链接、不按文本内路径读取文件；文件读取均为只读操作，不会修改原始文件字节。
- **暂未包含**：本地模型推理、DOCX 内容/版面比较、全局聊天监控、网络代理或自动改写。
