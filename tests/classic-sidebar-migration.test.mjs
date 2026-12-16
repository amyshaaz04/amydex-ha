import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { listLegacyHomes, signInToLegacyHome, stageLegacyHome } from '../amydex_tunnel/classic-migration.mjs';

function value(input) {
  if (Array.isArray(input)) return { arrayValue: { values: input.map(value) } };
  if (typeof input === 'object') return { mapValue: { fields: fields(input) } };
  if (typeof input === 'boolean') return { booleanValue: input };
  return { stringValue: input };
}
const fields = input => Object.fromEntries(Object.entries(input).map(([key, entry]) => [key, value(entry)]));
const base = 'projects/legacy/databases/(default)/documents/users/user-one/haDevices';
const storagePath = 'users/user-one/haDevices/house/areaPhotos/floor/area/12345678-1234-1234-1234-123456789abc.png';
const photo = 'homzia-storage-photo:' + encodeURIComponent(storagePath) + '|Kitchen';
const bytes = Buffer.from([137, 80, 78, 71]);
const floor = { pageType: 'floor', label: 'Ground', areas: [
  { id: 'area', title: 'Kitchen', photoPreset: photo, categoryEntities: { light: ['light.kitchen'] } },
] };

test('signs in, copies the selected Firebase home and stages all data without retaining credentials', async t => {
  const configDir = await mkdtemp(join(tmpdir(), 'classic-migration-test-'));
  t.after(() => rm(configDir, { recursive: true, force: true }));
  const fetcher = async (url, options) => {
    assert.equal(options.redirect, 'error');
    if (url.hostname === 'identitytoolkit.googleapis.com') {
      assert.equal(JSON.parse(options.body).email, 'original@example.test');
      return Response.json({ localId: 'user-one', idToken: 'test-id-token' });
    }
    if (url.hostname === 'firebasestorage.googleapis.com') {
      assert.equal(options.headers.Authorization, 'Firebase test-id-token');
      assert.equal(decodeURIComponent(url.pathname).split('/o/')[1], storagePath);
      return new Response(bytes);
    }
    assert.equal(options.headers.Authorization, 'Bearer test-id-token');
    const path = decodeURIComponent(url.pathname).split('/documents/')[1];
    if (path === 'users/user-one/haDevices') return Response.json({ documents: [
      { name: base + '/house', fields: fields({ name: 'The original home' }) },
    ] });
    assert.ok(path.startsWith('users/user-one/haDevices/house/'));
    if (path.endsWith('/navigation/items')) return Response.json({ documents: [
      { name: base + '/house/appData/navigation/items/floor', fields: fields(floor) },
    ] });
    if (path.endsWith('/custom_widget_names')) return Response.json({ fields: fields({ names: { 'light.kitchen': 'Kitchen ceiling' } }) });
    if (path.endsWith('/customScenes')) return Response.json({ fields: fields({ data: JSON.stringify([{ id: 'scene', title: 'Evening', token: 'discard' }]) }) });
    if (path.endsWith('/customButtons')) return Response.json({ fields: fields({ data: JSON.stringify([{ id: 'button', title: 'Lights off' }]) }) });
    return new Response(null, { status: 404 });
  };
  const session = await signInToLegacyHome('original@example.test', 'test-password', fetcher);
  assert.deepEqual(await listLegacyHomes(session, fetcher), [{ id: 'house', name: 'The original home' }]);
  const job = await stageLegacyHome({ configDir, session, homeId: 'house', fetcher });
  const raw = await readFile(join(configDir, '.storage', 'amydex-classic-migration', 'pending.json'), 'utf8');
  const staged = JSON.parse(raw);
  assert.equal(staged.job, job);
  const copy = JSON.parse(staged.payload);
  const hash = createHash('sha256').update(bytes).digest('hex');
  assert.equal(copy.photos[photo], hash);
  assert.deepEqual(await readFile(join(configDir, 'homzia', 'app_files', 'classic_import', hash)), bytes);
  assert.deepEqual(copy.data.navigation.items.floor, floor);
  assert.equal(copy.data.customWidgetNames['light.kitchen'], 'Kitchen ceiling');
  assert.equal(copy.data.customScenes.document.data[0].title, 'Evening');
  assert.equal(copy.data.customButtons.document.data[0].title, 'Lights off');
  for (const secret of ['test-id-token', 'test-password', 'discard']) assert.ok(!raw.includes(secret));
});
