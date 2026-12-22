import { createWriteStream, openAsBlob } from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Readable, Transform } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import { readCoreConfig, updateCoreSettings, requestCoreService } from './supervisor-http.mjs';

export function startControllerManagement({ token, enrollment, panel, fetcher = fetch,
  readConfig = readCoreConfig, updateSettings = updateCoreSettings, callService = requestCoreService,
  interval = 15000, initialDelay = 5000 }) {
  let stopped = false, busy = false, timer;
  let result;
  async function supervisor(path, method = 'GET', payload, timeout = 30_000) {
    const reply = await fetcher('http://supervisor' + path, {
      method, headers: { Authorization: 'Bearer ' + token, ...(payload && {'Content-Type':'application/json'}) },
      body: payload && JSON.stringify(payload), redirect: 'error', signal: AbortSignal.timeout(timeout),
    });
    const value = await reply.json().catch(() => null);
    if (!reply.ok || value?.result !== 'ok') throw new Error('Supervisor operation failed (HTTP ' + reply.status + ').');
    return value.data;
  }
  async function report(data) {
    const {origin,code,controllerKey} = await enrollment();
    const reply = await fetcher(new URL('/api/v1/classic-controller-management', origin), {
      method:'POST', headers:{Authorization:'Bearer '+code,'Content-Type':'application/json'},
      body: JSON.stringify({controllerKey,...data}), redirect:'error', signal:AbortSignal.timeout(15_000),
    });
    if (!reply.ok) throw new Error('Controller management request failed (HTTP '+reply.status+').');
    return reply.json();
  }
  async function snapshot() {
    const [core,addon,info,host,backups] = await Promise.all([
      readConfig(token), supervisor('/addons/self/info'), supervisor('/core/info'),
      supervisor('/host/info').catch(()=>({})), supervisor('/backups').catch(()=>({})),
    ]);
    const fields = ['location_name','latitude','longitude','elevation','radius','country','currency','language','time_zone','external_url','version','state'];
    const current = Object.fromEntries(fields.filter(key=>core[key]!=null).map(key=>[key,core[key]]));
    return {...current,amydex_version:addon.version,latest_amydex:addon.version_latest,
      latest_core:info.version_latest,disk_free:host.disk_free,
      backups:(backups.backups||[]).filter(row=>row.type==='full').slice(0,40).map(({slug,name,date,type,protected:locked})=>({slug,name,date,type,protected:locked}))};
  }
  async function importCloudBackup() {
    const {origin,code,controllerKey}=await enrollment();
    const directory=await mkdtemp(join(tmpdir(),'amydex-managed-restore-'));
    try {
      const reply=await fetcher(new URL('/api/v1/classic-backup',origin),{
        headers:{Authorization:'Bearer '+code,'X-Classic-Controller-Key':controllerKey},
        redirect:'error',signal:AbortSignal.timeout(900000),
      });
      if(!reply.ok||!reply.body)throw new Error('Latest cloud backup is unavailable.');
      const file=join(directory,'latest.tar');let size=0;
      const limit=new Transform({transform(chunk,_encoding,next){
        size+=chunk.length;
        if(size>16*1024**3)next(new Error('Backup exceeds the controller restore limit.'));
        else next(null,chunk);
      }});
      await pipeline(Readable.fromWeb(reply.body),limit,createWriteStream(file,{mode:0o600}));
      const form=new FormData();form.set('file',await openAsBlob(file),'latest.tar');
      const uploaded=await fetcher('http://supervisor/backups/new/upload',{
        method:'POST',headers:{Authorization:'Bearer '+token},body:form,
        redirect:'error',signal:AbortSignal.timeout(900000),
      });
      const result=await uploaded.json().catch(()=>null);
      if(!uploaded.ok||result?.result!=='ok'||!result.data?.slug)throw new Error('Supervisor could not import the cloud backup.');
      return result.data.slug;
    }finally{await rm(directory,{recursive:true,force:true});}
  }
  async function operation(job) {
    const type = job.operation, data = job.payload || {};
    switch (type) {
      case 'settings':
        await updateSettings(token,data);
        return 'Home settings saved.';
      case 'backup':
        await panel.runManagedBackup();
        return 'Latest controller backup saved to AmyDex.';
      case 'diagnostics': {
        const reply=await fetcher('http://supervisor/core/logs',{
          headers:{Authorization:'Bearer '+token},redirect:'error',signal:AbortSignal.timeout(15_000),
        });
        if(!reply.ok)throw new Error('Core logs unavailable.');
        return (await reply.text()).split('\n').filter(line=>/WARNING|ERROR|CRITICAL/i.test(line)).slice(-25)
          .join('\n').replace(/(?:Bearer\s+|adr_)[\w.-]+/gi,'[hidden]').replace(/[a-f0-9]{40,}/gi,'[hidden]').slice(-10000)||'No recent warning or error entries.';
      }
      case 'restart':
        await supervisor('/core/restart','POST',{},120_000);
        return 'Controller restart requested.';
      case 'update_core':
        await supervisor('/core/update','POST',{backup:true,background:true},600_000);
        return 'Home Assistant update requested.';
      case 'update_amydex':
        // Use the standard Home Assistant admin update service, which owns add-on updates.
        await callService(token,'update','install',{entity_id:'update.amydex_update',backup:true});
        return 'AmyDex update requested.';
      case 'restore': {
        const slug=data.slug==='cloud_latest'?await importCloudBackup():data.slug;
        const inventory=await supervisor('/backups');
        const selected=inventory.backups?.find(row=>row.slug===slug&&row.type==='full'&&!row.protected);
        if(!selected)throw new Error('Selected full local backup is unavailable or protected.');
        await supervisor('/backups/new/full','POST',{name:'Before AmyDex controller restore'},900_000);
        await supervisor('/backups/'+selected.slug+'/restore/full','POST',{background:true},900_000);
        return 'Full backup restore requested.';
      }
      default: throw new Error('Unsupported controller operation.');
    }
  }
  async function tick() {
    if(stopped||busy)return;
    busy=true;
    try {
      const reply=await report({snapshot:await snapshot(),result,ready:!await panel.hasActiveWork()});
      result=undefined;
      if(reply.job){
        const job=reply.job;
        try {
          if(['restart','update_core','update_amydex','restore'].includes(job.operation)){
            await report({result:{id:job.id,status:'accepted',message:'Controller accepted the maintenance request. Check its status when it reconnects.'},ready:false});
          }
          result={id:job.id,status:'completed',message:await operation(job)};
        } catch(error) {
          result={id:job.id,status:'failed',message:String(error.message||'Controller operation failed.').slice(0,500)};
        }
        await report({result,ready:false});
        result=undefined;
      }
    }catch(error){console.warn('AmyDex controller management: '+error.message);}
    finally{busy=false;if(!stopped){timer=setTimeout(tick,interval);timer.unref();}}
  }
  timer=setTimeout(tick,initialDelay);timer.unref();
  return ()=>{stopped=true;clearTimeout(timer);};
}
