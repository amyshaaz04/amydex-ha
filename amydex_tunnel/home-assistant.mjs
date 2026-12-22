import { randomUUID } from 'node:crypto';
import { lstat, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { isAlias, isMap, isScalar, isSeq, parseDocument } from 'yaml';
import { httpsOrigin } from './connector-installer.mjs';

export const loopbackProxy = '127.0.0.1/32';
export const isLoopbackProxy = value => value === loopbackProxy || value === '127.0.0.1';

export async function savePrivate(file, value, mode = 0o600) {
  const pending = join(dirname(file), '.amydex-' + randomUUID());
  try {
    await writeFile(pending, value, { mode, flag: 'wx' });
    await rename(pending, file);
  } finally {
    await rm(pending, { force: true });
  }
}

function section(document, key) {
  if (!document.has(key)) document.set(key, document.createNode({}));
  const result = document.get(key, true);
  if (!isMap(result) || result.tag || result.anchor || result.has('<<')) {
    throw new Error('AmyDex needs a plain ' + key + ' section in configuration.yaml. Existing YAML was preserved.');
  }
  return result;
}

export function updateConfiguration(source, url, yamlProxy=true, storage=false) {
  const document = parseDocument(source);
  if (document.errors.length || (document.contents && (!isMap(document.contents) || document.contents.tag || document.has('<<')))) {
    throw new Error('AmyDex could not safely update configuration.yaml.');
  }
  if (!document.contents) document.contents = document.createNode({});
  const home = document.has('homeassistant') || !storage ? section(document, 'homeassistant') : null;
  const external = home?.get('external_url', true);
  if (storage && home) {
    // Core's supported config update API stores all active home settings.
    // Remove only the corresponding YAML overrides after that save succeeds.
    const fields = ['name', 'latitude', 'longitude', 'elevation', 'unit_system',
      'time_zone', 'country', 'currency', 'language', 'radius', 'internal_url', 'external_url'];
    for (const field of fields) {
      const node = home.get(field, true);
      if (node && (!isScalar(node) || node.tag || node.anchor)) {
        throw new Error('AmyDex cannot migrate an indirect Home Information setting automatically.');
      }
      home.delete(field);
    }
    if (!home.items.length) document.delete('homeassistant');
  }
  if (external && (isAlias(external) || !isScalar(external) || external.tag)) throw new Error('AmyDex could not safely update the external URL.');
  if (!yamlProxy) {
    if (storage) return document.toString({lineWidth:0});
    if (external?.value===url) return source;
    home.set('external_url',url);
    return document.toString({lineWidth:0});
  }
  const http = section(document, 'http');
  if (http.has('ssl_certificate') || http.has('ssl_key')) {
    throw new Error('AmyDex Tunnel requires an HTTP listener on the configured local port. Public traffic uses HTTPS.');
  }
  const proxy = http.get('trusted_proxies', true);
  const forwarded = http.get('use_x_forwarded_for', true);
  if ((proxy && (!isSeq(proxy) || proxy.tag || proxy.anchor)) || [forwarded, external].some(node=>node&&(isAlias(node)||!isScalar(node)||node.tag))) {
    throw new Error('AmyDex could not safely update included or indirect HTTP and URL settings.');
  }
  const trusted = proxy?.items.some(item=>isScalar(item)&&isLoopbackProxy(item.value));
  if (!storage && trusted && forwarded?.value===true && external?.value===url) return source;
  if (!trusted) {
    if (proxy) proxy.add(loopbackProxy);
    else http.set('trusted_proxies', document.createNode([loopbackProxy]));
  }
  http.set('use_x_forwarded_for', true);
  if (!storage) home.set('external_url', url);
  return document.toString({ lineWidth: 0 });
}

export async function supervisor(action, token, fetcher = fetch) {
  if (!token) throw new Error('The add-on could not access Home Assistant Supervisor.');
  const answer = await fetcher(new URL('/core/' + action, 'http://supervisor'), {
    method: 'POST', headers: { Authorization: 'Bearer ' + token },
    redirect: 'error', signal: AbortSignal.timeout(120000),
  });
  const result = await answer.json().catch(()=>null);
  if (!answer.ok || result?.result !== 'ok') {
    if (answer.status === 503 || /supervisor is not ready|system is not ready/i.test(result?.message || '')) {
      throw Object.assign(new Error('Home Assistant Supervisor is busy or starting. AmyDex will retry when it is ready.'), {
        code: 'supervisor_unavailable',
      });
    }
    const invalid = action === 'check' && [400, 422].includes(answer.status) &&
      /invalid config|configuration errors|error loading|testing configuration|failed config/i.test(result?.message || '');
    if (invalid) {
      // The raw validation output can include customer secrets and local paths.
      throw Object.assign(new Error('Home Assistant rejected its configuration. See Settings → System → Logs for the validation details. AmyDex will retry automatically.'), {
        code: 'configuration_invalid',
      });
    }
    throw new Error(action === 'check'
      ? 'Home Assistant Supervisor could not run the configuration check. AmyDex will retry automatically.'
      : 'Home Assistant Supervisor could not restart Core. AmyDex will retry automatically.');
  }
}

export async function writeHomeConfiguration({
  file, metadataFile, restartMarker, url, token, yamlProxy = true, deferRestart = false,
  alreadyValidated = false, callSupervisor = supervisor, storeCore,
}) {
  const info = await lstat(file);
  if (!info.isFile()) throw new Error('AmyDex needs configuration.yaml to be a regular file.');
  const original = await readFile(file, 'utf8');
  const updated = updateConfiguration(original, url,yamlProxy,Boolean(storeCore));
  if (storeCore) await storeCore(token, url);
  if (updated !== original) {
    if (!alreadyValidated) await callSupervisor('check', token);
    const mode = info.mode & 0o777;
    if (await readFile(file, 'utf8') !== original) throw new Error('Home Assistant configuration changed during setup. AmyDex will retry automatically.');
    await savePrivate(restartMarker, url);
    await savePrivate(file, updated, mode);
    try {
      await callSupervisor('check', token);
    } catch (error) {
      if (await readFile(file, 'utf8') === updated) await savePrivate(file, original, mode);
      await rm(restartMarker, {force: true});
      throw error;
    }
  }
  await savePrivate(metadataFile, JSON.stringify({version: 1, external_url: url}, null, 2) + '\n', 0o644);
  const pending = await readFile(restartMarker, 'utf8').catch(error=>{
    if(error.code==='ENOENT') return null;
    throw error;
  });
  if (pending === url && !deferRestart) {
    // A previous run may have stopped after writing YAML and before validating it.
    if (updated === original) await callSupervisor('check', token);
    await callSupervisor('restart', token);
    await rm(restartMarker, {force: true});
  }
}

export async function requestHomeTunnel(server, credential, replaceConnector, port, homeName, controllerKey) {
  if (!httpsOrigin(server) ||
      !/^adr_remote_[a-f0-9-]{36}\.[A-Za-z0-9_-]{43}$/.test(credential || '')) {
    throw new Error('Enter a site setup code from AmyDex.');
  }
  const response = await fetch(new URL('/api/v1/remote-access',server), {
    method: 'POST', headers: {Authorization:'Bearer '+credential,'Content-Type':'application/json'},
    body: JSON.stringify({homeAssistant:true,replaceConnector,homeAssistantPort:port,homeName,controllerKey}), redirect: 'error', signal: AbortSignal.timeout(50000),
  });
  const result = await response.json();
  if (!response.ok) {
    if(response.status===401||response.status===403)throw new Error('AmyDex rejected this site setup code. Check it or create a fresh one.');
    if([400,409].includes(response.status) && typeof result.error==='string')throw new Error(result.error);
    throw new Error('AmyDex could not set up remote access. Check the connection and try again.');
  }
  if (!/^[a-f0-9]{24}$/.test(result.tunnelId) ||
      !/^[a-z0-9][a-z0-9-]*-homzialiteclassic\.(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/.test(result.hostname)) {
    throw new Error('AmyDex did not return a Homzia Lite Classic address.');
  }
  return { ...result, productId: response.headers.get('x-amydex-product') || undefined };
}
