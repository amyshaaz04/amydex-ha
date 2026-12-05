import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { get } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { setTimeout as sleep } from 'node:timers/promises';

import { startClassicAiBroker } from '../amydex_tunnel/classic-ai.mjs';

test('the private broker follows the site switch without retaining keys', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'amydex-ai-'));
  const socket = join(directory, 'private', 'broker.sock');
  let enabled = true;
  let origin = 'https://amydex.example.com';
  const visited = [];
  const server = await startClassicAiBroker({
    socket,
    getEnrollment: async () => ({
      origin, code: 'test-enrollment', controllerKey: 'test-controller-key',
    }),
    fetcher: async (url, options) => {
      assert.equal(url.pathname, '/api/v1/classic-tunnel-ai');
      visited.push(url.origin);
      assert.equal(options.headers.Authorization, 'Bearer test-enrollment');
      assert.deepEqual(JSON.parse(options.body), { controllerKey: 'test-controller-key' });
      return Response.json({ credentials: enabled ? [{ provider: 'gemini', key: 'test-key' }] : [] });
    },
  });
  const read = (path = '/credentials') => new Promise((resolve, reject) => {
    get({ socketPath: socket, path }, response => {
      let body = '';
      response.setEncoding('utf8');
      response.on('data', part => { body += part; });
      response.on('end', () => resolve(JSON.parse(body)));
      response.on('error', reject);
    }).on('error', reject);
  });
  try {
    assert.deepEqual(await read(), { credentials: [{ provider: 'gemini', key: 'test-key' }] });
    assert.deepEqual(await read('/status'), { enabled: true });
    enabled = false;
    assert.deepEqual(await read(), { credentials: [] });
    assert.deepEqual(await read('/status'), { enabled: false });
    enabled = true;
    origin = 'https://workspace-new.example.org';
    assert.deepEqual(await read(), { credentials: [{ provider: 'gemini', key: 'test-key' }] });
    assert.deepEqual(visited, ['https://amydex.example.com', 'https://amydex.example.com', origin]);
  } finally {
    await new Promise(resolve => server.close(resolve));
    await rm(directory, { recursive: true, force: true });
  }
});

test('the availability probe returns while a slower policy request is still pending', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'amydex-ai-slow-'));
  const socket = join(directory, 'private', 'broker.sock');
  let requested = 0;
  const server = await startClassicAiBroker({
    socket,
    getEnrollment: async () => ({
      origin: 'https://amydex.example.com', code: 'test-enrollment', controllerKey: 'test-controller-key',
    }),
    fetcher: async (_url, { signal }) => {
      requested++;
      await sleep(2100, undefined, { signal });
      return Response.json({ credentials: [{ provider: 'gemini', key: 'test-key' }] });
    },
  });
  t.after(async () => {
    await new Promise(resolve => server.close(resolve));
    await rm(directory, { recursive: true, force: true });
  });
  const read = path => new Promise((resolve, reject) => {
    get({ socketPath: socket, path }, async response => {
      try { resolve(JSON.parse(Buffer.concat(await Array.fromAsync(response)).toString())); }
      catch (error) { reject(error); }
    }).on('error', reject);
  });
  assert.deepEqual(await read('/status'), { enabled: false });
  assert.equal(requested, 1);
  assert.deepEqual(await read('/credentials'), { credentials: [{ provider: 'gemini', key: 'test-key' }] });
  assert.equal(requested, 1);
  assert.deepEqual(await read('/status'), { enabled: true });
});
