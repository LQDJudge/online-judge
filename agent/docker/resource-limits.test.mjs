import assert from 'node:assert/strict';
import { mkdtemp, mkdir, rm, symlink, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { cpuSample, limitedCommand, resourceViolation, workspaceUsage } from './resource-limits.mjs';

const configured = {
  processes: 16,
  openFiles: 32,
  fileBytes: 1024,
  memoryBytes: 2048,
  cpuCores: 1,
  workspaceBytes: 12,
  workspaceFiles: 4,
};

test('Pi and descendants inherit hard process, file and descriptor limits', () => {
  const command = limitedCommand('/opt/pi', ['--mode', 'rpc'], configured);
  assert.equal(command.command, '/usr/bin/nice');
  assert.deepEqual(command.args.slice(0, 3), ['-n', '10', '/usr/bin/prlimit']);
  assert(command.args.includes('--nproc=16:16'));
  assert(command.args.includes('--nofile=32:32'));
  assert(command.args.includes('--fsize=1024:1024'));
  assert.deepEqual(command.args.slice(-3), ['/opt/pi', '--mode', 'rpc']);
});

test('workspace accounting does not follow symlinks', async () => {
  const root = await mkdtemp(join(tmpdir(), 'agent-limits-'));
  try {
    await mkdir(join(root, 'work'));
    await writeFile(join(root, 'work', 'a'), '123456');
    await symlink('/etc', join(root, 'work', 'outside'));
    const usage = await workspaceUsage(root, {...configured, workspaceBytes:10000});
    assert.equal(usage.files, 3);
    assert(usage.bytes >= 6);
  } finally {
    await rm(root, {recursive:true, force:true});
  }
});

test('aggregate process, memory and workspace violations are reported', () => {
  assert.equal(resourceViolation({processes:17,rssBytes:1}, null, configured), 'process limit exceeded');
  assert.equal(resourceViolation({processes:1,rssBytes:2049}, null, configured), 'memory limit exceeded');
  assert.equal(resourceViolation({processes:1,rssBytes:1}, {files:5,bytes:1}, configured), 'workspace file limit exceeded');
  assert.equal(resourceViolation({processes:1,rssBytes:1}, {files:1,bytes:13}, configured), 'workspace storage limit exceeded');
});

test('sustained multi-core CPU use accumulates strikes and recovery resets them', () => {
  let sample = cpuSample(null, {cpuTicks:0}, 1000, configured);
  for (let second = 2; second <= 6; second += 1) {
    sample = cpuSample(sample, {cpuTicks:(second - 1) * 150}, second * 1000, configured);
  }
  assert.equal(sample.strikes, 5);
  assert.equal(sample.cores, 1.5);
  sample = cpuSample(sample, {cpuTicks:755}, 7000, configured);
  assert.equal(sample.strikes, 0);
});
