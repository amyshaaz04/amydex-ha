import { createMigrationPanel } from './classic-migration.mjs';
import { randomBytes, timingSafeEqual } from 'node:crypto';
import { createWriteStream } from 'node:fs';
import { mkdtemp, open, readFile, rm } from 'node:fs/promises';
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
const phaseLabels = {
  checking: 'Checking AmyDex',
  creating: 'Creating the Home Assistant backup',
  reading: 'Preparing the archive',
  uploading: 'Uploading to AmyDex',
  verifying: 'Verifying and saving the latest copy',
};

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
    let detail = '';
    if (response.headers.get('content-type')?.includes('application/json')) {
      const data = await response.json().catch(() => null);
      const value = data?.message ?? data?.error;
      if (typeof value === 'string') detail = value
        .replace(/(?:Bearer\s+|adr_)[\w.-]+/gi, '[hidden]')
        .replace(/[a-f0-9]{40,}/gi, '[hidden]').replace(/\s+/g, ' ').slice(0, 180);
    } else {
      await response.body?.cancel();
    }
    throw new Error(message + ' (HTTP ' + response.status + ').' + (detail ? ' ' + detail : ''));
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

export async function createClassicBackup({ enrollment, token, fetcher = fetch,
  makeId = () => randomBytes(8).toString('hex'), onProgress = () => {} }) {
  const directory = await mkdtemp(join(tmpdir(), 'amydex-classic-backup-'));
  const archive = join(directory, 'backup.tar');
  let slug, upload;
  try {
    onProgress({ phase: 'checking' });
    // Check the enrolled product and storage without creating a local backup.
    const ready = await workspaceRequest(fetcher, enrollment, '', { method: 'HEAD' });
    if (!ready.ok) {
      throw new Error('AmyDex backup storage is unavailable (HTTP ' + ready.status + ').');
    }
    const name = 'AmyDex Classic ' + makeId();
    onProgress({ phase: 'creating' });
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
    onProgress({ phase: 'reading' });
    const download = await supervisorRequest(fetcher, token, '/backups/' + slug + '/download', {}, 1_800_000);
    if (!download.ok || !download.body) {
      await download.body?.cancel();
      throw new Error('Home Assistant could not provide the backup file.');
    }
    let bytes = 0;
    const declared = download.headers.get('content-length');
    const expected = Number(declared) || null;
    if (expected > maxBytes) {
      await download.body.cancel();
      throw new Error('The backup exceeds the 16 GiB limit.');
    }
    const bound = new Transform({
      transform(chunk, _encoding, callback) {
        bytes += chunk.length;
        if (bytes > maxBytes) callback(new Error('The backup exceeds the 16 GiB limit.'));
        else {
          onProgress({ phase: 'reading', bytes, total: expected });
          callback(null, chunk);
        }
      },
    });
    await pipeline(Readable.fromWeb(download.body), bound, createWriteStream(archive, { mode: 0o600 }));
    if (bytes < 1024 || (declared !== null && Number(declared) !== bytes)) {
      throw new Error('Home Assistant returned an incomplete backup archive.');
    }

    onProgress({ phase: 'uploading', bytes: 0, total: bytes });
    const started = await result(await workspaceRequest(fetcher, enrollment, '', {
      method: 'POST', headers: { 'X-Backup-Bytes': String(bytes) },
    }), 'AmyDex could not start the upload');
    if (typeof started.token !== 'string' || !/^[A-Za-z0-9_.-]+$/.test(started.token) ||
        !Number.isSafeInteger(started.chunk_bytes) || started.chunk_bytes < 5 * 1024 ** 2 || started.chunk_bytes > 16 * 1024 ** 2) {
      throw new Error('AmyDex returned an invalid backup upload.');
    }
    upload = started.token;
    const headers = { 'X-Backup-Upload': upload };
    const etags = new Array(Math.ceil(bytes / started.chunk_bytes));
    let nextPart = 0, sent = 0, failed = false;
    const file = await open(archive, 'r');
    const sendParts = async () => {
      while (!failed && nextPart < etags.length) {
        const index = nextPart++;
        const offset = index * started.chunk_bytes;
        const chunk = Buffer.allocUnsafe(Math.min(started.chunk_bytes, bytes - offset));
        for (let filled = 0; filled < chunk.length;) {
          const { bytesRead } = await file.read(chunk, filled, chunk.length - filled, offset + filled);
          if (!bytesRead) throw new Error('The local backup file ended unexpectedly.');
          filled += bytesRead;
        }
        const part = index + 1;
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
        etags[index] = ack.etag;
        sent += chunk.length;
        onProgress({ phase: 'uploading', bytes: sent, total: bytes });
      }
    };
    try {
      const workers = await Promise.allSettled(Array.from(
        { length: Math.min(3, etags.length) },
        () => sendParts().catch(error => { failed = true; throw error; }),
      ));
      const failure = workers.find(worker => worker.status === 'rejected');
      if (failure) throw failure.reason;
    } finally {
      await file.close();
    }
    onProgress({ phase: 'verifying', bytes, total: bytes });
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
  enabled, getEnrollment, token, stateFile, getSetup = () => undefined, configDir,
  port = 8099, ingressAddress = '172.30.32.2',
}) {
  const csrf = randomBytes(24).toString('hex');
  const migration = configDir ? createMigrationPanel(configDir) : null;
  let state = await readOptional(stateFile).catch(() => {
    console.warn('Could not read the saved backup status. Checking AmyDex when setup is ready.');
  }) || {};
  let schedule = state.configEnabled === enabled ? state.schedule === true : enabled;
  let pending, progress, startedAt;
  let writes = Promise.resolve();
  let available = state.updatedAt ? true : null;
  let checkingLatest = false;
  const saveState = () => {
    const document = JSON.stringify({ ...state, configEnabled: enabled, schedule });
    const write = writes.then(() => savePrivate(stateFile, document));
    writes = write.catch(() => {});
    return write;
  };
  const [style, script] = await Promise.all(
    ['classic-backup-panel.css', 'classic-backup-panel.js'].map(file =>
      readFile(new URL(file, import.meta.url), 'utf8')),
  );
  const checkLatest = async () => {
    checkingLatest = true;
    const latest = await workspaceRequest(fetch, await getEnrollment(), '', { method: 'HEAD' }, 12_000);
    const date = latest.headers.get('x-backup-updated');
    if (latest.status === 204 && !state.updatedAt) available = false;
    if (latest.status === 200) {
      available = true;
      if (!state.updatedAt && date && Number.isFinite(Date.parse(date))) {
        state = { ...state, updatedAt: date };
      }
    }
    await latest.body?.cancel();
  };
  const refreshLatest = () => {
    if (getEnrollment) void checkLatest().catch(() => {}).finally(() => { checkingLatest = false; });
  };
  const run = () => {
    if (pending || !getEnrollment) return;
    startedAt = new Date().toISOString();
    progress = { phase: 'checking' };
    pending = (async () => {
      try {
        const saved = await createClassicBackup({
          enrollment: await getEnrollment(), token, onProgress: value => { progress = value; },
        });
        state = { ...saved, error: null };
        available = true;
        console.log('AmyDex saved the latest Classic backup.');
      } catch(error) {
        const stage = phaseLabels[progress?.phase] ?? 'Checking connection';
        const detail = ['TimeoutError', 'AbortError'].includes(error.name)
          ? 'The request timed out. Try again once Home Assistant is ready.'
          : error.message;
        state = { ...state, error: stage + ': ' + detail };
        console.warn('Classic backup: ' + state.error);
      }
      await saveState();
    })().catch(() => console.warn('Could not save Classic backup status.'))
      .finally(() => { pending = undefined; progress = undefined; });
  };
  const automatic = () => {
    if (schedule && Date.now() - (Date.parse(state.updatedAt) || 0) >= day) run();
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
    response.setHeader('Content-Security-Policy', "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; form-action 'self'; frame-ancestors 'self'; base-uri 'none'");
    const setup = getSetup();
    const url = new URL(request.url, 'http://ingress');
    if (migration && url.pathname === '/migration') {
      const supplied = Buffer.from(String(request.headers['x-amydex-csrf'] || ''));
      const expected = Buffer.from(csrf);
      return migration(request, response, Boolean(getEnrollment) &&
        supplied.length === expected.length && timingSafeEqual(supplied, expected));
    }
    if (request.method === 'GET' && url.pathname === '/status') {
      response.setHeader('Content-Type', 'application/json; charset=utf-8');
      response.end(JSON.stringify({
        configured: Boolean(getEnrollment), setup, schedule, available, checkingLatest, startedAt,
        progress, updatedAt: state.updatedAt, bytes: state.bytes, error: state.error,
      }));
      return;
    }
    if (request.method === 'GET' && ['/panel.css', '/panel.js'].includes(url.pathname)) {
      const css = url.pathname.endsWith('.css');
      response.setHeader('Content-Type', css ? 'text/css; charset=utf-8' : 'text/javascript; charset=utf-8');
      response.end(css ? style : script);
      return;
    }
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
      if (!getEnrollment) {
        response.writeHead(409).end('Add the Classic site setup code in AmyDex Configuration.');
        return;
      }
      const action = form.get('action');
      if (action === 'backup') run();
      else if (action === 'enable' || action === 'pause') {
        schedule = action === 'enable';
        await saveState();
        if (schedule) automatic();
      } else {
        response.writeHead(400).end('Unknown backup action.');
        return;
      }
      response.writeHead(303, { Location: './' }).end();
      return;
    }
    if (url.pathname !== '/' || request.method !== 'GET') {
      response.writeHead(404).end();
      return;
    }
    response.setHeader('Content-Type', 'text/html; charset=utf-8');
    response.end(`<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AmyDex · Classic backups</title><link rel="stylesheet" href="./panel.css"><script defer src="./panel.js"></script></head>
<body><main>
<header class="page-heading"><div class="brand"><span class="brand-mark" aria-hidden="true">A</span><strong>AmyDex</strong></div>
<h1>${product} backups</h1><p>Full Home Assistant backups with one latest copy per controller.</p></header>
<section class="card" id="setup-card" aria-labelledby="setup-heading" ${setup ? '' : 'hidden'}>
<h2 id="setup-heading">Controller setup</h2>
<p id="setup-message" role="status">${escapeHtml(setup?.message ?? '')}</p>
</section>
<form method="post" action="./"><input type="hidden" name="csrf" value="${csrf}">
<section class="card" aria-labelledby="activity-heading">
<div class="card-heading"><div><h2 id="activity-heading">Backup activity</h2>
<p id="stage" role="status">${pending ? phaseLabels[progress?.phase] : 'Ready'}</p></div>
<button class="primary" id="run" name="action" value="backup" ${getEnrollment && !pending ? '' : 'disabled'}>Back Up Now</button></div>
<div id="progress-row" ${pending ? '' : 'hidden'}><progress id="progress" aria-label="Backup progress"></progress><p id="transfer" class="detail"></p></div>
<p id="error" class="alert" role="alert" ${state.error ? '' : 'hidden'}>${escapeHtml(state.error ?? '')}</p>
<p id="poll-note" class="detail" hidden>Could not refresh the status. Retrying…</p></section>
<section class="card" aria-labelledby="latest-heading"><div class="card-heading"><div><h2 id="latest-heading">Latest backup</h2>
<p id="last-copy">${state.updatedAt ? escapeHtml(state.updatedAt) : checkingLatest ? 'Checking for a saved backup…' : available === false ? 'No backup saved yet.' : 'Backup status unavailable.'}</p></div>
<button id="download" name="action" value="download" ${getEnrollment && available !== false ? '' : 'disabled'}>Download Latest Backup</button></div></section>
<section class="card" aria-labelledby="schedule-heading"><div class="card-heading"><div><h2 id="schedule-heading">Automatic backups</h2>
<p id="schedule-note">${!getEnrollment ? 'Enter your Classic site setup code in AmyDex Configuration to enable backups.'
  : schedule ? 'On · Runs once a day' : 'Paused'}</p></div>
<button id="schedule" name="action" value="${schedule ? 'pause' : 'enable'}" ${getEnrollment ? '' : 'disabled'}>${schedule ? 'Pause daily backups' : 'Enable daily backups'}</button></div></section>
</form>
${migration && getEnrollment ? `<section class="card" aria-labelledby="migration-heading">
<h2 id="migration-heading">Migrate Data</h2>
<p>Replace this controller’s shared Classic setup with floors, areas, widgets, room photos, scenes and buttons from the selected previous home.</p>
<p id="migration-status" role="status"></p>
<form id="migration-account" method="post" action="./migration">
<label>Previous account email <input name="email" type="email" required autocomplete="username" maxlength="254"></label>
<label>Previous password <input name="password" type="password" required autocomplete="current-password" maxlength="512"></label>
<button class="primary">Find previous homes</button>
</form>
<form id="migration-home" hidden>
<label>Previous home <select name="home" required></select></label>
<button class="primary">Migrate Data</button>
</form>
</section>` : ''}
</main></body></html>`);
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
  let enrollmentTimer;
  server.runManagedBackup = async () => {
    if (pending || !getEnrollment) throw new Error('Backup is busy or enrollment is not ready.');
    run();
    await pending;
    if (state.error) throw new Error(state.error);
  };
  server.hasActiveWork = async () => Boolean(pending || await migration?.hasActiveWork());
  server.setEnrollment = enrollment => {
    getEnrollment = enrollment;
    refreshLatest();
    clearTimeout(enrollmentTimer);
    enrollmentTimer = setTimeout(automatic, 60_000);
    enrollmentTimer.unref();
  };
  refreshLatest();
  server.once('close', () => clearTimeout(enrollmentTimer));
  return server;
}
