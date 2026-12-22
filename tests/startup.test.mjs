import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { startClassicBackupPanel } from '../amydex_tunnel/classic-backup.mjs';
import { supervisor, writeHomeConfiguration, updateConfiguration } from '../amydex_tunnel/home-assistant.mjs';
import { configureHomeTunnel, retrySetup } from '../amydex_tunnel/start.mjs';
import { configureProxy, confirmProxy, inspectHome } from '../amydex_tunnel/supervisor-http.mjs';

test('the sidebar remains available while Core starts and while its configuration is blocked', async t => {
  let status = { state: 'starting', message: 'Starting' };
  const panel = await startClassicBackupPanel({
    enabled: true, getSetup: () => status, ingressAddress: '127.0.0.1', port: 0, stateFile: '/nonexistent',
  });
  t.after(() => panel.close());
  const base = 'http://127.0.0.1:' + panel.address().port;
  let attempts = 0;
  const delays = [];
  await retrySetup(async () => {
    if (++attempts <= 2) throw new Error('Core API unavailable');
    if (attempts === 3) throw Object.assign(new Error('Core configuration invalid'), { code: 'configuration_invalid' });
    status = { state: 'ready', message: 'Controller configured' };
  }, (current, changed) => {
    status = current;
    assert.equal(changed, attempts !== 2);
  }, async delay => {
    delays.push(delay);
    const response = await fetch(base + '/status');
    assert.equal(response.status, 200);
    const body = await response.json();
    assert.deepEqual(body.setup, status);
    assert.equal(body.configured, false);
    assert.match(await (await fetch(base)).text(), /Controller setup/);
  });
  assert.deepEqual(delays, [15_000, 30_000, 300_000]);
  assert.equal((await (await fetch(base + '/status')).json()).setup.state, 'ready');
});

test('Supervisor distinguishes invalid configuration from a blocked check and withholds config output', async () => {
  const reply = (status, message) => async () => Response.json({ result: 'error', message }, { status });
  await assert.rejects(supervisor('check', 'token', reply(400, 'Invalid config for example: secret-value')),
    error => error.code === 'configuration_invalid' && !error.message.includes('secret-value'));
  await assert.rejects(supervisor('check', 'token', reply(503, 'Core starting')),
    error => error.code === 'supervisor_unavailable' && /will retry/.test(error.message));
  await assert.rejects(supervisor('restart', 'token', reply(400, 'System is not ready with state: setup')),
    { code: 'supervisor_unavailable' });
});

test('checks before staging, rolls back a rejected edit, and only restarts after both checks pass', async t => {
  const root = await mkdtemp(join(tmpdir(), 'amydex-home-config-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const original = 'default_config:\nhttp:\n  trusted_proxies:\n    - 172.30.33.0/24\n';
  const file = join(root, 'configuration.yaml');
  const options = {
    file, metadataFile: join(root, 'remote-access.json'), restartMarker: join(root, 'restart'),
    url: 'https://fixture.example.com',
  };
  await writeFile(file, original);
  await assert.rejects(writeHomeConfiguration({
    ...options, callSupervisor: async () => {
      assert.equal(await readFile(file, 'utf8'), original);
      throw new Error('existing config is invalid');
    },
  }), /existing config/);
  await assert.rejects(writeHomeConfiguration({
    ...options, callSupervisor: async action => {
      assert.equal(action, 'check');
      if ((await readFile(file, 'utf8')).includes(options.url)) throw new Error('edit is invalid');
    },
  }), /edit is invalid/);
  assert.equal(await readFile(file, 'utf8'), original);
  await assert.rejects(readFile(options.restartMarker), { code: 'ENOENT' });
  const actions = [];
  await writeHomeConfiguration({ ...options, callSupervisor: async action => actions.push(action) });
  assert.deepEqual(actions, ['check', 'check', 'restart']);
  assert.match(await readFile(file, 'utf8'), /172\.30\.33\.0\/24/);
  assert.match(await readFile(file, 'utf8'), /127\.0\.0\.1\/32/);
  actions.length = 0;
  await writeHomeConfiguration({ ...options, callSupervisor: async action => actions.push(action) });
  assert.deepEqual(actions, []);
});

test('an enrolled connector can start before the Core configuration API recovers', async t => {
  const root = await mkdtemp(join(tmpdir(), 'amydex-existing-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const stateFile = join(root, 'state.json');
  const identityFile = join(root, 'identity.json');
  const hash = value => createHash('sha256').update(value).digest('hex');
  await writeFile(stateFile, JSON.stringify({ codeFingerprint: hash('existing-code') }));
  await writeFile(identityFile, JSON.stringify({ tunnelId: 'existing-tunnel' }));
  const calls = [];
  await assert.rejects(configureHomeTunnel({
    stateFile, identityFile, options: { site_setup_code: 'existing-code' }, homeConfig: {},
    startAgent: async identity => calls.push(identity.tunnelId),
    inspect: async () => { throw new Error('API down'); },
  }), /API down/);
  assert.deepEqual(calls, ['existing-tunnel']);
  await assert.rejects(configureHomeTunnel({
    stateFile, identityFile, options: { site_setup_code: 'different-code' }, homeConfig: {},
    startAgent: async () => assert.fail('An old tunnel should not start for a different code'),
    inspect: async () => { throw new Error('API down'); },
  }), /API down/);
});

test('Core HTTP configuration distinguishes an older API from an outage and uses the working websocket path', async t => {
  let stage = 'outage';
  const paths = [];
  const stable = { use_x_forwarded_for: false, server_port: 8123, trusted_proxies: ['172.30.33.0/24'] };
  const configurations = [];
  const promotions = [];
  class TestSocket extends EventTarget {
    constructor(url) {
      super();
      this.path = new URL(url).pathname;
      paths.push(this.path);
      queueMicrotask(() => {
        if (stage === 'outage' || this.path === '/core/websocket') this.dispatchEvent(new Event('error'));
        else this.receive({ type: 'auth_required' });
      });
    }
    receive(message) {
      this.dispatchEvent(new MessageEvent('message', { data: JSON.stringify(message) }));
    }
    send(payload) {
      const message = JSON.parse(payload);
      if (message.type === 'auth') this.receive({ type: 'auth_ok' });
      else if (stage === 'legacy') this.receive({
        id: message.id, type: 'result', success: false, error: { code: 'unknown_command' },
      });
      else {
        if (message.type === 'http/config/configure') configurations.push(message.config);
        if (message.type === 'http/config/promote') promotions.push(message.type);
        const pending = stage === 'trial' ? configurations[0] : null;
        this.receive({
          id: message.id, type: 'result', success: true,
          result: { stable, pending, default: { ...stable, server_port: 80 },
            active_config_type: pending ? 'pending' : stage === 'default' ? 'default' : 'stable' },
        });
      }
    }
    close() {}
  }
  const previous = globalThis.WebSocket;
  globalThis.WebSocket = TestSocket;
  t.after(() => { globalThis.WebSocket = previous; });
  let infoCalls = 0;
  let login = [];
  t.mock.method(globalThis, 'fetch', async url => {
    if (new URL(url).pathname === '/auth/providers') return Response.json(login);
    infoCalls++;
    return Response.json({ data: { port: 8124, ssl: false } });
  });
  await assert.rejects(inspectHome('token'), { code: 'core_unavailable' });
  assert.equal(infoCalls, 0);
  stage = 'legacy';
  assert.deepEqual(await inspectHome('token'), { port: 8124, modern: false });
  assert.equal(infoCalls, 1);
  stage = 'modern';
  const home = await inspectHome('token');
  assert.equal(home.modern, true);
  assert.equal(await configureProxy(home, 'token'), true);
  assert.deepEqual(paths.slice(-2), ['/core/api/websocket', '/core/api/websocket']);
  assert.deepEqual(configurations[0], {
    ...stable, use_x_forwarded_for: true, trusted_proxies: ['172.30.33.0/24', '127.0.0.1/32'],
  });
  stable.trusted_proxies.push('127.0.0.1');
  stage = 'default';
  const defaults = await inspectHome('token');
  assert.equal(defaults.port, 80);
  assert.equal(await configureProxy(defaults, 'token'), true);
  assert.deepEqual(configurations[1].trusted_proxies, ['172.30.33.0/24', '127.0.0.1']);
  stage = 'trial';
  assert.equal(await confirmProxy('https://fixture.example.com', 'token'), true);
  login = { providers: [{ type: 'homeassistant' }], preselect_remember_me: true };
  assert.equal(await confirmProxy('https://fixture.example.com', 'token'), true);
  assert.equal(promotions.length, 2);
});

test('storage-backed configuration releases the UI while retaining unrelated YAML', () => {
  const original = 'homeassistant:\n  name: GK Office\n  external_url: https://old.example.test\n  latitude: 28.1\n  packages: !include_dir_named packages\nhttp:\n  trusted_proxies:\n    - 172.30.33.0/24\n';
  const updated = updateConfiguration(original, 'https://new.example.test', true, true);
  assert.doesNotMatch(updated, /external_url|latitude|name: GK Office/);
  assert.match(updated, /packages: !include_dir_named packages/);
  assert.match(updated, /127\.0\.0\.1\/32/);
});
