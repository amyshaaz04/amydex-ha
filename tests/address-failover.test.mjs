import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as wait } from 'node:timers/promises';
import test from 'node:test';
import { createAmyDexDiscovery, discoveryUrl } from '../amydex_tunnel/discovery.mjs';
import { runManagedAgent } from '../amydex_tunnel/managed-agent.mjs';

test('signed address updates survive a restart and reject stale and invalid responses', async () => {
  const keys = await crypto.subtle.generateKey(
    { name: 'ECDSA', namedCurve: 'P-256' }, true, ['sign', 'verify'],
  );
  const key = await crypto.subtle.exportKey('jwk', keys.publicKey);
  const sign = async (origin, revision) => {
    const payload = Buffer.from(JSON.stringify({ v: 'amydex-discovery-1', origin, revision })).toString('base64url');
    const signature = await crypto.subtle.sign({ name: 'ECDSA', hash: 'SHA-256' }, keys.privateKey, Buffer.from(payload));
    return payload + '.' + Buffer.from(signature).toString('base64url');
  };
  const old = await sign('https://old.example.com', 1);
  const moved = await sign('https://new.example.com', 2);
  let clock = 0, document = old, cached;
  const options = {
    key, clock: () => clock,
    storage: {
      async getItem() { return cached; },
      async setItem(_, value) { cached = value; },
    },
    fetcher: async (url, init) => {
      assert.equal(url, discoveryUrl);
      assert.equal(init.credentials, 'omit');
      return new Response(document);
    },
  };
  const running = createAmyDexDiscovery(options);
  assert.equal(await running.resolve('fallback'), 'https://old.example.com');
  document = moved;
  clock += 31000;
  assert.equal(await running.resolve('fallback'), 'https://new.example.com');
  assert.equal(cached, moved);
  document = old;
  const restarted = createAmyDexDiscovery(options);
  assert.equal(await restarted.resolve('fallback'), 'https://new.example.com');
  document = (await sign('https://invalid.example.com', 3)).split('.')[0] + '.' + moved.split('.')[1];
  clock += 31000;
  assert.equal(await restarted.resolve('fallback'), 'https://new.example.com');
});

async function until(predicate) {
  for (let attempt = 0; attempt < 100; attempt++) {
    if (await predicate()) return;
    await wait(25);
  }
  assert.fail('The connector did not reach the expected state');
}

test('the running connector follows a signed-origin change and switches FRP gateways with the same identity', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'amydex-move-'));
  const bundleFile = join(directory, 'connector.json');
  const frpc = join(directory, 'frpc-fixture');
  const stateDir = join(directory, 'runtime');
  const runningFile = join(directory, 'running.log');
  const tunnelId = 'a'.repeat(24), token = 'b'.repeat(64);
  const savedBundle = JSON.stringify({ version: 2, tunnelId, token, serverUrl: 'https://old.example.com' });
  await writeFile(bundleFile, savedBundle);
  await writeFile(frpc, `#!/usr/bin/env node
const { appendFileSync, readFileSync } = require('node:fs');
const args = process.argv.slice(2);
if (args[0] === '-c') {
  const address = /^serverAddr = "([^"]+)"/m.exec(readFileSync(args[1], 'utf8'))[1];
  appendFileSync(${JSON.stringify(runningFile)}, address + '\\n');
  console.log('login to server success');
  setInterval(() => {}, 200);
}
`, { mode: 0o700 });
  let origin = 'https://old.example.com', ip = '192.0.2.2';
  const visited = [];
  let accepts = true;
  const runner = await runManagedAgent({
    bundleFile, stateDir, frpc, interval: 25,
    resolveOrigin: async () => origin,
    fetcher: async (url, options) => {
      assert.equal(options.headers.Authorization, 'Bearer ' + tunnelId + '.' + token);
      assert.equal(options.redirect, 'error');
      assert.equal(options.headers.Connection, 'close');
      visited.push(url.origin + url.pathname);
      if (!accepts) return new Response(null, { status: 401 });
      if (url.pathname.endsWith('/heartbeat')) return Response.json({ ok: true });
      return Response.json({
        config: 'serverAddr = "' + ip + '"\n[[proxies]]\nname = "home"\n',
        ca: 'fixture-ca', routes: [],
      });
    },
  });
  t.after(async () => {
    await runner.stop();
    await rm(directory, { recursive: true, force: true });
  });
  const launched = async () => readFile(runningFile, 'utf8').catch(() => '');
  await until(async () => (await launched()).includes('192.0.2.2'));
  origin = 'https://new.example.com';
  await until(() => visited.includes(origin + '/api/agent/heartbeat'));
  assert.equal((await launched()).trim(), '192.0.2.2');
  ip = '198.51.100.3';
  await until(async () => (await launched()).includes(ip));
  assert.equal(await readFile(bundleFile, 'utf8'), savedBundle);
  accepts = false;
  const oldCount = visited.length;
  await until(() => visited.length >= oldCount + 3);
  ip = '203.0.113.4';
  accepts = true;
  await until(async () => (await launched()).includes(ip));
  assert.ok(visited.every(url => url.includes('/api/agent/')));
});
