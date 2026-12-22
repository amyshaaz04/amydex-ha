import assert from 'node:assert/strict';
import {test} from 'node:test';
import {startControllerManagement} from '../amydex_tunnel/controller-management.mjs';

test('enrolled controller reports fresh settings and applies a scoped management job', async t=>{
 let settings={location_name:'Original',version:'2026.12.2',state:'RUNNING'};
 let sent=false;const reports=[];let resolve;
 const finished=new Promise(r=>resolve=r);
 const stop=startControllerManagement({
  token:'local-token',enrollment:async()=>({origin:'https://fixture.example.test',code:'site-code',controllerKey:'controller-key'}),
  panel:{hasActiveWork:async()=>false},initialDelay:0,interval:10,
  readConfig:async()=>settings,
  updateSettings:async(token,value)=>{assert.equal(token,'local-token');settings={...settings,...value};},
  fetcher:async(url,init)=>{
   if(String(url).startsWith('https:')){
    assert.equal(init.headers.Authorization,'Bearer site-code');
    const body=JSON.parse(init.body);assert.equal(body.controllerKey,'controller-key');reports.push(body);
    if(!sent&&body.ready){sent=true;return Response.json({job:{id:'fixture',operation:'settings',payload:{location_name:'New home'}}});}
    if(body.snapshot?.location_name==='New home')resolve();
    return Response.json({job:null});
   }
   assert.equal(init.headers.Authorization,'Bearer local-token');
   return Response.json({result:'ok',data:{version:'1.5.9',version_latest:'1.5.9',backups:[]}});
  }
 });
 t.after(stop);
 let timeout;
 try{await Promise.race([finished,new Promise((_,reject)=>{timeout=setTimeout(()=>reject(new Error('No fresh report')),2000);})]);}
 finally{clearTimeout(timeout);}
 assert.equal(reports[0].snapshot.location_name,'Original');
 assert.ok(reports.some(row=>row.result?.id==='fixture'&&row.result.status==='completed'));
 assert.ok(reports.some(row=>row.snapshot?.location_name==='New home'));
});
