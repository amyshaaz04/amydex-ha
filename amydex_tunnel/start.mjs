import { createHash, randomBytes } from 'node:crypto';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { pathToFileURL } from 'node:url';
import { configureConnector, readOptional, saveConnector, startConnector, validateConnector } from './connector-installer.mjs';
import { requestHomeTunnel, savePrivate, supervisor, updateConfiguration, writeHomeConfiguration } from './home-assistant.mjs';
import { amydexDiscovery, createAmyDexDiscovery } from './discovery.mjs';
import { runManagedAgent } from './managed-agent.mjs';
import { configureProxy, confirmProxy, inspectHome, proxyConfigured, readHomeName, storeCoreUrl } from './supervisor-http.mjs';
import { requestClassicAi, startClassicAiBroker } from './classic-ai.mjs';
import { installClassicIntegration } from './install-classic.mjs';
import { startClassicBackupPanel } from './classic-backup.mjs';
import { startAmyDexUpdates } from './app-updates.mjs';

async function readIngressPort(token) {
  const response = await fetch('http://supervisor/addons/self/info', {
    headers: { Authorization: 'Bearer ' + token },
    redirect: 'error',
    signal: AbortSignal.timeout(5_000),
  });
  const info = await response.json().catch(() => null);
  const port = info?.data?.ingress_port;
  if (!response.ok || !Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error('Waiting for Supervisor to assign the AmyDex sidebar port.');
  }
  return port;
}

const fallbackServer = 'https://amydex.amyshaaz.com';
export { configureConnector, startConnector };

export function classicSetupOptions(options, productId) {
  // Older AmyDex enrollments lack product metadata. The authenticated Classic
  // API checks their product before installing AI or creating any backup.
  const supported = !productId || productId === 'homzia-lite-classic';
  return {
    pushNotifications: supported && options.classic_push_notifications !== false,
    installAi: supported && options.install_classic_ai !== false,
    dailyBackups: supported && options.classic_backups !== false,
  };
}

export async function installClassicForEnrollment(productId, verifyLegacyEnrollment, install) {
  if (productId && productId !== 'homzia-lite-classic') return false;
  if (!productId) await verifyLegacyEnrollment();
  return install();
}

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
  discover = () => amydexDiscovery.resolve(fallbackServer), inspect = inspectHome,
  applyProxy = configureProxy, readName = readHomeName, startAgent = async () => {} }) {
  const code = options.site_setup_code?.trim();
  const codeFingerprint = createHash('sha256').update(code || '').digest('hex');
  const saved = await readOptional(stateFile);
  const identity = await readOptional(identityFile);
  if (identity && saved?.codeFingerprint === codeFingerprint) await startAgent(identity);
  const home = await inspect(homeConfig.token);
  const fingerprint = createHash('sha256').update((code || '') + '\n' + home.port).digest('hex');
  const homeName = await readName(homeConfig.token);
  let url = saved?.url;
  let productId = saved?.productId;
  if (!identity || !saved || fingerprint !== saved.fingerprint || homeName !== saved.homeName) {
    // Validate configuration before creating a public route.
    const source = await readFile(homeConfig.file, 'utf8');
    updateConfiguration(source, 'https://preview.invalid', !home.modern, true);
    const server = await discover();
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
    productId = route.productId;
  }
  if (saved?.fingerprint !== fingerprint || saved?.codeFingerprint !== codeFingerprint || !identity || saved?.homeName !== homeName) {
    await savePrivate(stateFile, JSON.stringify({ fingerprint, codeFingerprint, url, productId, homeName: saved?.homeName }));
  }
  await startAgent(await readOptional(identityFile));
  const pendingProxy = home.pending && !home.pending.error;
  if (pendingProxy && !proxyConfigured(home.pending)) {
    throw new Error('Finish the pending Home Assistant HTTP settings change. AmyDex will retry automatically.');
  }
  const proxyChange = home.modern && !proxyConfigured(home.config);
  if (proxyChange && !pendingProxy) await (homeConfig.callSupervisor ?? supervisor)('check', homeConfig.token);
  await writeHomeConfiguration({
    ...homeConfig, url, storeCore: storeCoreUrl, yamlProxy: !home.modern, deferRestart: proxyChange || Boolean(pendingProxy),
    alreadyValidated: proxyChange && !pendingProxy,
  });
  const confirm = await applyProxy(home, homeConfig.token);
  await savePrivate(stateFile, JSON.stringify({ fingerprint, codeFingerprint, url, productId, homeName }));
  console.log('AmyDex remote address: ' + url);
  return { pendingConfirmation: confirm ? url : undefined, productId };
}

export async function retrySetup(task, onRetry, wait = sleep) {
  let delay = 15_000;
  let lastMessage;
  for (;;) {
    try {
      return await task();
    } catch (error) {
      const blocked = ['configuration_invalid', 'site_unavailable', 'unsafe_configuration'].includes(error.code);
      const message = error.name === 'TimeoutError' || error.name === 'AbortError'
        ? 'Setup request timed out. AmyDex will retry automatically.'
        : error.message;
      onRetry({ message, state: blocked ? 'blocked' : 'retrying' }, message !== lastMessage);
      lastMessage = message;
      await wait(blocked ? Math.max(300_000, delay) : delay);
      delay = Math.min(delay * 2, 300_000);
    }
  }
}

async function start() {
  process.umask(0o077);
  const identityFile = '/data/amydex-connector.json';
  const stateFile = '/data/amydex-home.json';
  const configDir = '/homeassistant';
  const homeConfig = {
    file: join(configDir, 'configuration.yaml'),
    metadataFile: join(configDir, 'amydex-remote-access.json'),
    restartMarker: '/data/amydex-restart-pending',
    token: process.env.SUPERVISOR_TOKEN,
  };
  const frpc = '/usr/local/bin/frpc';
  let optionsError;
  const options = await readOptional('/data/options.json').catch(error => { optionsError = error; }) || {};
  const code = typeof options.site_setup_code === 'string' ? options.site_setup_code.trim() : '';
  const legacyPairing = /^[a-f0-9]{32}$/.test(code);
  let setup = { state: 'starting', message: 'Connecting AmyDex to Home Assistant…' };
  const reportRetry = (status, changed) => {
    setup = status;
    if (changed) console.warn('AmyDex setup: ' + status.message);
  };
  const panel = await retrySetup(async () => startClassicBackupPanel({
    enabled: options.classic_backups !== false,
    getSetup: () => setup,
    token: homeConfig.token,
    stateFile: '/data/classic-backup-status.json',
    configDir,
    port: await readIngressPort(homeConfig.token),
  }), reportRetry);
  if (optionsError) {
    setup = { state: 'blocked', message: 'AmyDex could not read its options. Check the setup code in AmyDex Configuration.' };
    console.warn(setup.message);
    return;
  }

  let updatesReady = false;
  const stopUpdates = startAmyDexUpdates({
    token: homeConfig.token,
    canUpdate: async () => updatesReady && !await panel.hasActiveWork(),
  });
  panel.once('close', stopUpdates);
  const runtimeDir = await mkdtemp(join(tmpdir(), 'amydex-tunnel-'));
  process.once('exit', () => rmSync(runtimeDir, { recursive: true, force: true }));
  if (!code || legacyPairing) {
    await retrySetup(async () => {
      const saved = await readOptional(stateFile);
      if (!code && (saved || !(await readOptional('/config/connector.json') || await readOptional(identityFile)))) {
        setup = { state: 'waiting', message: 'Enter your site setup code in AmyDex Configuration.' };
        return;
      }
      const connector = await configureConnector({ inbox: '/config/connector.json', identityFile,
        options: legacyPairing ? { ...options, pairing_code: code } : options });
      await startConnector(connector, { identityFile, runtimeDir, frpc });
      panel.unref();
      setup = { state: 'ready', message: 'AmyDex connector started.' };
      updatesReady = true;
    }, reportRetry);
    return;
  }

  const cache = '/data/amydex-discovery.txt';
  const directory = createAmyDexDiscovery({
    storage: {
      getItem: () => readFile(cache, 'utf8').catch(() => undefined),
      setItem: (_, value) => savePrivate(cache, value),
    },
  });
  let agent;
  let agentKey;
  const stop = async () => {
    panel.close();
    try { await agent?.stop(); }
    finally { process.exit(0); }
  };
  process.once('SIGTERM', stop);
  process.once('SIGINT', stop);
  const startAgent = async bundle => {
    const connector = validateConnector(bundle);
    const key = connector.tunnelId + connector.token;
    if (agentKey === key) return;
    await Promise.all([agent?.stop(), standby?.stop()]);
    agentKey = undefined;
    standby = undefined;
    const resolveOrigin = () => directory.resolve(connector.serverUrl);
    agent = await runManagedAgent({
      bundleFile: identityFile, stateDir: runtimeDir, frpc, handleSignals: false,
      resolveOrigin, onStandby: async enabled => {
        if (!enabled) {
          await standby?.stop();
          standby = undefined;
          return;
        }
        standby ??= await runManagedAgent({
          bundleFile: identityFile, stateDir: join(runtimeDir, 'standby'), frpc,
          handleSignals: false, resolveOrigin, standby: true,
        });
      },
    });
    agentKey = key;
  };

  const reconcileHome = async () => {
    const home = await configureHomeTunnel({
      options, identityFile, stateFile, homeConfig, startAgent,
      discover: () => directory.resolve(fallbackServer),
    });
    if (home.pendingConfirmation) {
      setup = { state: 'starting', message: 'Checking the public HTTPS route after applying proxy settings…' };
      await confirmProxy(home.pendingConfirmation, homeConfig.token);
      await rm(homeConfig.restartMarker, { force: true });
    }
    return home;
  };
  const { productId } = await retrySetup(reconcileHome, reportRetry);
  let renaming = false;
  const renameTimer = setInterval(async () => {
    if (renaming) return;
    renaming = true;
    try {
      const saved = await readOptional(stateFile);
      if (saved?.homeName !== await readHomeName(homeConfig.token)) await reconcileHome();
    } catch (error) {
      console.warn('AmyDex home name synchronization: ' + error.message);
    } finally { renaming = false; }
  }, 60_000);
  renameTimer.unref();
  panel.once('close', () => clearInterval(renameTimer));

  const readyMessage = 'AmyDex remote access is configured.';
  setup = { state: 'ready', message: readyMessage };
  if (productId && productId !== 'homzia-lite-classic') {
    updatesReady = true;
    return;
  }
  const enrollmentAt = async (waitForRefresh = true) => ({
    origin: await directory.resolve(fallbackServer, { waitForRefresh }),
    code,
    controllerKey: await readFile(stateFile + '.controller-key', 'utf8'),
  });
  const features = classicSetupOptions(options, productId);
  panel.setEnrollment(enrollmentAt);

  await retrySetup(async () => {
    const installed = await installClassicForEnrollment(
      productId,
      async () => {
        // Old enrollment records did not include a product ID. Authenticate
        // this one before enabling any Classic routes on its controller.
        const response = await requestClassicAi(await enrollmentAt());
        await response.body?.cancel();
        if (!response.ok) {
          throw Object.assign(new Error('Waiting to verify this Classic enrollment.'), { code: 'site_unavailable' });
        }
      },
      () => installClassicIntegration({
        configDir,
        source: '/app/homzia_classic_ai',
        check: () => supervisor('check', homeConfig.token),
        restart: () => supervisor('restart', homeConfig.token),
      }),
    );
    if (installed) console.log('Homzia Lite Classic integration installed.');
    setup = { state: 'ready', message: readyMessage + ' Classic shared storage is ready.' };
  }, (status, changed) => {
    setup = { ...status, message: readyMessage + ' Classic integration: ' + status.message };
    if (changed) console.warn(setup.message);
  });
  updatesReady = true;

  if (features.installAi || features.pushNotifications) {
    await retrySetup(async () => {
      const broker = await startClassicAiBroker({
        socket: join(configDir, '.storage/amydex-classic-ai/broker.sock'),
        getEnrollment: () => enrollmentAt(false),
        allowAi: features.installAi,
        allowPush: features.pushNotifications,
      });
      broker.unref();
    }, (status, changed) => {
      if (changed) console.warn('Classic AI and notifications: ' + status.message);
    });
  }

}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  start().catch(error => {
    console.error(error.message);
    process.exitCode = 1;
  });
}
