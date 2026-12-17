import { parse } from 'yaml';

const slug = '7114bc5e_amydex_tunnel';
const releaseManifest = 'https://raw.githubusercontent.com/amyshaaz04/amydex-ha/main/amydex_tunnel/config.yaml';
const checkInterval = 5 * 60_000;
const versionPattern = /^\d{1,6}\.\d{1,6}\.\d{1,6}$/;

function compareVersions(left, right) {
  const a = left.split('.').map(Number);
  const b = right.split('.').map(Number);
  return a[0] - b[0] || a[1] - b[1] || a[2] - b[2];
}

export async function checkAmyDexUpdate({ token, canUpdate, fetcher = fetch, log = console.log }) {
  if (!token || !await canUpdate()) return false;

  async function supervisor(path, { method = 'GET', body, timeout = 30_000 } = {}) {
    const response = await fetcher('http://supervisor' + path, {
      method,
      headers: {
        Authorization: 'Bearer ' + token,
        ...(body && { 'Content-Type': 'application/json' }),
      },
      body: body && JSON.stringify(body),
      redirect: 'error',
      signal: AbortSignal.timeout(timeout),
    });
    const result = await response.json().catch(() => null);
    if (!response.ok || result?.result !== 'ok') {
      throw new Error('Supervisor could not complete ' + path + ' (HTTP ' + response.status + ').');
    }
    return result.data;
  }

  const readSelf = () => supervisor('/addons/self/info');
  const installed = await readSelf();
  if (installed?.slug !== slug || installed.auto_update !== true ||
      !versionPattern.test(installed.version ?? '')) return false;

  // GitHub is a release hint only. Supervisor still resolves and installs the package.
  const response = await fetcher(releaseManifest, {
    redirect: 'error', cache: 'no-cache', signal: AbortSignal.timeout(10_000),
  });
  if (!response.ok) throw new Error('Could not check the AmyDex release (HTTP ' + response.status + ').');
  const manifest = parse(await response.text());
  const target = manifest?.version;
  if (manifest?.slug !== 'amydex_tunnel' || !versionPattern.test(target ?? '') ||
      compareVersions(target, installed.version) <= 0 ||
      (manifest.stage ?? 'stable') !== 'stable') return false;
  const breaking = manifest.breaking_versions ?? [];
  if (!Array.isArray(breaking) || breaking.some(version =>
    !versionPattern.test(version) ||
    (compareVersions(version, installed.version) > 0 && compareVersions(version, target) <= 0))) return false;

  const eligible = info => info?.slug === slug && info.auto_update === true &&
    info.version === installed.version && info.version_latest === target &&
    info.available === true && !info.detached && info.update_available === true;
  let current = installed;
  if (installed.version_latest !== target) {
    await supervisor('/store/reload', { method: 'POST', timeout: 120_000 });
    current = await readSelf();
  }
  if (!eligible(current) || !await canUpdate()) return false;

  const name = `AmyDex before managed update ${installed.version} to ${target}`;
  const inventory = await supervisor('/backups');
  if (!Array.isArray(inventory?.backups)) throw new Error('Supervisor did not return the backup inventory.');
  if (!inventory.backups.some(backup => backup.name === name && backup.type === 'partial')) {
    const backup = await supervisor('/backups/new/partial', {
      method: 'POST', body: { name, addons: [slug], location: null }, timeout: 180_000,
    });
    if (!backup?.slug) throw new Error('Supervisor did not confirm the pre-update backup.');
  }

  if (!eligible(await readSelf()) || !await canUpdate()) return false;
  log('AmyDex automatic update requested for ' + target + '.');
  await supervisor('/addons/' + slug + '/update', {
    method: 'POST', body: { version: target }, timeout: 300_000,
  });
  return true;
}

export function startAmyDexUpdates(options) {
  let timer;
  let stopped = false;
  const schedule = wait => {
    timer = setTimeout(async () => {
      if (stopped) return;
      let next = checkInterval;
      try {
        await checkAmyDexUpdate(options);
      } catch (error) {
        console.warn('AmyDex automatic update: ' + error.message);
        next = 3 * checkInterval;
      }
      if (!stopped) schedule(next);
    }, wait);
    timer.unref();
  };
  schedule(30_000 + Math.random() * checkInterval);
  return () => {
    stopped = true;
    clearTimeout(timer);
  };
}
