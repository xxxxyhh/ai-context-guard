import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { apply, name } from './index.mjs';

const bridge = fileURLToPath(new URL('../bridge.py', import.meta.url));
function fixture(t) {
  const cwd = fs.mkdtempSync(path.join(os.tmpdir(), 'acg test-'));
  t.after(() => fs.rmSync(cwd, { recursive: true, force: true }));
  const handlers = {};
  const session = { cwd, surface: { nodes: [] }, eventAt(i) { return this.events[i]; }, events: [] };
  const queued = [];
  const agent = { id: 'example', session, steer: m => queued.push(m) };
  apply({ on: (key, fn) => handlers[key] = fn, workingDirectory: { get: s => s.cwd } });
  const file = path.join(cwd, '.context-check', 'state.json');
  const state = () => JSON.parse(fs.readFileSync(file, 'utf8'));
  const run = (...args) => execFileSync('python3', [bridge,...args,'--workspace',cwd], { encoding:'utf8' });
  async function start(turn, text, source = 'user', reject = false) {
    const message = Object.freeze({ role:'user', source:{kind:source}, id: 'msg-'+turn,
      content:[{type:'text',text},{type:'image',text:'不得包含「伪造」'}] });
    const messages = Object.freeze([message]);
    const decision = await handlers['agent/pre-step']({ agent, turn, messages },
      async () => Object.freeze(reject ? {kind:'reject'} : {kind:'enter',messages}));
    return decision.messages?.find(m=>m.source.kind===name)?.content[0].text ?? '';
  }
  async function stop(turn, text) {
    const message = { content:[{type:'reasoning',text:'隐藏文本'}, {type:'text',text}] };
    session.surface.nodes.push(session.events.push({type:'assistant/message',data:{turn,message}})-1);
    await handlers['agent/turn-stopping']({agent,turn});
  }
  return {cwd,agent,queued,file,state,run,start,stop};
}

test('DSH → Codex preview → fresh DSH session, correction replaces old limit', async t => {
  const x = fixture(t);
  await x.start(1,'【接续 展览】必须包含「南厅」，最多 18 字。');
  await x.stop(1,'南厅');
  await x.start(2,'改为最多 9 字。');
  await x.stop(2,'南厅');
  const preview=x.run('preview','--task','展览','--app','codex');
  assert.match(preview,/最多 9 字/);
  assert.doesNotMatch(preview,/18 字|伪造/);
  x.agent.id='other';
  assert.equal(await x.start(3,'无关聊天'), '');
  assert.match(await x.start(4,'【接续 展览】继续'),/必须包含「南厅」/);
  x.run('pause','--task','展览');
  assert.equal(await x.start(5,'继续'), '');
});

test('unbound, rejected and plugin-generated messages do not initialize storage',async t=>{
  const x=fixture(t);
  await x.start(1,'无关内容');
  await x.start(2,'【接续 测试】最多 5 字','runtime-context');
  await x.start(3,'【接续 测试】最多 5 字','user',true);
  await x.stop(3,'跳过');
  assert.equal(fs.existsSync(x.file),false);
});

test('answer failure steers once, excludes reasoning and never requests a file', async t=>{
  const x=fixture(t);
  await x.start(1,'【接续 展览】必须包含「南厅」，最多 3 字。');
  await x.stop(1,'北厅');
  assert.equal(x.queued.length,1);
  assert.match(x.queued[0].content[0].text,/不要读写文件/);
  await x.start(1,'【接续 其他】最多 1 字',name);
  await x.stop(1,'南厅');
  assert.equal(x.state().tasks['展览'].last_verification.overall_status,'ALL_PASS');
  await x.start(2,'再写一次');
  await x.stop(2,'北厅');
  await x.stop(2,'北厅');
  assert.equal(x.queued.length,2);
  assert.equal(x.state().tasks['展览'].last_verification.overall_status,'FAIL');
});

test('file check requires a fresh write, then verifies the correction', async t=>{
  const x=fixture(t);
  await x.start(1,'【接续 公告】必须包含「南馆」，不得包含「姓名」，最多 12 字。');
  await x.stop(1,'南馆');
  const out=path.join(x.cwd,'notice.txt');
  x.run('set-file','--task','公告','--file',out);
  assert.match(await x.start(2,'请写入 notice.txt'), /不得包含「姓名」/);
  fs.writeFileSync(out,'北馆欢迎，请填写姓名。');
  await x.stop(2,'完成');
  assert.match(x.queued[0].content[0].text,/重新阅读原文/);
  fs.writeFileSync(out,'南馆今日开放。');
  await x.stop(2,'完成');
  assert.equal(x.state().tasks['公告'].last_verification.overall_status,'ALL_PASS');
});

test('workspace changes and mismatched turns cannot verify a different answer',async t=>{
  const x=fixture(t);
  await x.start(1,'【接续 测试】最多 3 字');
  await x.stop(2,'不属于该轮的回复');
  x.agent.session.cwd=path.dirname(x.cwd);
  await x.stop(1,'不属于该工作区的回复');
  assert.equal(x.state().tasks['测试'].last_verification,null);
  assert.equal(x.queued.length,0);
});
