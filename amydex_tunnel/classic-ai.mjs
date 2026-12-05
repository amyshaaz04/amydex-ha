import { createServer } from 'node:http';
import { chmod, lstat, mkdir, unlink } from 'node:fs/promises';
import { dirname } from 'node:path';

export function requestClassicAi({ origin, code, controllerKey, fetcher = fetch }) {
  return fetcher(new URL('/api/v1/classic-tunnel-ai', origin), {
    method: 'POST',
    headers: { Authorization: `Bearer ${code}`, 'Content-Type': 'application/json', Connection: 'close' },
    body: JSON.stringify({ controllerKey }),
    redirect: 'error',
    signal: AbortSignal.timeout(2000),
  });
}

// This socket lives in the controller's private configuration directory.
// Only the local controller receives provider credentials.
export async function startClassicAiBroker({ socket, getEnrollment, fetcher = fetch }) {
  const directory = dirname(socket);
  await mkdir(directory, { mode: 0o700 }).catch(error => {
    if (error.code !== 'EEXIST') throw error;
  });
  if (!(await lstat(directory)).isDirectory()) throw new Error('Invalid Classic AI socket directory.');
  await chmod(directory, 0o700);
  const previous = await lstat(socket).catch(error => {
    if (error.code !== 'ENOENT') throw error;
    return null;
  });
  if (previous && !previous.isSocket()) throw new Error('The Classic AI socket path is already in use.');
  if (previous) await unlink(socket);

  let pending;
  const load = () => pending ??= (async () => {
    const result = await requestClassicAi({ ...await getEnrollment(), fetcher });
    if (!result.ok) return [];
    const { credentials } = await result.json();
    return Array.isArray(credentials) ? credentials : [];
  })().catch(() => []).finally(() => { pending = undefined; });

  const server = createServer(async (request, response) => {
    response.setHeader('Cache-Control', 'no-store');
    if (request.method !== 'GET' || request.url !== '/credentials') {
      response.writeHead(404).end();
      return;
    }
    response.setHeader('Content-Type', 'application/json');
    response.end(JSON.stringify({ credentials: await load() }));
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(socket, () => {
      server.removeListener('error', reject);
      resolve();
    });
  });
  return server;
}
