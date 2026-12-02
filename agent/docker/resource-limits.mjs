import { lstat, readdir, readFile } from 'node:fs/promises';

const numeric = (value, fallback) => {
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
};

export const limits = {
  processes: numeric(process.env.AGENT_THREAD_MAX_PROCESSES, 64),
  openFiles: numeric(process.env.AGENT_THREAD_MAX_OPEN_FILES, 256),
  fileBytes: numeric(process.env.AGENT_THREAD_MAX_FILE_BYTES, 128 * 1024 * 1024),
  memoryBytes: numeric(process.env.AGENT_THREAD_MAX_MEMORY_BYTES, 768 * 1024 * 1024),
  cpuCores: numeric(process.env.AGENT_THREAD_MAX_CPU_CORES, 1.25),
  workspaceBytes: numeric(process.env.AGENT_MAX_WORKSPACE_BYTES, 1024 * 1024 * 1024),
  workspaceFiles: numeric(process.env.AGENT_MAX_WORKSPACE_FILES, 50000),
};

export function limitedCommand(command, args, configured = limits) {
  return {
    command: '/usr/bin/nice',
    args: [
      '-n', '10', '/usr/bin/prlimit',
      `--nproc=${configured.processes}:${configured.processes}`,
      `--nofile=${configured.openFiles}:${configured.openFiles}`,
      `--fsize=${configured.fileBytes}:${configured.fileBytes}`,
      '--', command, ...args,
    ],
  };
}

export async function uidUsage(uid) {
  let processes = 0, rssBytes = 0, cpuTicks = 0;
  for (const pid of await readdir('/proc')) {
    if (!/^\d+$/.test(pid)) continue;
    try {
      const status = await readFile(`/proc/${pid}/status`, 'utf8');
      if (Number(status.match(/^Uid:\s+(\d+)/m)?.[1]) !== uid) continue;
      processes += 1;
      rssBytes += Number(status.match(/^VmRSS:\s+(\d+)/m)?.[1] ?? 0) * 1024;
      const stat = await readFile(`/proc/${pid}/stat`, 'utf8');
      const fields = stat.slice(stat.lastIndexOf(') ') + 2).trim().split(/\s+/);
      cpuTicks += Number(fields[11] ?? 0) + Number(fields[12] ?? 0);
    } catch {
      // Processes can exit while /proc is being sampled.
    }
  }
  return { processes, rssBytes, cpuTicks };
}

export async function workspaceUsage(root, configured = limits) {
  let files = 0, bytes = 0;
  const pending = [root];
  while (pending.length) {
    const directory = pending.pop();
    for (const entry of await readdir(directory, {withFileTypes:true})) {
      const path = `${directory}/${entry.name}`;
      files += 1;
      if (files > configured.workspaceFiles) return {files, bytes};
      if (entry.isDirectory()) pending.push(path);
      else if (!entry.isSymbolicLink()) {
        const metadata = await lstat(path);
        if (metadata.isFile()) {
          bytes += Math.max(metadata.size, Number(metadata.blocks ?? 0) * 512);
          if (bytes > configured.workspaceBytes) return {files, bytes};
        }
      }
    }
  }
  return {files, bytes};
}

export function resourceViolation(usage, workspace, configured = limits) {
  if (usage.processes > configured.processes) return 'process limit exceeded';
  if (usage.rssBytes > configured.memoryBytes) return 'memory limit exceeded';
  if (workspace?.files > configured.workspaceFiles) return 'workspace file limit exceeded';
  if (workspace?.bytes > configured.workspaceBytes) return 'workspace storage limit exceeded';
  return null;
}

export function cpuSample(previous, usage, now, configured = limits) {
  if (!previous) return {at:now, ticks:usage.cpuTicks, strikes:0, cores:0};
  const elapsed = Math.max(1, now - previous.at);
  const deltaTicks = Math.max(0, usage.cpuTicks - previous.ticks);
  const cores = deltaTicks / 100 / (elapsed / 1000);
  return {
    at: now,
    ticks: usage.cpuTicks,
    cores,
    strikes: cores > configured.cpuCores ? previous.strikes + 1 : 0,
  };
}
