import assert from 'node:assert/strict';
import { lstat, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { installClassicIntegration } from '../amydex_tunnel/install-classic.mjs';
import { classicSetupOptions, installClassicForEnrollment } from '../amydex_tunnel/start.mjs';
import { requestHomeTunnel } from '../amydex_tunnel/home-assistant.mjs';

test('a Classic setup code defaults to AI and daily backups, with explicit opt-outs', () => {
  const classic = 'homzia-lite-classic';
  assert.deepEqual(classicSetupOptions({}, classic), { pushNotifications: true, installAi: true, dailyBackups: true });
  assert.deepEqual(classicSetupOptions({ install_classic_ai: false, classic_backups: false, classic_push_notifications: false }, classic),
    { pushNotifications: false, installAi: false, dailyBackups: false });
  assert.deepEqual(classicSetupOptions({ install_classic_ai: true, classic_backups: true }, 'homzia-lite'),
    { pushNotifications: false, installAi: false, dailyBackups: false });
});

test('enrollment supplies the product before enabling Classic features', async t => {
  t.mock.method(globalThis, 'fetch', async () => Response.json({
    hostname: 'sample-home-homzialiteclassic.example.com', tunnelId: 'a'.repeat(24),
  }, { headers: { 'X-AmyDex-Product': 'homzia-lite' } }));
  const code = 'adr_remote_aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.' + 'b'.repeat(43);
  const route = await requestHomeTunnel('https://amy.example.com', code, false, 8123, 'Sample Home', 'c'.repeat(64));
  assert.equal(route.productId, 'homzia-lite');
  assert.deepEqual(classicSetupOptions({}, route.productId), { pushNotifications: false, installAi: false, dailyBackups: false });
});

test('enrolled Classic storage installs without optional services or a cloud preflight', async () => {
  let installs = 0;
  const install = async () => { installs++; return true; };
  const verifyLegacy = async () => { throw new Error('AmyDex unavailable'); };
  assert.equal(await installClassicForEnrollment('homzia-lite-classic', verifyLegacy, install), true);
  assert.equal(await installClassicForEnrollment('homzia-lite', verifyLegacy, install), false);
  await assert.rejects(installClassicForEnrollment(undefined, verifyLegacy, install), /unavailable/);
  assert.equal(await installClassicForEnrollment(undefined, async () => {}, install), true);
  assert.equal(installs, 2);
});

test('Classic setup preserves YAML, installs once and rolls back failed upgrades', async t => {
  const root = await mkdtemp(join(tmpdir(), 'classic-install-'));
  t.after(() => rm(root, {recursive: true, force: true}));
  const configDir = join(root, 'config');
  const source = join(root, 'source');
  await mkdir(configDir);
  await mkdir(source);
  const configuration = join(configDir, 'configuration.yaml');
  const destination = join(configDir, 'custom_components/homzia_classic_ai');
  const original = '# Original\nautomation: !include automations.yaml\n';
  await writeFile(configuration, original);
  await writeFile(join(source, 'manifest.json'), '{"version":"1.0.1"}');

  let restarts = 0;
  const request = {
    configDir, source,
    check: async () => {},
    restart: async () => { restarts++; },
  };
  await assert.rejects(
    installClassicIntegration({...request, check: async () => { throw new Error('invalid'); }}),
    /invalid/,
  );
  assert.equal(await readFile(configuration, 'utf8'), original);
  await assert.rejects(lstat(destination), {code: 'ENOENT'});
  assert.equal(await installClassicIntegration(request), true);
  assert.equal(await installClassicIntegration(request), false);
  assert.equal(restarts, 1);
  assert.equal(await readFile(configuration, 'utf8'), original + '\nhomzia_classic_ai:\n');

  await writeFile(join(source, 'manifest.json'), '{"version":"1.0.2"}');
  await assert.rejects(
    installClassicIntegration({...request, restart: async () => { throw new Error('restart unavailable'); }}),
    /restart unavailable/,
  );
  assert.equal(await readFile(join(destination, 'manifest.json'), 'utf8'), '{"version":"1.0.1"}');
});
