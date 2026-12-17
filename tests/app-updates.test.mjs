import assert from 'node:assert/strict';
import { test } from 'node:test';
import { checkAmyDexUpdate } from '../amydex_tunnel/app-updates.mjs';

const slug = '7114bc5e_amydex_tunnel';
const installed = {
  slug, auto_update: true, available: true, detached: false,
  version: '1.5.5', version_latest: '1.5.5', update_available: false,
};

function environment({
  status = installed, release = '1.5.6', breaking = '', storeVersion = release,
  canUpdate = async () => true, backup = { slug: 'saved-backup' }, backups = [],
} = {}) {
  const calls = [];
  let refreshed = false;
  const success = data => Response.json({ result: 'ok', data });
  const fetcher = async (url, init) => {
    if (url.startsWith('https:')) {
      calls.push('release');
      assert.equal(init.headers, undefined);
      return new Response(`slug: amydex_tunnel\nversion: "${release}"\n${breaking}`);
    }
    assert.equal(init.headers.Authorization, 'Bearer local-token');
    const path = new URL(url).pathname;
    calls.push(path);
    switch (path) {
      case '/addons/self/info':
        return success(refreshed ? {
          ...status, version_latest: storeVersion, update_available: true,
        } : status);
      case '/store/reload':
        refreshed = true;
        return success({});
      case '/backups':
        return success({ backups });
      case '/backups/new/partial':
        assert.deepEqual(JSON.parse(init.body).addons, [slug]);
        return success(backup);
      case '/addons/' + slug + '/update':
        assert.deepEqual(JSON.parse(init.body), { version: release });
        return success({});
      default:
        throw new Error('Unexpected Supervisor request: ' + path);
    }
  };
  return { calls, run: () => checkAmyDexUpdate({ token: 'local-token', canUpdate, fetcher, log() {} }) };
}

test('refreshes Supervisor, backs up only AmyDex and requests the verified version', async () => {
  const { calls, run } = environment();
  assert.equal(await run(), true);
  assert.deepEqual(calls, [
    '/addons/self/info', 'release', '/store/reload', '/addons/self/info', '/backups',
    '/backups/new/partial', '/addons/self/info', '/addons/' + slug + '/update',
  ]);
});

test('respects Home Assistant’s Auto update switch and skips active work', async () => {
  const disabled = environment({ status: { ...installed, auto_update: false } });
  assert.equal(await disabled.run(), false);
  assert.deepEqual(disabled.calls, ['/addons/self/info']);
  const busy = environment({ canUpdate: async () => false });
  assert.equal(await busy.run(), false);
  assert.deepEqual(busy.calls, []);
});

test('holds breaking releases and declines when Supervisor sees a different version', async () => {
  const breaking = environment({ breaking: 'breaking_versions: ["1.5.6"]' });
  assert.equal(await breaking.run(), false);
  assert.deepEqual(breaking.calls, ['/addons/self/info', 'release']);
  const mismatch = environment({ storeVersion: '1.5.7' });
  assert.equal(await mismatch.run(), false);
  assert.ok(!mismatch.calls.includes('/backups'));
});

test('requires a confirmed backup and preserves the same backup on retry', async () => {
  const failed = environment({ backup: {} });
  await assert.rejects(failed.run(), /did not confirm the pre-update backup/);
  assert.ok(!failed.calls.includes('/addons/' + slug + '/update'));
  const retry = environment({ backups: [{ name: 'AmyDex before managed update 1.5.5 to 1.5.6', type: 'partial' }] });
  assert.equal(await retry.run(), true);
  assert.ok(!retry.calls.includes('/backups/new/partial'));
});
