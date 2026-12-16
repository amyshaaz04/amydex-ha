import { createServer } from 'node:http';
import { chmod, lstat, mkdir, unlink } from 'node:fs/promises';
import { dirname } from 'node:path';

const policyRefreshMs = 15_000;
const policyExpiryMs = 60_000;

export function requestClassicAi({ origin, code, controllerKey, fetcher = fetch }) {
  const signal = AbortSignal.timeout(12_000);
  return fetcher(new URL('/api/v1/classic-tunnel-ai', origin), {
    method: 'POST',
    headers: { Authorization: `Bearer ${code}`, 'Content-Type': 'application/json', Connection: 'close' },
    body: JSON.stringify({ controllerKey }),
    redirect: 'error',
    signal,
  });
}

// This socket lives in the controller's private configuration directory.
// Only the local controller receives provider credentials.
export async function startClassicAiBroker({ socket, getEnrollment, allowAi = true, allowPush = false, fetcher = fetch }) {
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
  let lastPolicy;
  let lastPolicyAttempt = 0;
  const recordPolicy = enabled => { lastPolicy = { enabled, at: Date.now() }; };
  const load = () => pending ??= (async () => {
    lastPolicyAttempt = Date.now();
    const result = await requestClassicAi({ ...await getEnrollment(), fetcher });
    if (!result.ok) {
      await result.body?.cancel();
      if ([401, 403, 404].includes(result.status)) recordPolicy(false);
      return [];
    }
    const { credentials } = await result.json();
    const usable = Array.isArray(credentials) ? credentials.filter(
      item => typeof item?.provider === 'string' && typeof item.key === 'string' && item.key.length > 0,
    ) : [];
    recordPolicy(usable.length > 0);
    return usable;
  })().catch(() => []).finally(() => { pending = undefined; });

  const server = createServer(async (request, response) => {
    response.setHeader('Cache-Control', 'no-store');
    if (allowPush && request.method === 'POST' && request.url === '/push') {
      response.setHeader('Content-Type', 'application/json');
      try {
        let size = 0;
        const chunks = [];
        for await (const chunk of request) {
          size += chunk.length;
          if (size > 8192) {
            response.writeHead(413).end();
            return;
          }
          chunks.push(chunk);
        }
        const input = JSON.parse(Buffer.concat(chunks).toString('utf8'));
        const { origin, code, controllerKey } = await getEnrollment();
        const result = await fetcher(new URL('/api/v1/classic-push', origin), {
          method: 'POST',
          headers: { Authorization: `Bearer ${code}`, 'Content-Type': 'application/json' },
          body: JSON.stringify({ ...input, controllerKey }),
          redirect: 'error',
          signal: AbortSignal.timeout(10_000),
        });
        response.writeHead(result.status).end(await result.text());
      } catch {
        if (!response.headersSent) response.writeHead(503).end('{"error":"AmyDex push is unavailable."}');
      }
      return;
    }
    if (request.method !== 'GET' || !['/status', '/credentials'].includes(request.url)
        || (!allowAi && request.url === '/credentials')) {
      response.writeHead(404).end();
      return;
    }
    response.setHeader('Content-Type', 'application/json');
    if (request.url === '/status') {
      if (!allowAi) return response.end(JSON.stringify({ enabled: false }));
      // The app polls with a three-second deadline. Keep only the policy result;
      // every chat still verifies the current site policy and requests its keys.
      const age = Date.now() - (lastPolicy?.at ?? 0);
      if (Date.now() - lastPolicyAttempt >= policyRefreshMs) void load();
      response.end(JSON.stringify(lastPolicy && age < policyExpiryMs
        ? { enabled: lastPolicy.enabled }
        : { pending: true }));
      return;
    }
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
