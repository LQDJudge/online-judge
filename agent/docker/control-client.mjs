import net from 'node:net';

const socket = net.createConnection('/control/manager.sock');
const command = process.argv[2] ?? 'start';
const payload = command === 'start' ? JSON.parse(process.env.AGENT_RUN_CONFIG) : {command, runId:process.argv[3], keep:process.argv[4] === 'true', goalId:Number(process.argv[3])};
socket.on('connect', () => {
  socket.write(JSON.stringify(payload) + '\n');
  if (command === 'start') process.stdin.pipe(socket);
});
socket.pipe(process.stdout);
socket.on('error', error => { console.error(error.message); process.exitCode = 1; });
socket.on('close', () => process.exit(process.exitCode ?? 0));
for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => socket.destroy());
