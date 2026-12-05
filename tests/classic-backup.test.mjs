import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { createClassicBackup, startClassicBackupPanel } from '../amydex_tunnel/classic-backup.mjs';

const enrollment = { origin: 'https://workspace.example', code: 'site-code', controllerKey: 'controller-key' };
const token = 'supervisor-token';

async function fixture(t, failCompletion = false) {
  const directory = await mkdtemp(join(tmpdir(), 'classic-backup-test-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  await writeFile(join(directory, 'backup.json'), JSON.stringify({ type: 'full', slug: 'a1b2c3d4' }));
  await writeFile(join(directory, 'homeassistant.tar.gz'), 'test payload');
  const file = join(directory, 'backup.tar');
  execFileSync('tar', ['-cf', file, '-C', directory, 'backup.json', 'homeassistant.tar.gz']);
  const archive = await readFile(file);
  const calls = [];
  const fetcher = async (source, init) => {
    const url = new URL(source);
    const method = init.method || 'GET';
    calls.push(method + ' ' + url.pathname + url.search);
    if (url.hostname === 'supervisor') {
      assert.equal(init.headers.Authorization, 'Bearer ' + token);
      if (url.pathname.endsWith('/new/full')) {
        assert.equal(JSON.parse(init.body).background, false);
        return Response.json({ result: 'ok', data: { slug: 'a1b2c3d4' } });
      }
      if (method === 'DELETE') return Response.json({ result: 'ok' });
      return new Response(archive, { headers: { 'Content-Length': String(archive.length) } });
    }
    assert.equal(init.headers.Authorization, 'Bearer ' + enrollment.code);
    assert.equal(init.headers['X-Classic-Controller-Key'], enrollment.controllerKey);
    if (method === 'HEAD') return new Response(null, { status: 204 });
    if (method === 'DELETE') return Response.json({ ok: true });
    if (method === 'PUT') {
      assert.deepEqual(init.body, archive);
      return Response.json({ etag: 'a'.repeat(32) });
    }
    if (init.headers['X-Backup-Upload']) {
      assert.deepEqual(JSON.parse(init.body).etags, ['a'.repeat(32)]);
      return Response.json({ bytes: archive.length }, { status: failCompletion ? 503 : 200 });
    }
    assert.equal(init.headers['X-Backup-Bytes'], String(archive.length));
    return Response.json({ token: 'signed.multipart', chunk_bytes: 8 * 1024 ** 2 });
  };
  return { archive, calls, request: { token, enrollment, fetcher } };
}

test('uploads the native full archive byte for byte and deletes only the temporary local copy', async t => {
  const { archive, calls, request } = await fixture(t);
  const progress = [];
  assert.equal((await createClassicBackup({ ...request, onProgress: value => progress.push(value) })).bytes, archive.length);
  assert.deepEqual([...new Set(progress.map(value => value.phase))], ['checking', 'creating', 'reading', 'uploading', 'verifying']);
  assert.equal(progress.findLast(value => value.phase === 'uploading').bytes, archive.length);
  assert.deepEqual(calls, [
    'HEAD /api/v1/classic-backup', 'POST /backups/new/full', 'GET /backups/a1b2c3d4/download',
    'POST /api/v1/classic-backup', 'PUT /api/v1/classic-backup?part=1',
    'POST /api/v1/classic-backup', 'DELETE /backups/a1b2c3d4',
  ]);
});

test('aborts a failed multipart upload and cleans up the generated local snapshot', async t => {
  const { calls, request } = await fixture(t, true);
  await assert.rejects(createClassicBackup(request), /could not finish/);
  assert.deepEqual(calls.slice(-2), ['DELETE /api/v1/classic-backup', 'DELETE /backups/a1b2c3d4']);
});

test('the backup panel limits access to ingress and checks form authorization', async t => {
  const denied = await startClassicBackupPanel({ enabled: false, port: 0, stateFile: '/nonexistent' });
  t.after(() => denied.close());
  assert.equal((await fetch('http://127.0.0.1:' + denied.address().port)).status, 403);

  const panel = await startClassicBackupPanel({ enabled: false, port: 0, ingressAddress: '127.0.0.1', stateFile: '/nonexistent' });
  t.after(() => panel.close());
  const url = 'http://127.0.0.1:' + panel.address().port;
  const response = await fetch(url);
  assert.match(response.headers.get('content-security-policy'), /connect-src 'self'/);
  const page = await response.text();
  assert.match(page, /enable backups/);
  assert.match(page, /disabled>Back Up Now/);
  assert.equal((await fetch(url, { method: 'POST', body: new URLSearchParams({ action: 'backup' }) })).status, 403);
});

test('the daily schedule can change live and survives a restart', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'classic-panel-test-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const stateFile = join(directory, 'status.json');
  const updatedAt = new Date().toISOString();
  await writeFile(stateFile, JSON.stringify({ updatedAt, bytes: 1024 }), { mode: 0o600 });
  const config = {
    enabled: true, port: 0, ingressAddress: '127.0.0.1', stateFile,
    getEnrollment: async () => { throw new Error('Test workspace is offline'); },
  };
  const panel = await startClassicBackupPanel(config);
  t.after(() => panel.close());
  const base = 'http://127.0.0.1:' + panel.address().port;
  const html = await (await fetch(base)).text();
  const csrf = /name="csrf" value="([a-f0-9]+)"/.exec(html)?.[1];
  assert.ok(csrf);
  assert.equal((await (await fetch(base + '/status')).json()).schedule, true);
  assert.equal((await fetch(base, {
    method: 'POST', redirect: 'manual', body: new URLSearchParams({ csrf, action: 'pause' }),
  })).status, 303);
  const paused = await (await fetch(base + '/status')).json();
  assert.equal(paused.schedule, false);
  assert.equal(paused.updatedAt, updatedAt);
  assert.equal(paused.available, true);
  const restarted = await startClassicBackupPanel(config);
  t.after(() => restarted.close());
  const state = await (await fetch('http://127.0.0.1:' + restarted.address().port + '/status')).json();
  assert.equal(state.schedule, false);
  assert.equal(state.updatedAt, updatedAt);
});
