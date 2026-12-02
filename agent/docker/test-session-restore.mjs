import assert from 'node:assert/strict';
import {mkdtemp, mkdir, readFile, rm, writeFile, access} from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';

const root = await mkdtemp(path.join(os.tmpdir(), 'pi-session-test-'));
process.env.PI_CODING_AGENT_DIR = root;
try {
  const {SessionManager} = await import('./node_modules/@earendil-works/pi-coding-agent/dist/core/session-manager.js');
  const {migrateSessionsFromAgentRoot} = await import('./node_modules/@earendil-works/pi-coding-agent/dist/migrations.js');
  const current = path.join(root, 'conversation', 'session.jsonl');
  await mkdir(path.dirname(current));
  const session = SessionManager.open(current);
  session.appendMessage({role: 'user', content: [{type: 'text', text: 'Remember TOKEN_7319'}], timestamp: Date.now()});
  session.appendMessage({role: 'assistant', content: [{type: 'text', text: 'TOKEN_7319'}], api: 'openai-completions', provider: 'lqdoj-poe', model: 'test', stopReason: 'stop', timestamp: Date.now(), usage: {input: 1, output: 1, cacheRead: 0, cacheWrite: 0, totalTokens: 2, cost: {input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0}}});
  const before = session.buildSessionContext().messages;
  assert.equal(before.length, 2);
  const legacy = path.join(root, 'session.jsonl');
  await writeFile(legacy, await readFile(current));
  migrateSessionsFromAgentRoot();
  await assert.rejects(access(legacy), {code: 'ENOENT'});
  assert.deepEqual(SessionManager.open(current).buildSessionContext().messages, before);
  console.log('Pi session migration regression passed: nested history survives; legacy root file moves.');
} finally {
  await rm(root, {recursive: true, force: true});
}
