// Managed Home Assistant runner based on AmyDex infrastructure/connector/agent.mjs.
import {readFileSync,writeFileSync,mkdirSync,renameSync,existsSync} from 'node:fs';
import {spawn,execFileSync} from 'node:child_process';
import {createHash,randomBytes} from 'node:crypto';
import {createServer} from 'node:net';
import path from 'node:path';
import {openBridge} from './bridges.mjs';
function validManagedOrigin(value){
 try {
  const url=new URL(value);
  return url.protocol==='https:'&&(value===url.origin||value===url.origin+'/');
 } catch {return false;}
}
export function localConfig(config,caPath,port,password){
 const pinned=config.replace(/^transport\.tls\.trustedCaFile = .*$/m,'transport.tls.trustedCaFile = '+JSON.stringify(caPath));
 return `webServer.addr = "127.0.0.1"\nwebServer.port = ${port}\nwebServer.user = "remotedex"\nwebServer.password = ${JSON.stringify(password)}\n`+pinned;
}
export async function runManagedAgent({bundleFile,frpc,stateDir,resolveOrigin,interval=10000,fetcher=fetch,handleSignals=true}){
 process.umask(0o077);
 const bundle=JSON.parse(readFileSync(bundleFile,'utf8'));
 if(bundle.version!==2||!/^[a-f0-9]{24}$/.test(bundle.tunnelId)||!/^[a-f0-9]{64}$/.test(bundle.token))throw Error('Invalid RemoteDex connector file');
 mkdirSync(stateDir,{recursive:true,mode:0o700});
 const configFile=path.join(stateDir,'frpc.toml'),caFile=path.join(stateDir,'ca.crt'),password=randomBytes(24).toString('hex');
 const port=await new Promise((resolve,reject)=>{const server=createServer();server.on('error',reject);server.listen(0,'127.0.0.1',()=>{const p=server.address().port;server.close(()=>resolve(p));});});
 let child,revision='',globalRevision='',stopped=false,connected=false,authorized=false,denialLogged=false,timer,failures=0,restartAt=0;
 const bridges=new Map();
 const auth={Authorization:'Bearer '+bundle.tunnelId+'.'+bundle.token,'Content-Type':'application/json'};
 const stopChild=async()=>{connected=false;const current=child;child=null;if(!current)return;await new Promise(resolve=>{let done=false;const finish=()=>{if(done)return;done=true;clearTimeout(kill);resolve();};const kill=setTimeout(()=>{current.kill('SIGKILL');finish();},4000);current.once('exit',finish);current.kill('SIGTERM');});};
 const start=()=>{
  if(stopped||!authorized||child||Date.now()<restartAt)return;
  const current=spawn(frpc,['-c',configFile],{stdio:['ignore','pipe','pipe'],windowsHide:true});child=current;
  const output=bytes=>{if(child!==current)return;const text=bytes.toString();if(/login to server success/.test(text))connected=true;if(/connect to server error|login.*failed/.test(text))connected=false;};
  current.stdout.on('data',output);current.stderr.on('data',output);
  current.on('error',()=>{if(child===current)child=null;connected=false;restartAt=Date.now()+5000;console.error('Connector executable could not start. Check its installation.');});
  current.on('exit',()=>{if(child===current){child=null;connected=false;restartAt=Date.now()+5000;}});
 };
 const request=(origin,endpoint,options={})=>fetcher(new URL('/api/agent/'+endpoint,origin),{
  ...options,headers:{...auth,Connection:'close'},redirect:'error',signal:AbortSignal.timeout(12000),
 });
 const deny=async()=>{
  authorized=false;
  await stopChild();
  if(!denialLogged)console.warn('AmyDex did not authorize the connector. Waiting for the next check.');
  denialLogged=true;
 };
 const synchronize=async()=>{
  const origin=await resolveOrigin();
  if(!validManagedOrigin(origin))throw Error('The AmyDex HTTPS address is unavailable.');
  if(stopped)return;
  const response=await request(origin,'config');
  if(response.status===401||response.status===403){await response.body?.cancel();await deny();return;}
  if(!response.ok){await response.body?.cancel();throw Error('Configuration server unavailable');}
  const remote=await response.json();
  if(stopped)return;
  if(typeof remote.config!=='string'||typeof remote.ca!=='string'||remote.config.length>1024*1024)throw Error('Invalid configuration response');
  const assigned=remote.routes||[];
  for(const [id,bridge] of bridges){const route=assigned.find(r=>r.id===id);if(!route||route.target!==bridge.target){bridge.close();bridges.delete(id);}}
  for(const route of assigned.filter(r=>new URL(r.target).protocol!=='http:'))if(!bridges.has(route.id))bridges.set(route.id,{...await openBridge(route),target:route.target});
  let remoteConfig=remote.config;
  for(const [id,bridge] of bridges)remoteConfig=remoteConfig.replace('localPort = '+JSON.stringify('bridge:'+id),'localPort = '+bridge.port);
  const next=createHash('sha256').update(remoteConfig+remote.ca).digest('hex');
  if(next!==revision){
   const nextGlobal=createHash('sha256').update(remoteConfig.split('[[proxies]]')[0].trim()+remote.ca).digest('hex');
   const config=localConfig(remoteConfig,caFile,port,password);
   writeFileSync(caFile+'.tmp',remote.ca,{mode:0o600});
   writeFileSync(configFile+'.tmp',localConfig(remoteConfig,caFile+'.tmp',port,password),{mode:0o600});
   execFileSync(frpc,['verify','-c',configFile+'.tmp'],{stdio:'ignore',timeout:15000,windowsHide:true});
   writeFileSync(configFile+'.tmp',config,{mode:0o600});
   renameSync(caFile+'.tmp',caFile);
   renameSync(configFile+'.tmp',configFile);
   authorized=true;
   if(child&&globalRevision&&globalRevision!==nextGlobal){await stopChild();start();}
   else if(child){try{execFileSync(frpc,['reload','-c',configFile],{stdio:'ignore',timeout:15000,windowsHide:true});console.log('Tunnel routes updated.');}catch{await stopChild();start();}}
   else start();
   revision=next;globalRevision=nextGlobal;console.log('Tunnel configuration synchronized.');
  }else {authorized=true;start();}
  if(stopped)return;
  const heartbeat=await request(origin,'heartbeat',{method:'POST',body:JSON.stringify({connected,platform:process.platform,version:'0.5.0'})});
  await heartbeat.body?.cancel();
  if(heartbeat.status===401||heartbeat.status===403){await deny();return;}
  if(!heartbeat.ok)throw Error('AmyDex did not receive the connector heartbeat.');
  denialLogged=false;
  failures=0;
 };
 const loop=async()=>{if(stopped)return;try{await synchronize();}catch{failures++;if(failures===1||failures%12===0)console.error('Cannot synchronize with RemoteDex; retrying.');if(existsSync(configFile))start();}if(!stopped)timer=setTimeout(loop,interval);};
 const stop=async()=>{if(stopped)return;stopped=true;clearTimeout(timer);
  process.removeListener('SIGTERM',stop);process.removeListener('SIGINT',stop);
  await stopChild();for(const bridge of bridges.values())bridge.close();bridges.clear();
 };
 if(handleSignals){process.once('SIGTERM',stop);process.once('SIGINT',stop);}
 await loop();return {stop};
}
