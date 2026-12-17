import { createHash, randomBytes } from 'node:crypto';
import { mkdir, readFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { savePrivate } from './home-assistant.mjs';

const config = JSON.parse(await readFile(new URL('./classic-firebase-config.json', import.meta.url), 'utf8'));
const sections = [
  'navigation', 'floors', 'floor_pages', 'areas', 'area_pages',
  'pages', 'custom_pages', 'customScenes', 'customButtons',
];
const sensitive = new Set([
  'password', 'token', 'accesstoken', 'refreshtoken', 'credential',
  'credentials', 'apikey', 'secret', 'clientsecret', 'fcmtoken',
]);
const digest = value => createHash('sha256').update(value).digest('hex');
const idPattern = /^[^/\u0000-\u001f]{1,200}$/;
const photoPrefix = 'homzia-storage-photo:';
const photoLimit = 12 * 1024 * 1024;

function record(fields = {}) {
  return Object.fromEntries(Object.entries(fields).flatMap(([key, value]) =>
    sensitive.has(key.toLowerCase().replace(/[^a-z]/g, '')) ? [] : [[key, firestoreValue(value)]]));
}

function firestoreValue(value) {
  if ('mapValue' in value) return record(value.mapValue.fields);
  if ('arrayValue' in value) return (value.arrayValue.values ?? []).map(firestoreValue);
  if ('timestampValue' in value) return { __timestamp: value.timestampValue };
  if ('integerValue' in value) return Number(value.integerValue);
  for (const type of ['booleanValue', 'doubleValue', 'stringValue', 'nullValue']) {
    if (type in value) return value[type];
  }
  throw new MigrationError('An older data field has an unsupported format. No layout was changed.');
}

class MigrationError extends Error {}

async function request(url, options, fetcher) {
  return fetcher(new URL(url), { ...options, redirect: 'error', signal: AbortSignal.timeout(30_000) });
}

function stable(value) {
  if (Array.isArray(value)) return value.map(stable);
  if (value === null || typeof value !== 'object') return value;
  return Object.fromEntries(Object.keys(value).sort().map(key => [key, stable(value[key])]));
}

export async function signInToLegacyHome(email, password, fetcher = fetch) {
  const authUrl = new URL('https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword');
  authUrl.searchParams.set('key', config.apiKey);
  const response = await request(authUrl, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password, returnSecureToken: true }),
  }, fetcher);
  const user = await response.json().catch(() => ({}));
  if (!response.ok || !idPattern.test(user.localId ?? '') || typeof user.idToken !== 'string') {
    throw new MigrationError('Could not sign in to the previous account. Check its email and password.');
  }
  return { uid: user.localId, token: user.idToken };
}

async function firestore(session, path, fetcher, list = false) {
  const url = new URL('https://firestore.googleapis.com/v1/projects/' + config.project +
    '/databases/(default)/documents/' + path.map(encodeURIComponent).join('/'));
  const documents = [];
  for (let page = 0; page < 20; page++) {
    const response = await request(url, { headers: { Authorization: 'Bearer ' + session.token } }, fetcher);
    if (response.status === 404) return list ? [] : null;
    if (!response.ok) throw new MigrationError('Could not read the previous home from Firebase.');
    const body = await response.json();
    if (!list) return record(body.fields);
    for (const doc of body.documents ?? []) {
      const id = doc.name.split('/').at(-1);
      if (idPattern.test(id)) documents.push([id, record(doc.fields)]);
    }
    if (!body.nextPageToken) return documents;
    url.searchParams.set('pageToken', body.nextPageToken);
  }
  throw new MigrationError('This home exceeds the migration document limit.');
}

export async function listLegacyHomes(session, fetcher = fetch) {
  const homes = await firestore(session, ['users', session.uid, 'haDevices'], fetcher, true);
  if (!homes.length) throw new MigrationError('This previous account has no saved homes.');
  return homes.map(([id, home]) => ({ id, name: String(home.name || home.hostname || id) }));
}

async function readLayout(session, homeId, fetcher) {
  const home = ['users', session.uid, 'haDevices', homeId];
  const groups = await Promise.all(sections.map(async section => {
    const path = [...home, 'appData', section];
    const [document, items] = await Promise.all([
      firestore(session, path, fetcher),
      firestore(session, [...path, 'items'], fetcher, true),
    ]);
    if (typeof document?.data === 'string') {
      try { document.data = JSON.parse(document.data, (key, value) =>
        sensitive.has(key.toLowerCase().replace(/[^a-z]/g, '')) ? undefined : value); }
      catch { throw new MigrationError('The previous home contains unreadable layout data. No layout was changed.'); }
    }
    return [section, { ...(document ? { document } : {}), items: Object.fromEntries(items) }];
  }));
  const widgetNames = await firestore(session, [...home, 'settings', 'custom_widget_names'], fetcher);
  return Object.fromEntries([...groups, ['customWidgetNames', widgetNames?.names ?? {}]]);
}

function rows(group, deleted = {}) {
  const byId = new Map();
  for (const [id, item] of Object.entries(group.items)) {
    if (deleted[id] !== true) byId.set(id, { ...item, id });
  }
  for (const [index, item] of (Array.isArray(group.document?.data) ? group.document.data : []).entries()) {
    const id = item?.id ?? index;
    if (item && typeof item === 'object' && deleted[id] !== true && !byId.has(id)) byId.set(id, item);
  }
  return [...byId.values()];
}

function photoReferences(data) {
  const references = new Set();
  const deleted = data.navigation.document?.deletedItemIds ?? {};
  const layout = new Map();
  for (const section of sections.slice(0, 7)) {
    for (const row of rows(data[section], { ...data[section].document?.deletedItemIds, ...deleted })) {
      const prior = layout.get(row.id);
      if (!prior || (!Array.isArray(prior.areas) && Array.isArray(row.areas))) {
        layout.set(row.id ?? Symbol(), { ...row, ...prior, areas: prior?.areas ?? row.areas });
      }
    }
  }
  const walk = row => {
    if (deleted[row?.id] === true) return;
    if (typeof row?.photoPreset === 'string') {
      if (row.photoPreset.startsWith(photoPrefix)) references.add(row.photoPreset);
      else if (row.photoPreset.startsWith('homzia-photo:')) {
        throw new MigrationError('A room photo only exists on the original phone. Replace that photo before importing this home.');
      }
    }
    if (Array.isArray(row?.areas)) row.areas.forEach(walk);
  };
  for (const row of layout.values()) walk(row);
  if (!layout.size && !rows(data.customScenes).length && !rows(data.customButtons).length &&
      !Object.keys(data.customWidgetNames).length) {
    throw new MigrationError('This previous home has no synced Classic layout to migrate.');
  }
  return references;
}

async function downloadPhoto(session, homeId, reference, fetcher) {
  const path = decodeURIComponent(reference.slice(photoPrefix.length).split('|')[0]);
  const parts = path.split('/');
  if (parts.length !== 8 || parts[0] !== 'users' || parts[1] !== session.uid ||
      parts[2] !== 'haDevices' || parts[3] !== encodeURIComponent(homeId) || parts[4] !== 'areaPhotos' ||
      parts.some(part => !part || part === '.' || part === '..') ||
      !/^[a-f0-9-]{36}\.png$/.test(parts.at(-1))) {
    throw new MigrationError('A room photo does not belong to this account and home.');
  }
  const url = 'https://firebasestorage.googleapis.com/v0/b/' + config.bucket + '/o/' + encodeURIComponent(path) + '?alt=media';
  const response = await request(url, { headers: { Authorization: 'Firebase ' + session.token } }, fetcher);
  if (!response.ok || !response.body) throw new MigrationError('Could not download an original room photo.');
  const chunks = [];
  let size = 0;
  for await (const chunk of response.body) {
    size += chunk.length;
    if (size > photoLimit) throw new MigrationError('A room photo is too large to migrate.');
    chunks.push(chunk);
  }
  if (!size) throw new MigrationError('An original room photo was empty.');
  return Buffer.concat(chunks);
}

export async function stageLegacyHome({ configDir, session, homeId, fetcher = fetch, report = () => {} }) {
  const directory = join(configDir, '.storage', 'amydex-classic-migration');
  const photoDir = join(configDir, 'homzia', 'app_files', 'classic_import');
  await mkdir(directory, { recursive: true, mode: 0o700 });
  const job = randomBytes(16).toString('hex');
  const photoFiles = new Map();
  report('Reading the original floors, areas and widgets…');
  const data = await readLayout(session, homeId, fetcher);
  const photos = {};
  const references = [...photoReferences(data)];
  if (references.length > 512) throw new MigrationError('This home exceeds the migration photo limit.');
  let total = 0;
  for (const [index, reference] of references.entries()) {
    report('Copying room photos (' + (index + 1) + ' of ' + references.length + ')…');
    const bytes = await downloadPhoto(session, homeId, reference, fetcher);
    total += bytes.length;
    if (total > 256 * 1024 * 1024) throw new MigrationError('This home exceeds the migration photo size limit.');
    const hash = digest(bytes);
    photos[reference] = hash;
    photoFiles.set(hash, bytes);
  }
  const fingerprint = JSON.stringify(stable(data));
  if (fingerprint !== JSON.stringify(stable(await readLayout(session, homeId, fetcher)))) {
    throw new MigrationError('The previous home changed during the copy. Start migration again.');
  }
  const copy = { data, photos };
  const payload = JSON.stringify(stable(copy));
  if (Buffer.byteLength(payload) > 16 * 1024 * 1024) {
    throw new MigrationError('This home exceeds the migration layout size limit.');
  }
  await mkdir(photoDir, { recursive: true, mode: 0o700 });
  for (const [hash, bytes] of photoFiles) await savePrivate(join(photoDir, hash), bytes);
  const copyId = digest(session.uid + ':' + homeId + ':' + digest(payload));
  await rm(join(directory, 'result.json'), { force: true });
  await savePrivate(join(directory, 'pending.json'), JSON.stringify({ job, copyId, checksum: digest(payload), payload }));
  return job;
}

export const migrationError = error =>
  error instanceof MigrationError ? error.message : 'Could not complete the migration. Check your connection and try again.';

export function createMigrationPanel(configDir) {
  const attempts = new Map();
  let progress = null;
  let job = null;
  let busy = false;

  const result = async () => {
    try {
      return JSON.parse(await readFile(join(configDir, '.storage', 'amydex-classic-migration', 'result.json'), 'utf8'));
    } catch {
      return null;
    }
  };
  const queued = async () => {
    try {
      const value = JSON.parse(await readFile(join(configDir, '.storage', 'amydex-classic-migration', 'pending.json'), 'utf8'));
      return typeof value.job === 'string' ? value.job : null;
    } catch {
      return null;
    }
  };
  const json = (response, status, body) => {
    response.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8' }).end(JSON.stringify(body));
  };
  const handle = async (request, response, authorized) => {
    if (!authorized) return json(response, 403, { error: 'Open AmyDex as a Home Assistant administrator.' });
    if (request.method === 'GET') {
      const receipt = await result();
      const pending = await queued();
      if (!busy && pending) return json(response, 200, { busy: true, progress: 'Waiting for Home Assistant to verify the copy…' });
      if (!busy && receipt && (!job || receipt.job === job || receipt.state === 'invalid')) {
        return json(response, 200, receipt.state === 'complete'
          ? { complete: true, progress: 'Migration complete. The shared layout is ready in Classic.' }
          : { error: receipt.state === 'registry'
            ? 'The controller could not apply the imported floor or area names. Check for conflicting names and try again.'
            : 'Home Assistant could not verify the copy. The existing layout was preserved.' });
      }
      return json(response, 200, { busy, progress });
    }
    if (request.method !== 'POST' || !request.headers['content-type']?.startsWith('application/json')) {
      return json(response, 405, { error: 'Unsupported migration request.' });
    }
    let size = 0;
    const chunks = [];
    for await (const chunk of request) {
      size += chunk.length;
      if (size > 4096) return json(response, 413, { error: 'The migration request is too large.' });
      chunks.push(chunk);
    }
    try {
      const input = JSON.parse(Buffer.concat(chunks).toString('utf8'));
      if (input.action === 'discover') {
        for (const [key, attempt] of attempts) {
          if (attempt.expires <= Date.now()) attempts.delete(key);
        }
        if (attempts.size >= 8) return json(response, 429, { error: 'Wait for another migration sign-in to expire.' });
        if (typeof input.email !== 'string' || !input.email.includes('@') ||
            typeof input.password !== 'string' || !input.password || input.password.length > 512) {
          return json(response, 400, { error: 'Enter your previous account email and password.' });
        }
        const session = await signInToLegacyHome(input.email.trim(), input.password);
        const homes = await listLegacyHomes(session);
        const key = randomBytes(24).toString('hex');
        attempts.set(key, { session, homes: new Set(homes.map(home => home.id)), expires: Date.now() + 300_000 });
        setTimeout(() => attempts.delete(key), 300_000).unref();
        return json(response, 200, { key, homes });
      }
      const attempt = attempts.get(input.key);
      if (input.action !== 'migrate' || !attempt || attempt.expires <= Date.now() || !attempt.homes.has(input.home)) {
        return json(response, 400, { error: 'Sign in to the previous account and select one of its homes.' });
      }
      if (busy) return json(response, 409, { error: 'A migration is already running.' });
      busy = true;
      try {
        if (await queued()) return json(response, 409, { error: 'Home Assistant is still applying the previous copy.' });
        attempts.delete(input.key);
        job = null;
        const report = message => { progress = message; };
        job = await stageLegacyHome({ configDir, session: attempt.session, homeId: input.home, report });
        return json(response, 202, { queued: true });
      } finally {
        busy = false;
        progress = null;
      }
    } catch (error) {
      return json(response, 400, { error: migrationError(error) });
    }
  };
  handle.hasActiveWork = async () => busy || Boolean(await queued());
  return handle;
}
