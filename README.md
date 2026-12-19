# AI Context Guard (Context Check)

English | [简体中文](README.zh-CN.md)

A **zero-dependency, local-first AI context enhancement, constraint checker, and cross-tool sync plugin** for **Antigravity**, **Codex**, and **DeepSeek Harness (`dsh`)**.

Extract structured task goals and hard constraints from your conversations, sync only trusted active rules across AI tools without leaking raw chat logs, verify candidate outputs deterministically, and automatically prompt the model to re-read and rewrite on failure.

Built exclusively with the **Python 3 standard library** (including Tkinter) and **Node.js built-in modules** — no `pip install`, no `npm install`, no API keys, and no network access required.

## Project Structure

- `install.py`, `一键安装.command` (macOS), `一键安装.bat` (Windows): Double-click GUI installer & uninstaller for Antigravity and DeepSeek Harness toggleable plugins
- `main.py`: Lightweight Tkinter desktop prototype (launch directly in PyCharm or terminal)
- `checker.py`: Standalone parsing, rule extraction, conflict detection, session invalidation, and verification engine
- `bridge.py`: Native lifecycle hook bridge for Antigravity (`PreInvocation`/`Stop`), Codex (`UserPromptSubmit`/`Stop`), and DeepSeek Harness (`dsh`)
- `dsh-plugin/`: Zero-dependency DeepSeek Harness Cordis bundle plugin (`package.json`, `index.mjs`, `cordis.patch.yml`, `test_plugin.mjs`)
- `test_checker.py`, `test_bridge.py`, `test_install.py`: Unit & regression tests (`unittest`)
- `BRIEF.md`, `插件接入方案.md`: Original design & architecture specifications

## Quick Start & One-Click Install

### 0. Download

- **Option A (Easiest — Releases)**: Download `context-check.zip` from [Latest Release](https://github.com/xxxxyhh/ai-context-guard/releases/latest), then unzip it.
- **Option B (Download ZIP)**: Click the green **`<> Code`** button at the top of this page → **`Download ZIP`**, then unzip it.
- **Option C (Git Clone)**:
  ```bash
  git clone https://github.com/xxxxyhh/ai-context-guard.git
  cd ai-context-guard
  ```

### 1. One-Click Plugin Installer (Recommended)

- **macOS**: Double-click `一键安装.command`
- **Windows**: Double-click `一键安装.bat` (automatically tries `py -3`, falls back to `python`)
- **Linux / Terminal**:
  ```bash
  python3 install.py
  ```

Select your target project folder and click **Install** to automatically set up toggleable plugins for Antigravity (`~/.gemini/config/plugins/context-check`) and DeepSeek Harness (`~/.dsh/profiles/desktop`, with automatic `.bak` backup). Restart the target app to enable, disable, or uninstall the plugin directly from its plugin manager.

### 2. Launch the Desktop Verification Prototype

```bash
python3 main.py
```

### Quick Demo Walkthrough

1. Click **Load Demo** (`Command/Ctrl + 1`) to load a sample dialogue:
   - Goal: `写一条开放日通知` (line 1 — recognized as the goal, not a blocking manual check)
   - Active constraints: must include `东门`, must not include `手机号`, max `20` chars (explicitly revised from `80`; assistant suggestions `二维码` and `120` never take effect)
2. Click **Confirm Constraints** (`Command/Ctrl + 3`) to generate a short, copyable/exportable task handoff (separate from verification reports).
3. Test the built-in failing (`Command/Ctrl + 5`) and passing (`Command/Ctrl + 4`) candidates, or pick a local UTF-8 file (read-only) with optional auto-recheck on file changes.
4. Click **Export Task Handoff** or **Export Verification Report** to save clean UTF-8 `.md` / `.txt` files, or click **Send to GPT** (`一键导入 GPT`) to open ChatGPT in your default browser with the confirmed constraints pre-filled (also copied to clipboard as a fallback).

### Keyboard Shortcuts (No Conflict with Copy/Paste)

Use `Command` on macOS and `Ctrl` on Windows/Linux:
- `Command/Ctrl + 1`: Load demo dialogue
- `Command/Ctrl + 2`: Extract summary draft
- `Command/Ctrl + 3`: Confirm constraints & generate handoff
- `Command/Ctrl + 4`: Fill passing demo candidate
- `Command/Ctrl + 5`: Fill failing demo candidate

## Cross-AI Bridge (`bridge.py`)

Persists minimal structured state locally in `<workspace>/.context-check/` (with automatic `.gitignore` and cross-platform `fcntl`/`msvcrt` file locking).

### 1. Generate Workspace Hook Configs

```bash
python3 bridge.py setup --workspace /path/to/test-workspace
```

Generates workspace-scoped hooks with absolute paths (refuses to overwrite existing configs and blocks symlink escapes):
- `.codex/hooks.json` (Codex native `UserPromptSubmit` / `Stop`)
- `.agents/hooks.json` (Antigravity official flat `PreInvocation` / `Stop` format)
- `.dsh/hooks.json` and `.dsh/cordis.patch.yml` (DeepSeek Harness compatibility bridge)

### 2. Bind a Session & Sync Incrementally

- Prefix the first message in any Codex, Antigravity, or `dsh` session with:
  ```text
  【接续 TaskName】 Your prompt here...
  ```
  (Task names allow 1–32 alphanumeric, Chinese, `_`, or `-` characters.)
- Once bound, subsequent normal messages sync incrementally. Unbound sessions are never collected or shared.
- Only explicit goals and structured mechanical constraints (must-include, must-not-include, max-length, explicit revisions) are synced. Assistant suggestions, unknown semantics, raw chat history, historical superseded numbers, and suspected sensitive data (phone numbers, emails, API keys) are never auto-injected.

### 3. Common Management Commands

```bash
# View redacted task status & audit log
python3 bridge.py status --workspace /path/to/workspace --task TaskName

# Preview exact trusted context to be injected
python3 bridge.py preview --workspace /path/to/workspace --task TaskName --app antigravity

# Designate a read-only output file to verify (rejects paths outside workspace)
python3 bridge.py set-file --workspace /path/to/workspace --task TaskName --file notice.txt

# Manually verify an existing candidate file
python3 bridge.py verify --workspace /path/to/workspace --task TaskName

# Pause/resume or allow/deny specific apps
python3 bridge.py pause --workspace /path/to/workspace --task TaskName
python3 bridge.py resume --workspace /path/to/workspace --task TaskName
python3 bridge.py deny-app --workspace /path/to/workspace --task TaskName --app antigravity
python3 bridge.py allow-app --workspace /path/to/workspace --task TaskName --app antigravity

# Resolve conflicts, unbind, undo, or clear state
python3 bridge.py resolve-conflict --workspace /path/to/workspace --task TaskName --keep R1
python3 bridge.py unbind --workspace /path/to/workspace --app codex --session <session_id>
python3 bridge.py undo --workspace /path/to/workspace --task TaskName
python3 bridge.py clear --workspace /path/to/workspace --task TaskName
```

### 4. Verification Guarantees & Safety Boundaries

- **Turn Pairing**: Antigravity tracks turns via `invocationNum == 0`, `initialNumSteps`, and `Stop` cycles (preventing duplicate injection across tool-call sub-invocations and ignoring self-injected text). Codex pairs opaque UUID `turn_id`s strictly against the latest submitted turn.
- **Baseline & Stale File Guard**: Each new turn snapshots the candidate file baseline and clears prior verdicts. If the file was not updated during the turn (`STALE_CANDIDATE`) or no output evidence exists (`NO_EVIDENCE`), verification never reports pass.
- **Auto-Retry on Failure**: When output verification fails, Antigravity (`decision: "continue"`) and DeepSeek Harness (`decision: "block"` + `steer`) automatically instruct the model to re-read the original file and regenerate — capped at 1 automatic retry per turn via `continuationActive` / `stop_hook_active`.
- **Disabled Rules Transparency**: Unchecked rules are listed separately under "Disabled This Round" in reports, never counted as passed, and overall success states "Enabled Conditions Passed" rather than implying all user intent is satisfied.
- **Strict Path & Data Isolation**: Missing or out-of-workspace `cwd` payloads are rejected; symlink escapes are blocked for config, state, and candidate paths; imported text is treated purely as data and never executed.

## Running Tests

```bash
# Python core, bridge, and installer unit tests (32 tests)
python3 -m unittest -v

# DeepSeek Harness Cordis plugin end-to-end test (Node.js built-ins only)
node --test dsh-plugin/test_plugin.mjs
```

## Current Limitations

- Rule extraction uses explainable deterministic patterns rather than an LLM; arbitrary natural-language requirements are kept as pending manual items instead of being silently dropped.
- Must-include / must-not-include checks use literal substring matching; length counts non-whitespace Unicode code points (including punctuation).
- Plain text / Markdown (UTF-8) read-only support only; no local LLM inference, DOCX layout comparison, or global chat scraping.
