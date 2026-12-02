// Trusted shared-container supervisor. Agent processes run under separate UIDs.
import net from 'node:net';
import crypto from 'node:crypto';
import { spawn } from 'node:child_process';
import { mkdir, cp, copyFile, writeFile, readFile, readdir, chown, lchown, chmod, realpath, lstat, rm } from 'node:fs/promises';
import { createInterface } from 'node:readline';
import { proxy } from './proxy.mjs';
import { cpuSample, limitedCommand, limits, resourceViolation, uidUsage, workspaceUsage } from './resource-limits.mjs';

const sessions = new Map();
const evictions = new Map();
const idleMs = Number(process.env.AGENT_IDLE_TIMEOUT ?? 600) * 1000;
const maxIdle = Number(process.env.AGENT_MAX_IDLE_PROCESSES ?? 2);
const maxActive = Number(process.env.AGENT_MAX_CONCURRENT_RUNS ?? 5);
const root = goal => `/workspaces/t${goal}`;
const validGoal = goal => Number.isInteger(goal) && goal > 0 && goal <= 1000000000;

async function validateTree(base, path=base) {
  for (const file of await readdir(path, {withFileTypes:true})) {
    const name = `${path}/${file.name}`;
    if (file.isSymbolicLink()) {
      const target = await realpath(name);
      if (!target.startsWith(base + '/')) throw Error('Thread symlink escapes workspace');
    } else if (file.isDirectory()) await validateTree(base, name);
  }
}
async function ownTree(path, uid) {
  await chown(path, uid, uid);
  for (const file of await readdir(path, {withFileTypes:true})) {
    const name = `${path}/${file.name}`;
    await lchown(name, uid, uid);
    if (file.isDirectory()) await ownTree(name, uid);
  }
}
async function killTools(session, keepPi = false) {
  // Descendants can detach from a process group, but cannot change their UID.
  for (const pid of await readdir('/proc')) {
    if (!/^\d+$/.test(pid) || (keepPi && Number(pid) === session.child.pid)) continue;
    try {
      const status = await readFile(`/proc/${pid}/status`, 'utf8');
      if (Number(status.match(/^Uid:\s+(\d+)/m)?.[1]) === session.uid) process.kill(Number(pid), 'SIGKILL');
    } catch {}
  }
}
async function evict(session) {
  if (evictions.has(session.goalId)) return evictions.get(session.goalId);
  if (sessions.get(session.goalId) !== session) return;
  sessions.delete(session.goalId);
  session.binding = null;
  const pending = (async () => {
    await killTools(session);
    session.server?.close();
    session.client?.end();
  })();
  evictions.set(session.goalId, pending);
  try { await pending; } finally { evictions.delete(session.goalId); }
}
async function protectTree(path, uid) {
  await chown(path, 0, uid);
  await chmod(path, 0o550);
  for (const file of await readdir(path, {withFileTypes:true})) {
    const name=`${path}/${file.name}`;
    if (file.isDirectory()) await protectTree(name, uid);
    else { await lchown(name, 0, uid); if (!file.isSymbolicLink()) await chmod(name,0o440); }
  }
}

async function refreshAttachments(session, config) {
  await cp(`${config.gateway}/attachments`, `${root(session.goalId)}/attachments`, {recursive:true});
  await protectTree(`${root(session.goalId)}/attachments`, session.uid);
}
async function start(config, client) {
  if (!validGoal(config.goalId) || !/^[a-f0-9]{32}$/.test(config.runId) || !config.gateway.startsWith('/gateway/r')) throw Error('Invalid run configuration');
  if ([...sessions.values()].filter(s => s.binding).length >= maxActive) throw Error('Agent capacity exhausted');
  await evictions.get(config.goalId);
  const base = root(config.goalId);
  const uid = 100000 + config.goalId;
  try { await validateTree(base); } catch (e) { if (e.code !== 'ENOENT') throw e; }
  const fingerprint = crypto.createHash('sha256').update(JSON.stringify([config.model,config.reviewModel,config.models,config.prompt,config.isChat,config.skillVersion])).digest('hex');
  let session = sessions.get(config.goalId);
  if (session?.binding) throw Error('Thread already running');
  if (session && (!config.isChat || session.fingerprint !== fingerprint)) { await evict(session); session = null; }
  for (const dir of ['', '/work', '/tmp', '/home', '/session/conversation', '/attachments']) await mkdir(base + dir, {recursive:true, mode:0o700});
  await chown(base, 0, uid);
  // The unique thread group may list its own tree for unprivileged checkpoint
  // export. Other thread UIDs remain outside the group and cannot traverse it.
  await chmod(base, 0o750);
  if (!config.isChat) await rm(`${base}/session/conversation/session.jsonl`, {force:true});
  if (!session) {
    await rm(`${base}/skills`, {recursive:true, force:true});
    await cp(`${config.gateway}/skills`, `${base}/skills`, {recursive:true});
    try { await copyFile(`${config.history}/session.jsonl`, `${base}/session/conversation/session.jsonl`); } catch (e) { if (e.code !== 'ENOENT') throw e; }
    session = {goalId:config.goalId, uid, fingerprint, token:crypto.randomBytes(32).toString('hex'), binding:null, client:null};
    session.server = await proxy({binding:() => session.binding, token:session.token, onDownloaded:() => refreshAttachments(session, session.binding)});
    session.url = `http://127.0.0.1:${session.server.address().port}`;
    await writeFile(`${base}/session/settings.json`, JSON.stringify({compaction:{enabled:true,reserveTokens:131072,keepRecentTokens:20000}}));
    await writeFile(`${base}/session/models.json`, JSON.stringify({providers:{'lqdoj-poe':{baseUrl:session.url+'/v1',api:'openai-completions',apiKey:'$AGENT_RUN_TOKEN',models:config.models}}}));
    for (const dir of ['work','tmp','home','session']) await ownTree(`${base}/${dir}`, uid);
  }
  await protectTree(`${base}/skills`, uid);
  session.binding = config;
  session.checkpointing = false;
  session.client = client;
  await refreshAttachments(session, config);
  if (!session.child) {
    const args = ['--mode','rpc','--provider','lqdoj-poe','--model',config.model,'--thinking','off','--no-extensions','--no-skills','--skill',`${base}/skills`,'--no-prompt-templates','--no-context-files','--no-themes','--extension','/opt/agent/tools.ts','--session',`${base}/session/conversation/session.jsonl`,'--system-prompt',config.prompt];
    const limited = limitedCommand('/opt/agent/node_modules/.bin/pi', args);
    session.child = spawn(limited.command, limited.args, {
      uid, gid:uid, cwd:`${base}/work`, stdio:['pipe','pipe','pipe'],
      env:{PATH:process.env.PATH,PI_OFFLINE:'1',PI_TELEMETRY:'0',PI_CODING_AGENT_DIR:`${base}/session`,HOME:`${base}/home`,TMPDIR:`${base}/tmp`,TMP:`${base}/tmp`,TEMP:`${base}/tmp`,MPLBACKEND:'Agg',MPLCONFIGDIR:`${base}/home/matplotlib`,AGENT_WORKSPACE:`${base}/work`,AGENT_ATTACHMENTS_ROOT:`${base}/attachments`,AGENT_SKILL_ROOT:`${base}/skills`,AGENT_GATEWAY_URL:session.url,AGENT_RUN_TOKEN:session.token,AGENT_MODEL:config.model,AGENT_REVIEW_MODEL:config.reviewModel,AGENT_PURPOSE:config.purpose},
    });
    const lines = createInterface({input:session.child.stdout});
    lines.on('line', line => {
      if (session.modelReply) {
        try { const event=JSON.parse(line); if(event.id==='restore-author-model') session.modelReply(event); } catch {}
      }
      session.client?.write(line + '\n');
    });
    session.child.stderr.on('data', chunk => console.error(`Pi ${session.goalId}: ${chunk.toString().slice(0,2000)}`));
    session.child.on('error', error => { session.client?.write(JSON.stringify({type:'runner_error',error:error.message})+'\n'); evict(session).catch(console.error); });
    session.child.on('exit', () => {
      if (sessions.get(session.goalId) !== session) return;
      session.client?.write(JSON.stringify({type:'runner_error',error:'Pi process exited'})+'\n');
      evict(session).catch(console.error);
    });
  }
  if (sessions.has(config.goalId)) {
    await new Promise((resolve,reject) => {
      const timer=setTimeout(() => {session.modelReply=null;reject(Error('Timed out restoring author model'));},10000);
      session.modelReply=event => { clearTimeout(timer);session.modelReply=null;event.success ? resolve() : reject(Error(event.error)); };
      session.child.stdin.write(JSON.stringify({id:'restore-author-model',type:'set_model',provider:'lqdoj-poe',modelId:config.model})+'\n');
    });
  }
  sessions.set(config.goalId, session);
  return session;
}
async function control(command) {
  const session = [...sessions.values()].find(s => s.binding?.runId === command.runId);
  if (command.command === 'status') return {sessions:[...sessions.values()].map(s => ({goalId:s.goalId,runId:s.binding?.runId ?? null,pid:s.child.pid,idle:!s.binding}))};
  if (command.command === 'delete') {
    if (!validGoal(command.goalId)) throw Error('Invalid thread');
    const item = sessions.get(command.goalId);
    if (item) await evict(item);
    await rm(root(command.goalId), {recursive:true,force:true});
    return {ok:true};
  }
  if (!session) return {ok:true};
  if (command.command === 'quiesce') {
    // Keep the active binding until unprivileged exports finish. Idle eviction
    // kills every process with this UID, including checkpoint exporters.
    await killTools(session, true);
    session.checkpointing = true;
    const client = session.client;
    session.client = null;
    client?.end();
    return {ok:true};
  }
  if (command.command === 'finish' && command.keep && session.binding.isChat) {
    await killTools(session, true);
    session.checkpointing = false;
    session.binding = null;
    session.idleAt = Date.now();
    const client = session.client;
    session.client = null;
    client?.end();
    const idle = [...sessions.values()].filter(s => !s.binding).sort((a,b) => a.idleAt-b.idleAt);
    while (idle.length > maxIdle) await evict(idle.shift());
  } else await evict(session);
  return {ok:true};
}
await mkdir('/control', {recursive:true,mode:0o700});
await chmod('/control',0o700);
await mkdir('/workspaces', {recursive:true});
await chmod('/workspaces',0o711);
const server = net.createServer(client => {
  let buffer = '', configured = false, session;
  // UTF-8 decoder keeps split multilingual prompt/event bytes intact.
  client.setEncoding('utf8');
  client.on('data', chunk => {
    buffer += chunk;
    if (Buffer.byteLength(buffer) > 16*1024*1024) return client.destroy();
    pump().catch(error => { client.end(JSON.stringify({type:'runner_error',error:error.message})+'\n'); });
  });
  let pumping = false;
  async function pump() {
    if (pumping) return;
    pumping = true;
    try {
      while (buffer.includes('\n')) {
        const end = buffer.indexOf('\n'), line = buffer.slice(0,end); buffer = buffer.slice(end+1);
        if (!configured) {
          configured = true;
          const command = JSON.parse(line);
          if (command.command === 'start') session = await start(command,client);
          else { client.end(JSON.stringify(await control(command))+'\n'); return; }
        } else if (session?.binding && session.client === client) session.child.stdin.write(line+'\n');
      }
    } finally { pumping = false; }
  }
  client.on('error', () => {});
  client.on('close', () => {
    if (session?.client === client && session.binding) evict(session).catch(console.error);
  });
});
server.listen('/control/manager.sock');
setInterval(() => {
  for (const session of sessions.values()) if (!session.binding && Date.now()-session.idleAt >= idleMs) evict(session).catch(console.error);
},10000);

let resourceTick = 0;
let resourceMonitoring = false;
setInterval(async () => {
  if (resourceMonitoring) return;
  resourceMonitoring = true;
  resourceTick += 1;
  try {
    for (const session of [...sessions.values()]) {
      if (session.checkpointing) continue;
      try {
        const usage = await uidUsage(session.uid);
        session.cpuSample = cpuSample(session.cpuSample, usage, Date.now());
        const workspace = resourceTick % 2 === 0 ? await workspaceUsage(root(session.goalId)) : null;
        const violation = resourceViolation(usage, workspace) ||
          (session.cpuSample.strikes >= 5 ? 'sustained CPU limit exceeded' : null);
        if (violation) {
          session.client?.write(JSON.stringify({type:'runner_error',error:`Thread resource ${violation}`})+'\n');
          await evict(session);
        }
      } catch (error) {
        if (error.code !== 'ENOENT') console.error(`Resource monitor ${session.goalId}: ${error.message}`);
      }
    }
  } finally {
    resourceMonitoring = false;
  }
}, 1000);
