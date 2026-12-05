export const discoveryUrl = 'https://amydex-discovery.pages.dev/amydex.txt';
const managedOrigins = new Set([
  'https://amydex.amyshaaz.com',
  'https://ahxworks.homzia.space',
  'https://amydex.homzia.space',
  'https://amydex.homzia.online',
]);
const productionKey = {
  kty: 'EC', crv: 'P-256',
  x: 'p9Pvvb-E0hArQkw7JnoDTGnnfkI733PCEPFpQNqCgdg',
  y: 'cOG12rPpzXdh6Zlp4843ba-mclHdFQcNjtSvheFxxlg',
};
const storageKey = 'amydex.discovery.v1';
const maxBytes = 4096;
const encoder = new TextEncoder();
const decoder = new TextDecoder('utf-8', {fatal: true});
const decode = value => Uint8Array.from(atob(value.replaceAll('-', '+').replaceAll('_', '/')), char => char.charCodeAt(0));
const hostname = /^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

export function usesAmyDexDiscovery(origin) {
  try {
    return managedOrigins.has(new URL(origin).origin);
  } catch {
    return false;
  }
}

async function readDocument(response) {
  if (!response.ok || !response.body) throw new Error('AmyDex discovery is unavailable.');
  const reader = response.body.getReader();
  const data = new Uint8Array(maxBytes);
  let size = 0;
  try {
    while (true) {
      const {done, value} = await reader.read();
      if (done) return decoder.decode(data.subarray(0, size)).trim();
      if (size + value.byteLength > maxBytes) throw new Error('AmyDex discovery is too large.');
      data.set(value, size);
      size += value.byteLength;
    }
  } finally {
    await reader.cancel().catch(() => {});
  }
}

export function createAmyDexDiscovery({key = productionKey, fetcher = (...args) => fetch(...args),
  clock = Date.now, storage} = {}) {
  let current;
  let pending;
  let refreshAfter = 0;
  let verificationKey;

  async function accept(token) {
    if (!token || token.length > maxBytes) return false;
    const parts = /^([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]{86})$/.exec(token);
    if (!parts) return false;
    const [, payload, signature] = parts;
    verificationKey ??= crypto.subtle.importKey('jwk', key, {name: 'ECDSA', namedCurve: 'P-256'}, false, ['verify']);
    const verified = await crypto.subtle.verify({name: 'ECDSA', hash: 'SHA-256'},
      await verificationKey, decode(signature), encoder.encode(payload));
    if (!verified) return false;
    const {v, origin, revision} = JSON.parse(decoder.decode(decode(payload)));
    const url = new URL(origin);
    if (v !== 'amydex-discovery-1' || origin !== url.origin || url.protocol !== 'https:' || url.port ||
        !hostname.test(url.hostname) || !Number.isSafeInteger(revision) || revision < 1 ||
        (current && revision <= current.revision)) return false;
    current = {origin, revision};
    return true;
  }

  async function readCache() {
    try {
      const cache = storage ?? (key === productionKey ? globalThis.localStorage : undefined);
      await accept(await cache?.getItem(storageKey));
      return cache;
    } catch {
      return undefined;
    }
  }

  async function refresh() {
    const cache = await readCache();
    try {
      const response = await fetcher(discoveryUrl, {credentials: 'omit', redirect: 'error',
        signal: AbortSignal.timeout(4000)});
      const token = await readDocument(response);
      await readCache();
      if (await accept(token)) await cache?.setItem(storageKey, token);
    } catch {
      // Continue with the last verified address, or the configured fallback.
    }
  }

  return {
    async resolve(fallback, { waitForRefresh = true } = {}) {
      if (!pending && clock() >= refreshAfter) {
        refreshAfter = clock() + 30_000;
        pending = refresh().finally(() => { pending = undefined; });
      }
      if (waitForRefresh) await pending;
      return current?.origin ?? fallback;
    },
  };
}

export const amydexDiscovery = createAmyDexDiscovery();
