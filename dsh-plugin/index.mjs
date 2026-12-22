/** DSH bundle for AI Context Guard. No network client or install scripts. */
import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const name = 'dsh-ai-context-guard';
export const inject = ['workingDirectory'];
const localCopy = fileURLToPath(new URL('./bridge.py', import.meta.url));
const bridge = existsSync(localCopy) ? localCopy : fileURLToPath(new URL('../bridge.py', import.meta.url));
const binding = /^\s*【接续\s*[:：]?\s*[A-Za-z0-9_\u4e00-\u9fff-]{1,32}\s*】/u;

// Keep the untrusted project out of Python's import path, including sitecustomize.
const runner = 'import os,runpy,sys;sys.argv.pop(0);sys.path.insert(0,os.path.dirname(sys.argv[0]));runpy.run_path(sys.argv[0],run_name="__main__")';
export async function invokeBridge({ pythonBin, bridgePath = bridge, workspace, event, payload, timeoutMs = 10000 }) {
  const args = ['-I', '-B', '-S', '-X', 'utf8', '-c', runner, bridgePath,
    'hook', '--app', 'dsh', '--event', event, '--workspace', workspace];
  return new Promise((resolve, reject) => {
    const child = spawn(pythonBin, args, {
      cwd: path.dirname(bridgePath), stdio: ['pipe','pipe','ignore'],
      windowsHide: true, timeout: timeoutMs, killSignal: 'SIGKILL',
    });
    let result = '';
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', s => {
      result += s;
      if (result.length > 1024 * 1024) child.kill('SIGKILL');
    });
    child.once('error', reject);
    child.stdin.on('error', reject);
    child.once('close', code => {
      if (code !== 0) return reject(new Error('bridge failed'));
      try { resolve(JSON.parse(result)); } catch (e) { reject(e); }
    });
    child.stdin.end(JSON.stringify(payload));
  });
}

function textOf(message) {
  if (typeof message?.content === 'string') return message.content;
  if (!Array.isArray(message?.content)) return '';
  return message.content.filter(b => b?.type === 'text' && typeof b.text === 'string')
    .map(b => b.text).join('\n');
}

function reminder(text) {
  return { id: randomUUID(), role: 'user', source: { kind: name }, content: [{ type: 'text', text }] };
}

function answerFor(session, turn) {
  const nodes = session.surface?.nodes ?? [];
  for (let i = nodes.length - 1; i >= 0; i--) {
    const evt = session.eventAt(nodes[i]);
    if (evt?.type === 'assistant/message') {
      if (evt.data.turn !== turn) break;
      return textOf(evt.data.message);
    }
    if (evt?.type === 'user/message') break;
  }
}

function pythonExecutable() {
  if (process.env.CONTEXT_CHECK_PYTHON) return process.env.CONTEXT_CHECK_PYTHON;
  const windows = process.platform === 'win32';
  const resources = process.resourcesPath || (process.platform === 'darwin'
    ? path.resolve(path.dirname(process.execPath), '../Resources') : undefined);
  if (resources) {
    const bundled = path.join(resources, 'runtime/primary-runtime/dependencies/python',
      windows ? 'python.exe' : 'bin/python3');
    if (existsSync(bundled)) return bundled;
  }
  return windows ? 'python' : 'python3';
}

export function apply(ctx, config = {}) {
  const pythonBin = config.pythonBin || pythonExecutable();
  const bridgePath = config.bridgePath ? path.resolve(config.bridgePath) : bridge;
  const pending = new WeakMap();
  let warned = false;
  async function call(record, event, extra) {
    try {
      return await invokeBridge({
        pythonBin, bridgePath, workspace: record.workspace, event, timeoutMs: config.timeoutMs,
        payload: { cwd: record.cwd, session_id: record.id, turn_id: record.turnId, ...extra },
      });
    } catch {
      if (!warned) {
        warned = true;
        console.warn('[dsh-ai-context-guard] Bridge unavailable. Check Python 3, workspace access and state.json.');
      }
      return {};
    }
  }

  ctx.on('agent/pre-step', async (payload, next) => {
    const decision = await next();
    const { agent, messages, turn, signal } = payload;
    if (decision.kind !== 'enter' || !agent?.session || signal?.aborted) return decision;
    const user = messages?.findLast(m => m.role === 'user' && m.source?.kind === 'user');
    if (!user || !decision.messages.some(m => m === user || (user.id && m.id === user.id))) return decision;
    const prompt = textOf(user);
    const cwd = ctx.workingDirectory.get(agent.session);
    if (!prompt || !agent.id || turn == null || !cwd || !path.isAbsolute(cwd)) return decision;
    const workspace = config.workspace ? path.resolve(config.workspace) : cwd;
    if (!binding.test(prompt) && !existsSync(path.join(workspace, '.context-check', 'state.json'))) return decision;
    const record = { id: String(agent.id), workspace, cwd, turn, turnId: String(user.id || turn), retried: false };
    pending.set(agent, record);
    const res = await call(record, 'UserPromptSubmit', { prompt });
    const text = res?.hookSpecificOutput?.additionalContext;
    if (!text || signal?.aborted) return decision;
    return { ...decision, messages: [...decision.messages, reminder(text)] };
  });

  ctx.on('agent/turn-stopping', async ({ agent, turn, signal }) => {
    const record = pending.get(agent);
    if (!record || record.turn !== turn || signal?.aborted) return;
    pending.delete(agent);
    if (ctx.workingDirectory.get(agent.session) !== record.cwd) return;
    const res = await call(record, 'Stop', {
      last_assistant_message: answerFor(agent.session, turn), stop_hook_active: record.retried,
    });
    if (res?.decision === 'block' && res.reason && !record.retried && !signal?.aborted) {
      record.retried = true;
      pending.set(agent, record);
      agent.steer(reminder(res.reason));
    }
  });
}

export default { name, inject, apply };
