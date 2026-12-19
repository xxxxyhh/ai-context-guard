import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { apply, name } from './index.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const BRIDGE_PATH = path.resolve(__dirname, '..', 'bridge.py');

function createMockCordisContext() {
  const handlers = new Map();
  return {
    on(event, fn) {
      if (!handlers.has(event)) handlers.set(event, []);
      handlers.get(event).push(fn);
    },
    async emit(event, payload) {
      const list = handlers.get(event) || [];
      let lastResult;
      for (const fn of list) {
        lastResult = await fn(payload, async () => payload);
      }
      return lastResult;
    },
  };
}

test('context-check-dsh Cordis 插件：绑定采集、注入约束、失败 steer 重读并二次通过', async () => {
  assert.equal(name, 'context-check-dsh');

  const tmpWs = fs.mkdtempSync(path.join(os.tmpdir(), 'cc-dsh-plugin-'));
  try {
    const outFile = path.join(tmpWs, 'notice.txt');
    const ctx = createMockCordisContext();
    apply(ctx, { workspace: tmpWs, bridgePath: BRIDGE_PATH });

    // 1) 第 1 轮：通过 agent/pre-step 绑定任务并写入约束
    const p1 = {
      sessionId: 'dsh-live-1',
      turn: 1,
      cwd: tmpWs,
      prompt: '【接续 南馆通知】 写通知，必须包含「南馆」，不得包含「姓名」，最多 12 字。',
      systemPrompts: [],
    };
    await ctx.emit('agent/pre-step', p1);
    await ctx.emit('turn/end', { sessionId: 'dsh-live-1', turn: 1, cwd: tmpWs });

    // 指定候选文件
    execFileSync('python3', [BRIDGE_PATH, 'set-file', '--workspace', tmpWs, '--task', '南馆通知', '--file', outFile]);

    // 2) 第 2 轮：普通追问应自动注入现行 3 条约束
    const p2 = {
      sessionId: 'dsh-live-1',
      turn: 2,
      cwd: tmpWs,
      prompt: '请写到 notice.txt',
      systemPrompts: [],
    };
    await ctx.emit('agent/pre-step', p2);
    assert.match(p2.additionalContext, /必须包含「南馆」/);
    assert.match(p2.additionalContext, /不得包含「姓名」/);
    assert.match(p2.additionalContext, /最多 12 字/);
    assert.equal(p2.systemPrompts.length, 1);

    // 3) 首次写入违规文件 -> turn/end 返回 block 并调用 steer 要求重读原文
    fs.writeFileSync(outFile, '北馆欢迎，请填写姓名。', 'utf-8');
    let steeredReason = '';
    const stop1 = await ctx.emit('turn/end', {
      sessionId: 'dsh-live-1',
      turn: 2,
      cwd: tmpWs,
      stop_hook_active: false,
      steer: async (reason) => {
        steeredReason = reason;
      },
    });
    assert.equal(stop1.decision, 'block');
    assert.match(steeredReason, /重新阅读原文/);

    // 4) 二次重写为合规文件 -> turn/end 通过并返回 {}
    fs.writeFileSync(outFile, '南馆今日开放。', 'utf-8');
    const stop2 = await ctx.emit('turn/end', {
      sessionId: 'dsh-live-1',
      turn: 2,
      cwd: tmpWs,
      stop_hook_active: true,
    });
    assert.deepEqual(stop2, {});

    const state = JSON.parse(fs.readFileSync(path.join(tmpWs, '.context-check', 'state.json'), 'utf-8'));
    assert.equal(state.tasks['南馆通知'].last_verification.overall_status, 'ALL_PASS');
  } finally {
    fs.rmSync(tmpWs, { recursive: true, force: true });
  }
});
