import { isLoopbackProxy, loopbackProxy } from './home-assistant.mjs';

const unavailable = message => Object.assign(new Error(message), { code: 'core_unavailable' });

async function socketCommand(path, token, type, fields) {
  const ws = new WebSocket('ws://supervisor' + path);
  try {
    return await new Promise((resolve,reject)=>{
      const deadline = AbortSignal.timeout(10000);
      deadline.addEventListener('abort',()=>reject(unavailable('Home Assistant configuration API timed out.')),{once:true});
      ws.addEventListener('error',()=>reject(unavailable('Home Assistant configuration API is unavailable.')));
      ws.addEventListener('close',()=>reject(unavailable('Home Assistant disconnected from its configuration API.')));
      ws.addEventListener('message',event=>{
        let msg;
        try { msg = JSON.parse(event.data); }
        catch {
          reject(unavailable('Home Assistant returned an invalid configuration API response.'));
          return;
        }
        if(msg.type==='auth_required')ws.send(JSON.stringify({type:'auth',access_token:token}));
        if(msg.type==='auth_ok')ws.send(JSON.stringify({id:1,type,...fields}));
        if(msg.type==='auth_invalid')reject(new Error('AmyDex Tunnel could not authenticate to Home Assistant.'));
        if(msg.type==='result'&&msg.id===1){
          if(msg.success)resolve(msg.result);
          else reject(Object.assign(new Error(msg.error?.message||'Home Assistant rejected its HTTP configuration.'),{code:msg.error?.code}));
        }
      });
    });
  } finally {
    ws.close();
  }
}

let socketPath = '/core/websocket';

async function command(token, type, fields = {}) {
  try {
    return await socketCommand(socketPath, token, type, fields);
  } catch (error) {
    if (type !== 'http/config' || error.code !== 'core_unavailable') throw error;
    const alternate = socketPath === '/core/websocket' ? '/core/api/websocket' : '/core/websocket';
    try {
      const result = await socketCommand(alternate, token, type, fields);
      socketPath = alternate;
      return result;
    } catch (fallback) {
      if (fallback.code !== 'core_unavailable') socketPath = alternate;
      throw fallback;
    }
  }
}

export async function readCoreConfig(token) {
  const result=await fetch('http://supervisor/core/api/config',{
    headers:{Authorization:'Bearer '+token},redirect:'error',signal:AbortSignal.timeout(10000),
  });
  if (!result.ok) throw unavailable('Home Assistant is still starting or its API is unavailable.');
  return result.json();
}

export async function updateCoreSettings(token, settings) {
  return command(token, "config/core/update", settings);
}

export async function requestCoreService(token, domain, service, service_data) {
  return command(token, "call_service", {domain, service, service_data});
}

export async function storeCoreUrl(token, url) {
  const config = await readCoreConfig(token);
  if (config.config_source !== 'yaml' && config.external_url === url) return;
  await command(token, 'config/core/update', { external_url: url });
}

export async function readHomeName(token) {
  const config = await readCoreConfig(token);
  const name=typeof config.location_name==='string'?config.location_name.trim():'';
  if (!name) throw new Error('Set your home name in Home Assistant Settings → System → General.');
  return name;
}

export const proxyConfigured = config => config?.use_x_forwarded_for===true &&
  config.trusted_proxies?.some(isLoopbackProxy);

export async function inspectHome(token) {
  if(!token)throw new Error('Home Assistant Supervisor credentials are unavailable.');
  let state;
  try {
    state=await command(token,'http/config');
  } catch(error) {
    if(error.code!=='unknown_command')throw error;
    const reply=await fetch('http://supervisor/core/info',{headers:{Authorization:'Bearer '+token},
      redirect:'error',signal:AbortSignal.timeout(10000)});
    const {data}=await reply.json();
    if(!reply.ok||!Number.isInteger(data?.port))throw new Error('Could not detect the Home Assistant HTTP port.');
    if(data.ssl)throw new Error('The local Home Assistant listener must use HTTP.');
    return {port:data.port,modern:false};
  }
  const active = state.active_config_type;
  const config = active === 'pending' ? state.pending : active === 'default' ? state.default : state.stable;
  if(!Number.isInteger(config?.server_port))throw new Error('Could not detect the Home Assistant HTTP port.');
  if(config.ssl_certificate||config.ssl_key)throw new Error('The local Home Assistant listener must use HTTP.');
  return {
    port: config.server_port, modern: true, config, active,
    pending: state.pending, stable: state.stable,
  };
}

export async function configureProxy(home,token) {
  if (!home.modern) return false;
  if (home.pending && !home.pending.error) {
    if (proxyConfigured(home.pending)) return true;
    throw new Error('Finish the pending Home Assistant HTTP settings change. AmyDex will retry automatically.');
  }
  if (proxyConfigured(home.config)) return false;
  const {created_at,error,error_message,...config}=home.config;
  const trusted = config.trusted_proxies ?? [];
  await command(token, 'http/config/configure', {
    config: {
      ...config, use_x_forwarded_for: true,
      trusted_proxies: trusted.some(isLoopbackProxy) ? trusted : [...trusted, loopbackProxy],
    },
  });
  return true;
}

export async function confirmProxy(url,token) {
  for(let attempt=0;attempt<40;attempt++){
    try {
      const result=await fetch(url+'/auth/providers',{redirect:'error',signal:AbortSignal.timeout(3000)});
      const login = result.ok ? await result.json() : null;
      if (Array.isArray(login) || Array.isArray(login?.providers)) {
        const current=await inspectHome(token);
        if (current.active !== 'pending' && proxyConfigured(current.config)) return true;
        if (current.active === 'pending' && proxyConfigured(current.pending) && !current.pending.error) {
          await command(token,'http/config/promote');
          return true;
        }
      }
    }catch{/* Wait for Core and the public HTTPS route to become available. */}
    await new Promise(resolve=>setTimeout(resolve,2500));
  }
  throw new Error('Waiting for the HTTPS route to confirm the Home Assistant proxy settings.');
}
