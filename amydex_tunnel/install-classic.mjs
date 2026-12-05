import { cp, lstat, mkdir, mkdtemp, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { isMap, parseDocument } from 'yaml';
import { savePrivate } from './home-assistant.mjs';

const domain = 'homzia_classic_ai';
const marker = '.amydex-managed';

export async function installClassicIntegration({ configDir, source, check, restart }) {
  const configuration = join(configDir, 'configuration.yaml');
  const components = join(configDir, 'custom_components');
  const destination = join(components, domain);
  const version = JSON.parse(await readFile(join(source, 'manifest.json'), 'utf8')).version;
  const existing = await lstat(destination).catch(error => {
    if (error.code !== 'ENOENT') throw error;
    return null;
  });
  if (existing && !existing.isDirectory()) throw new Error('The Classic integration path is in use.');
  const installed = existing
    ? await readFile(join(destination, marker), 'utf8').catch(() => null)
    : null;
  if (existing && installed === null) {
    throw new Error('Classic AI has a manually installed integration. It was preserved.');
  }
  const info = await lstat(configuration);
  if (!info.isFile()) throw new Error('Classic AI needs a regular configuration.yaml file.');
  const original = await readFile(configuration, 'utf8');
  const parsed = parseDocument(original);
  if (parsed.errors.length || (parsed.contents && !isMap(parsed.contents))) {
    throw new Error('Classic AI could not read configuration.yaml safely.');
  }
  const updated = parsed.has(domain) ? original : original.trimEnd() + '\n\n' + domain + ':\n';
  if (installed === version && updated === original) return false;

  await check();
  await mkdir(components, { recursive: true });
  const stage = await mkdtemp(join(configDir, '.amydex-classic-'));
  const backup = join(stage, 'previous');
  const next = join(stage, domain);
  let previousMoved = false;
  let applied = false;
  let keepStage = false;
  try {
    await cp(source, next, { recursive: true, errorOnExist: true });
    await writeFile(join(next, marker), version, { flag: 'wx' });
    if (existing) {
      await rename(destination, backup);
      previousMoved = true;
    }
    await rename(next, destination);
    applied = true;
    const mode = info.mode & 0o777;
    if (updated !== original) {
      if (await readFile(configuration, 'utf8') !== original) {
        throw new Error('Controller configuration changed during setup. AmyDex will retry automatically.');
      }
      await savePrivate(configuration, updated, mode);
    }
    try {
      await check();
      await restart();
    } catch (error) {
      if (updated !== original && await readFile(configuration, 'utf8') === updated) {
        await savePrivate(configuration, original, mode);
      }
      throw error;
    }
    return true;
  } catch (error) {
    keepStage = true;
    if (applied) await rename(destination, next);
    if (previousMoved) await rename(backup, destination);
    keepStage = false;
    throw error;
  } finally {
    if (!keepStage) await rm(stage, { recursive: true, force: true });
  }
}
