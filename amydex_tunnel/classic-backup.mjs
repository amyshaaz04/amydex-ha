import { randomBytes, timingSafeEqual } from 'node:crypto';
import { createWriteStream } from 'node:fs';
import { mkdtemp, open, rm } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Readable, Transform } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import { setTimeout as delay } from 'node:timers/promises';
import { readOptional } from './connector-installer.mjs';
import { savePrivate } from './home-assistant.mjs';

const day = 24 * 60 * 60 * 1000;
const maxBytes = 16 * 1024 ** 3;
const product = 'Homzia Lite Classic';

function supervisorRequest(fetcher, token, path, init = {}, timeout = 30_000) {
  return fetcher(new URL(path, 'http://supervisor'), {
    ...init,
    headers: { Authorization: 'Bearer ' + token, ...init.headers },
    redirect: 'error',
    signal: AbortSignal.timeout(timeout),
  });
}

async function result(response, message) {
  if (!response.ok) {
    await response.body?.cancel();
    throw new Error(message + ' (HTTP ' + response.status + ').');
  }
  return response.json();
}

function workspaceRequest(fetcher, enrollment, path = '', init = {}, timeout = 180_000) {
  return fetcher(new URL('/api/v1/classic-backup' + path, enrollment.origin), {
    ...init,
    headers: {
      Authorization: 'Bearer ' + enrollment.code,
      'X-Classic-Controller-Key': enrollment.controllerKey,
      ...init.headers,
    },
    redirect: 'error',
    signal: AbortSignal.timeout(timeout),
  });
}

export async function createClassicBackup({ enrollment, token, fetcher = fetch, makeId = () => randomBytes(8).toString('hex') }) {
  const directory = await mkdtemp(join(tmpdir(), 'amydex-classic-backup-'));
  const archive = join(directory, 'backup.tar');
  let slug, upload;
  try {
    // Check the enrolled product and storage without creating a local backup.
    const ready = await workspaceRequest(fetcher, enrollment, '', { method: 'HEAD' });
    if (!ready.ok) {
      throw new Error('AmyDex backup storage is unavailable (HTTP ' + ready.status + ').');
    }
    const name = 'AmyDex Classic ' + makeId();
    const created = await result(await supervisorRequest(fetcher, token, '/backups/new/full', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, location: '.local', background: false }),
    }, 3_600_000), 'Home Assistant could not create a full backup');
    const candidate = created?.data?.slug;
    if (created.result !== 'ok' || typeof candidate !== 'string' || !/^[a-z0-9]{8}$/i.test(candidate)) {
      throw new Error('Home Assistant did not return a completed backup.');
    }
    slug = candidate;
    const download = await supervisorRequest(fetcher, token, '/backups/' + slug + '/download', {}, 1_800_000);
    if (!download.ok || !download.body) {
      await download.body?.cancel();
      throw new Error('Home Assistant could not provide the backup file.');
    }
    let bytes = 0;
    const bound = new Transform({
      transform(chunk, _encoding, callback) {
        bytes += chunk.length;
        if (bytes > maxBytes) callback(new Error('The backup exceeds the 16 GiB limit.'));
        else callback(null, chunk);
      },
    });
    await pipeline(Readable.fromWeb(download.body), bound, createWriteStream(archive, { mode: 0o600 }));
    const declared = download.headers.get('content-length');
    if (bytes < 1024 || (declared !== null && Number(declared) !== bytes)) {
      throw new Error('Home Assistant returned an incomplete backup archive.');
    }

    const started = await result(await workspaceRequest(fetcher, enrollment, '', {
      method: 'POST', headers: { 'X-Backup-Bytes': String(bytes) },
    }), 'AmyDex could not start the upload');
    if (typeof started.token !== 'string' || !/^[A-Za-z0-9_.-]+$/.test(started.token) ||
        !Number.isSafeInteger(started.chunk_bytes) || started.chunk_bytes < 5 * 1024 ** 2 || started.chunk_bytes > 16 * 1024 ** 2) {
      throw new Error('AmyDex returned an invalid backup upload.');
    }
    upload = started.token;
    const headers = { 'X-Backup-Upload': upload };
    const etags = [];
    const file = await open(archive, 'r');
    try {
      for (let offset = 0; offset < bytes;) {
        const chunk = Buffer.allocUnsafe(Math.min(started.chunk_bytes, bytes - offset));
        for (let filled = 0; filled < chunk.length;) {
          const { bytesRead } = await file.read(chunk, filled, chunk.length - filled, offset + filled);
          if (!bytesRead) throw new Error('The local backup file ended unexpectedly.');
          filled += bytesRead;
        }
        const part = etags.length + 1;
        let ack;
        // Retrying the same part number is safe until completion.
        for (let attempt = 0; attempt < 3; attempt++) {
          try {
            ack = await result(await workspaceRequest(fetcher, enrollment, '?part=' + part, {
              method: 'PUT', headers, body: chunk,
            }), 'AmyDex could not store a backup part');
            break;
          } catch (error) {
            if (attempt === 2) throw error;
            await delay(1000 * (attempt + 1));
          }
        }
        if (!/^[a-f0-9]{32}$/i.test(ack?.etag ?? '')) throw new Error('AmyDex did not verify a backup part.');
        etags.push(ack.etag);
        offset += chunk.length;
      }
    } finally {
      await file.close();
    }
    const completed = await result(await workspaceRequest(fetcher, enrollment, '', {
      method: 'POST', headers: { ...headers, 'Content-Type': 'application/json' },
      body: JSON.stringify({ etags }),
    }), 'AmyDex could not finish the backup');
    if (completed.bytes !== bytes) throw new Error('AmyDex did not verify the completed backup size.');
    upload = undefined;
    return { bytes, updatedAt: new Date().toISOString() };
  } finally {
    if (upload) {
      try {
        const response = await workspaceRequest(fetcher, enrollment, '', {
          method: 'DELETE', headers: { 'X-Backup-Upload': upload },
        }, 15_000);
        await response.body?.cancel();
      } catch { /* The storage server also expires incomplete multipart uploads. */ }
    }
    if (slug) {
      try {
        const response = await supervisorRequest(fetcher, token, '/backups/' + slug, { method: 'DELETE' });
        await response.body?.cancel();
        if (!response.ok) console.warn('Could not remove the temporary Home Assistant backup.');
      } catch {
        console.warn('Could not remove the temporary Home Assistant backup.');
      }
    }
    await rm(directory, { recursive: true, force: true });
  }
}

const escapeHtml = value => String(value).replace(/[&<>"']/g, c => ({
  '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;',
}[c]));

export async function startClassicBackupPanel({
  enabled, getEnrollment, token, stateFile, port = 8099, ingressAddress = '172.30.32.2',
}) {
  const csrf = randomBytes(24).toString('hex');
  let state = await readOptional(stateFile) || {};
  let pending;
  const run = () => {
    if (pending || !enabled || !getEnrollment) return;
    pending = (async () => {
      try {
        const saved = await createClassicBackup({ enrollment: await getEnrollment(), token });
        state = { ...saved, error: null };
        console.log('AmyDex saved the latest Classic backup.');
      } catch(error) {
        state = { ...state, error: error.message };
        console.warn('Classic backup: ' + error.message);
      }
      await savePrivate(stateFile, JSON.stringify(state));
    })().catch(() => console.warn('Could not save Classic backup status.'))
      .finally(() => { pending = undefined; });
  };
  const automatic = () => {
    if (Date.now() - (Date.parse(state.updatedAt) || 0) >= day) run();
  };
  const first = setTimeout(automatic, 60_000);
  const repeat = setInterval(automatic, 60 * 60 * 1000);
  first.unref();
  repeat.unref();

  const handle = async (request, response) => {
    const address = request.socket.remoteAddress;
    if (address !== ingressAddress && address !== '::ffff:' + ingressAddress) {
      response.writeHead(403).end();
      return;
    }
    response.setHeader('Cache-Control', 'no-store');
    response.setHeader('Referrer-Policy', 'no-referrer');
    response.setHeader('X-Content-Type-Options', 'nosniff');
    response.setHeader('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'self'; base-uri 'none'");
    const url = new URL(request.url, 'http://ingress');
    if (request.method === 'POST' && url.pathname === '/') {
      let data = '';
      for await (const chunk of request) {
        data += chunk.toString();
        if (data.length > 256) { response.writeHead(413).end(); return; }
      }
      const form = new URLSearchParams(data);
      const supplied = Buffer.from(form.get('csrf') || '');
      const expected = Buffer.from(csrf);
      if (supplied.length !== expected.length || !timingSafeEqual(supplied, expected)) {
        response.writeHead(403).end();
        return;
      }
      if (form.get('action') === 'download' && getEnrollment) {
        try {
          const file = await workspaceRequest(fetch, await getEnrollment(), '', {}, 1_800_000);
          if (!file.ok || !file.body) {
            await file.body?.cancel();
            response.writeHead(file.status === 404 ? 404 : 502).end('Could not download the latest backup.');
            return;
          }
          response.setHeader('Content-Type', 'application/octet-stream');
          response.setHeader('Content-Disposition', 'attachment; filename="latest.tar"');
          const size = file.headers.get('content-length');
          if (size) response.setHeader('Content-Length', size);
          await pipeline(Readable.fromWeb(file.body), response);
        } catch {
          if (!response.headersSent) response.writeHead(502).end('Could not download the latest backup.');
          else response.destroy();
        }
        return;
      }
      if (form.get('action') !== 'backup' || !enabled || !getEnrollment) {
        response.writeHead(409).end('Enable Classic backups in AmyDex Configuration first.');
        return;
      }
      run();
      response.writeHead(303, { Location: './' }).end();
      return;
    }
    if (url.pathname !== '/' || request.method !== 'GET') {
      response.writeHead(404).end();
      return;
    }
    response.setHeader('Content-Type', 'text/html; charset=utf-8');
    response.end(`<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AmyDex Classic Backups</title>
${pending ? '<meta http-equiv="refresh" content="5">' : ''}
<style>html{color-scheme:light dark;font:16px system-ui}main{max-width:42rem;margin:3rem auto;padding:0 1rem}button{font:inherit;padding:.65rem 1rem;margin:.25rem .75rem .25rem 0}p{line-height:1.5}</style>
<main><h1>${product} backups</h1>
<p>${getEnrollment && enabled ? 'Automatic backup is on. AmyDex keeps the latest full backup.' : 'To run backups, enter the Classic site setup code and turn on Enable Classic backups in AmyDex Configuration.'}</p>
${state.updatedAt ? '<p>Last successful backup: '+escapeHtml(state.updatedAt)+'</p>' : ''}
${state.error ? '<p role="alert">'+escapeHtml(state.error)+'</p>' : ''}
${pending ? '<p role="status">Creating and uploading the backup…</p>' : ''}
<form method="post" action="./"><input type="hidden" name="csrf" value="${csrf}">
<button name="action" value="backup" ${enabled && getEnrollment && !pending ? '' : 'disabled'}>Back Up Now</button>
<button name="action" value="download" ${getEnrollment ? '' : 'disabled'}>Download Latest Backup</button></form></main></html>`);
  };
  const server = createServer((request, response) => {
    void handle(request, response).catch(() => {
      if (!response.headersSent && !response.destroyed) {
        response.writeHead(500).end('Could not complete the backup request.');
      } else {
        response.destroy();
      }
    });
  });
  try {
    await new Promise((resolve, reject) => {
      server.once('error', reject);
      server.listen(port, '0.0.0.0', () => {
        server.removeListener('error', reject);
        resolve();
      });
    });
  } catch (error) {
    clearTimeout(first);
    clearInterval(repeat);
    throw error;
  }
  server.once('close', () => {
    clearTimeout(first);
    clearInterval(repeat);
  });
  return server;
}
