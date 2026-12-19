/**
 * Context Check — DeepSeek Harness (dsh) Cordis 插件（零外部依赖，ESM）。
 *
 * 将 dsh 的 Cordis 生命周期事件（agent/pre-step、turn/end）桥接到本机 ../bridge.py，
 * 与 Antigravity / Codex 共用同一份 <workspace>/.context-check/state.json。
 *
 * 本地挂载方式（无需发布 npm）：见同目录 cordis.patch.yml。
 */

import { spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const name = 'context-check-dsh';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_BRIDGE_PATH = path.resolve(__dirname, '..', 'bridge.py');

/**
 * 调用本机 bridge.py（仅 stdin/stdout JSON，绝不联网、绝不执行用户输入）。
 */
export function invokeBridge({ pythonBin, bridgePath, workspace, event, payload, timeoutMs = 10000 }) {
  const args = [
    bridgePath,
    'hook',
    '--app',
    'dsh',
    '--event',
    event,
    '--workspace',
    workspace,
  ];
  const proc = spawnSync(pythonBin, args, {
    input: JSON.stringify(payload),
    encoding: 'utf-8',
    timeout: timeoutMs,
  });
  if (proc.error || proc.status !== 0) {
    return {};
  }
  const stdout = (proc.stdout || '').trim();
  if (!stdout) {
    return {};
  }
  try {
    return JSON.parse(stdout);
  } catch {
    return {};
  }
}

function extractPromptText(payload) {
  if (!payload || typeof payload !== 'object') return '';
  if (typeof payload.prompt === 'string') return payload.prompt;
  if (typeof payload.input === 'string') return payload.input;
  if (typeof payload.lastUserInput === 'string') return payload.lastUserInput;
  if (Array.isArray(payload.messages)) {
    for (let i = payload.messages.length - 1; i >= 0; i -= 1) {
      const msg = payload.messages[i];
      if (msg && msg.role === 'user' && typeof msg.content === 'string') {
        return msg.content;
      }
    }
  }
  return '';
}

function extractAssistantText(payload) {
  if (!payload || typeof payload !== 'object') return undefined;
  if (typeof payload.last_assistant_message === 'string') return payload.last_assistant_message;
  if (typeof payload.assistant_message === 'string') return payload.assistant_message;
  if (typeof payload.response === 'string') return payload.response;
  if (typeof payload.output === 'string') return payload.output;
  return undefined;
}

/**
 * Cordis 插件入口：apply(ctx, config)
 */
export function apply(ctx, config = {}) {
  const defaultPython = process.platform === 'win32' ? 'python' : 'python3';
  const pythonBin = config.pythonBin || process.env.CONTEXT_CHECK_PYTHON || defaultPython;
  const bridgePath = path.resolve(config.bridgePath || DEFAULT_BRIDGE_PATH);
  const defaultWorkspace = path.resolve(config.workspace || process.cwd());
  const timeoutMs = Number(config.timeoutMs || 10000);

  // 1) 提交/步进前：采集明确约束并注入现行可信结构化约束
  ctx.on('agent/pre-step', async (payload, next) => {
    const p = payload && typeof payload === 'object' ? payload : {};
    const workspace = path.resolve(p.cwd || p.workspace || defaultWorkspace);
    const sessionId = String(p.session_id || p.sessionId || p.conversationId || '');
    const turnId = p.turn_id != null ? String(p.turn_id) : (p.turn != null ? String(p.turn) : '');
    const prompt = extractPromptText(p);

    if (sessionId && prompt) {
      const res = invokeBridge({
        pythonBin,
        bridgePath,
        workspace,
        event: 'UserPromptSubmit',
        timeoutMs,
        payload: {
          session_id: sessionId,
          turn_id: turnId,
          cwd: workspace,
          prompt,
        },
      });
      const additional = res?.hookSpecificOutput?.additionalContext;
      if (additional) {
        p.additionalContext = p.additionalContext
          ? `${p.additionalContext}\n\n${additional}`
          : additional;
        if (Array.isArray(p.systemPrompts)) {
          p.systemPrompts.push(additional);
        }
      }
    }

    if (typeof next === 'function') {
      return next();
    }
    return p;
  });

  // 2) 轮次结束：用 checker.py 自动核验指定文件或回答；失败时要求重读原文并二次生成
  ctx.on('turn/end', async (payload) => {
    const p = payload && typeof payload === 'object' ? payload : {};
    const workspace = path.resolve(p.cwd || p.workspace || defaultWorkspace);
    const sessionId = String(p.session_id || p.sessionId || p.conversationId || '');
    const turnId = p.turn_id != null ? String(p.turn_id) : (p.turn != null ? String(p.turn) : '');

    if (!sessionId) {
      return {};
    }

    const res = invokeBridge({
      pythonBin,
      bridgePath,
      workspace,
      event: 'Stop',
      timeoutMs,
      payload: {
        session_id: sessionId,
        turn_id: turnId,
        cwd: workspace,
        last_assistant_message: extractAssistantText(p),
        stop_hook_active: Boolean(p.stop_hook_active || p.continuationActive),
      },
    });

    if (res && res.decision === 'block' && res.reason) {
      if (typeof p.steer === 'function') {
        await p.steer(res.reason);
      }
      return res;
    }
    return {};
  });
}

export default { name, apply };
