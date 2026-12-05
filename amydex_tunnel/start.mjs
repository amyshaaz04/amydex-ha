import { createHash, randomBytes } from 'node:crypto';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { configureConnector, readOptional, saveConnector, startConnector, validateConnector } from './connector-installer.mjs';
import { requestHomeTunnel, savePrivate, supervisor, updateConfiguration, writeHomeConfiguration } from './home-assistant.mjs';
import { amydexDiscovery } from './discovery.mjs';
import { configureProxy, confirmProxy, inspectHome, readHomeName } from './supervisor-http.mjs';
import { requestClassicAi, startClassicAiBroker } from './classic-ai.mjs';
import { installClassicIntegration } from './install-classic.mjs';
import { startClassicBackupPanel } from './classic-backup.mjs';

const fallbackServer = 'https://amydex.amyshaaz.com';
export { configureConnector, startConnector };

async function controllerKey(file) {
  try {
    await writeFile(file,randomBytes(32).toString('hex'),{flag:'wx',mode:0o600});
  } catch(error) {
    if(error.code!=='EEXIST')throw error;
  }
  const key=await readFile(file,'utf8');
  if(!/^[a-f0-9]{64}$/.test(key))throw new Error('Could not load the private Home Assistant controller identity.');
  return key;
}

export async function configureHomeTunnel({ options, identityFile, stateFile, homeConfig,
  discover = () => amydexDiscovery.resolve(fallbackServer), inspect = inspectHome, applyProxy = configureProxy, readName = readHomeName }) {
  const code = options.site_setup_code?.trim();
  const home = await inspect(homeConfig.token);
  const fingerprint = createHash('sha256').update((code || '')+'\n'+home.port).digest('hex');
  const saved = await readOptional(stateFile);
  const identity = await readOptional(identityFile);
  let url = saved?.url;
  if (!identity || !saved || fingerprint !== saved.fingerprint) {
    // Validate configuration before creating a public route.
    const source = await readFile(homeConfig.file, 'utf8');
    updateConfiguration(source, 'https://preview.invalid',!home.modern);
    const server = await discover();
    const homeName = await readName(homeConfig.token);
    const key = await controllerKey(stateFile+'.controller-key');
    let route = await requestHomeTunnel(server,code,false,home.port,homeName,key);
    if (!route.connector && identity?.tunnelId !== route.tunnelId) {
      route = await requestHomeTunnel(server,code,true,home.port,homeName,key);
    }
    if (route.connector) {
      if (validateConnector(route.connector).tunnelId !== route.tunnelId) throw new Error('AmyDex returned a connector for a different tunnel.');
      await saveConnector(identityFile, route.connector);
    }
    url = 'https://' + route.hostname;
    await savePrivate(stateFile, JSON.stringify({fingerprint,url}));
  }
  const proxyChange = home.modern&&!home.stable?.use_x_forwarded_for ||
    home.modern&&!home.stable?.trusted_proxies?.some(proxy=>['127.0.0.1','127.0.0.1/32'].includes(proxy));
  await writeHomeConfiguration({...homeConfig,url,yamlProxy:!home.modern,deferRestart:proxyChange});
  const confirm = await applyProxy(home,homeConfig.token);
  if(confirm)await rm(homeConfig.restartMarker,{force:true});
  console.log('AmyDex remote address: ' + url);
  return confirm ? url : undefined;
}

async function start() {
  process.umask(0o077);
  const runtimeDir = await mkdtemp(join(tmpdir(), 'amydex-tunnel-'));
  process.once('exit', () => rmSync(runtimeDir, { recursive: true, force: true }));
  const identityFile = '/data/amydex-connector.json';
  const options = await readOptional('/data/options.json') || {};
  const stateFile = '/data/amydex-home.json';
  const code = options.site_setup_code?.trim() || '';
  const legacyPairing = /^[a-f0-9]{32}$/.test(code);
  let pendingConfirmation;
  let connector;
  let getBackupEnrollment;
  if (code && !legacyPairing) {
    pendingConfirmation = await configureHomeTunnel({
      options, identityFile, stateFile,
      homeConfig: {file:'/homeassistant/configuration.yaml',metadataFile:'/homeassistant/amydex-remote-access.json',
        restartMarker:'/data/amydex-restart-pending',token:process.env.SUPERVISOR_TOKEN},
    });
    getBackupEnrollment = async () => ({
      origin: await amydexDiscovery.resolve(fallbackServer),
      code,
      controllerKey: await readFile(stateFile + '.controller-key', 'utf8'),
    });
    try {
      const enrollment = {
        origin: await amydexDiscovery.resolve(fallbackServer),
        code,
        controllerKey: await readFile(stateFile + '.controller-key', 'utf8'),
      };
      const broker = await startClassicAiBroker({
        socket: '/homeassistant/.storage/amydex-classic-ai/broker.sock',
        ...enrollment,
      });
      broker.unref();
      if (options.install_classic_ai === true) {
        void requestClassicAi(enrollment).then(async response => {
          await response.body?.cancel();
          if (!response.ok) {
            throw new Error('This setup requires an active Homzia Lite Classic site enrollment.');
          }
          return installClassicIntegration({
            configDir: '/homeassistant',
            source: '/app/homzia_classic_ai',
            check: () => supervisor('check', process.env.SUPERVISOR_TOKEN),
            restart: () => supervisor('restart', process.env.SUPERVISOR_TOKEN),
          });
        }).then(installed => {
          if (installed) console.log('Homzia Lite Classic integration installed.');
        }).catch(error => console.warn('Classic AI setup: ' + error.message));
      }
    } catch {
      // Remote access stays available independently of Classic AI.
      console.warn('Could not start the local Classic AI broker.');
    }
  } else if (!code && await readOptional(stateFile)) {
    console.log('AmyDex remote access is off. Enter the site setup code to reconnect.');
    return;
  } else {
    connector = await configureConnector({inbox:'/config/connector.json',identityFile,
      options:legacyPairing?{...options,pairing_code:code}:options,runtimeDir});
  }
  try {
    const panel = await startClassicBackupPanel({
      enabled: options.classic_backups === true,
      getEnrollment: getBackupEnrollment,
      token: process.env.SUPERVISOR_TOKEN,
      stateFile: '/data/classic-backup-status.json',
    });
    panel.unref();
  } catch (error) {
    console.warn('Could not open the AmyDex backup panel: ' + error.message);
  }
  await startConnector(connector || await readOptional(identityFile), {identityFile, runtimeDir, frpc:'/usr/local/bin/frpc'});
  if(pendingConfirmation)await confirmProxy(pendingConfirmation,process.env.SUPERVISOR_TOKEN);
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  start().catch(error => {
    console.error(error.message);
    process.exitCode = 1;
  });
}
