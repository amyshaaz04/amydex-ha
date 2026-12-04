import assert from 'node:assert/strict';
import { lstat, mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { installClassicIntegration } from '../amydex_tunnel/install-classic.mjs';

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
