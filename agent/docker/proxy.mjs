import http from 'node:http';

// Separate authenticated loopback endpoint per Pi. Root supervisor alone can
// reach the host socket; idle processes have no active site capability.
export function proxy({binding, token, onDownloaded}) {
  const server = http.createServer((req, res) => {
    const current = binding();
    if (!current || req.headers.authorization !== `Bearer ${token}`) { res.writeHead(403); res.end('Run is inactive'); return; }
    const headers = {...req.headers, authorization:`Bearer ${current.token}`};
    const upstream = http.request({socketPath:`${current.gateway}/gateway.sock`,method:req.method,path:req.url,headers}, response => {
      if (req.url === '/tools/download_file' && response.statusCode === 200) {
        const chunks = [];
        response.on('data', chunk => chunks.push(chunk));
        response.on('end', async () => {
          try { await onDownloaded(); res.writeHead(response.statusCode,response.headers); res.end(Buffer.concat(chunks)); }
          catch { res.writeHead(502); res.end('Could not stage downloaded attachment'); }
        });
      } else { res.writeHead(response.statusCode,response.headers); response.pipe(res); }
    });
    upstream.on('error', () => { if (!res.headersSent) res.writeHead(502); res.end('Gateway disconnected'); });
    req.on('aborted', () => upstream.destroy());
    res.on('close', () => upstream.destroy());
    req.pipe(upstream);
  });
  return new Promise(resolve => server.listen(0,'127.0.0.1',() => resolve(server)));
}
