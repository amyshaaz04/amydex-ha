import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { get } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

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
  const read = () => new Promise((resolve, reject) => {
    get({ socketPath: socket, path: '/credentials' }, response => {
      let body = '';
      response.setEncoding('utf8');
      response.on('data', part => { body += part; });
      response.on('end', () => resolve(JSON.parse(body)));
      response.on('error', reject);
    }).on('error', reject);
  });
  try {
    assert.deepEqual(await read(), { credentials: [{ provider: 'gemini', key: 'test-key' }] });
    enabled = false;
    assert.deepEqual(await read(), { credentials: [] });
    enabled = true;
    origin = 'https://workspace-new.example.org';
    assert.deepEqual(await read(), { credentials: [{ provider: 'gemini', key: 'test-key' }] });
    assert.deepEqual(visited, ['https://amydex.example.com', 'https://amydex.example.com', origin]);
  } finally {
    await new Promise(resolve => server.close(resolve));
    await rm(directory, { recursive: true, force: true });
  }
});
