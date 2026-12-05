// Embedded into the standalone agent when connection files are issued.
import httpBridge from 'node:http';
import httpsBridge from 'node:https';
import netBridge from 'node:net';
import datagramBridge from 'node:dgram';
import {createHash as bridgeHash} from 'node:crypto';
export async function openBridge(route){
 const target=new URL(route.target);if(target.protocol==='ws:')target.protocol='http:';if(target.protocol==='wss:')target.protocol='https:';const webTransport=target.protocol==='https:'?httpsBridge:httpBridge,raw=!['http:','https:'].includes(target.protocol);
 const server=httpBridge.createServer((req,res)=>{
  if(raw){res.writeHead(426);res.end('Use the tunnel access client');return;}
  const headers={...req.headers,host:target.host};delete headers['proxy-authorization'];
  const upstream=webTransport.request({hostname:target.hostname,port:target.port||(target.protocol==='https:'?443:80),method:req.method,path:req.url,headers},reply=>{res.writeHead(reply.statusCode,reply.headers);reply.pipe(res);});
  upstream.on('timeout',()=>upstream.destroy());upstream.on('error',()=>{if(!res.headersSent)res.writeHead(502);res.end('Local HTTPS connection failed. Check the certificate and app address.');});req.pipe(upstream);
 });
 const sockets=new Set();server.on('connection',s=>{sockets.add(s);s.on('close',()=>sockets.delete(s));});
 server.on('upgrade',(req,socket,head)=>{
  if(!raw){
   const upstream=webTransport.request({hostname:target.hostname,port:target.port||(target.protocol==='https:'?443:80),method:'GET',path:req.url,headers:{...req.headers,host:target.host}});
   upstream.on('upgrade',(reply,peer,rest)=>{socket.write('HTTP/1.1 101 Switching Protocols\r\n'+Object.entries(reply.headers).map(([k,v])=>k+': '+v+'\r\n').join('')+'\r\n');if(rest.length)socket.write(rest);if(head.length)peer.write(head);peer.pipe(socket);socket.pipe(peer);peer.on('error',()=>socket.destroy());socket.on('close',()=>peer.destroy());});upstream.on('response',()=>socket.destroy());upstream.on('error',()=>socket.destroy());upstream.end();return;
  }
  if(req.url!=='/connect'||req.headers.upgrade?.toLowerCase()!=='websocket'||!req.headers['sec-websocket-key']){socket.destroy();return;}
  const accept=bridgeHash('sha1').update(req.headers['sec-websocket-key']+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest('base64');
  socket.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: '+accept+'\r\n\r\n');
  const udp=target.protocol==='udp:',host=target.hostname.replace(/^\[|\]$/g,''),port=Number(target.port||({"ssh:":22,"sftp:":22,"rdp:":3389,"rtsp:":554,"rtsps:":322,"mqtt:":1883,"mqtts:":8883})[target.protocol]);const peer=udp?datagramBridge.createSocket(host.includes(':')?'udp6':'udp4'):netBridge.connect({host,port});let ready=!udp;const pending=[];if(udp)peer.connect(port,host,()=>{ready=true;for(const payload of pending)peer.send(payload);pending.length=0;});
  const frame=(data,opcode=2)=>{const n=data.length;let h;if(n<126)h=Buffer.from([0x80|opcode,n]);else if(n<65536){h=Buffer.alloc(4);h[0]=0x80|opcode;h[1]=126;h.writeUInt16BE(n,2);}else{h=Buffer.alloc(10);h[0]=0x80|opcode;h[1]=127;h.writeBigUInt64BE(BigInt(n),2);}return Buffer.concat([h,data]);};
  let buffer=Buffer.alloc(0);
  const consume=data=>{buffer=Buffer.concat([buffer,data]);while(buffer.length>=2){const opcode=buffer[0]&15;let n=buffer[1]&127,offset=2;if(!(buffer[1]&128)||!(buffer[0]&128)){socket.destroy();return;}if(n===126){if(buffer.length<4)return;n=buffer.readUInt16BE(2);offset=4;}if(n===127){if(buffer.length<10)return;const big=buffer.readBigUInt64BE(2);if(big>1048576n){socket.destroy();return;}n=Number(big);offset=10;}if(n>1048576){socket.destroy();return;}if(buffer.length<offset+4+n)return;const mask=buffer.subarray(offset,offset+4),payload=Buffer.from(buffer.subarray(offset+4,offset+4+n));buffer=buffer.subarray(offset+4+n);for(let i=0;i<n;i++)payload[i]^=mask[i%4];if(opcode===8){socket.end(frame(Buffer.alloc(0),8));return;}if(opcode===9){socket.write(frame(payload,10));continue;}if(opcode!==2){socket.destroy();return;}if(udp){if(payload.length>65507){socket.destroy();return;}if(ready)peer.send(payload);else if(pending.length<32)pending.push(payload);else socket.destroy();}else if(!peer.write(payload))socket.pause();}};
  if(!udp)peer.on('drain',()=>socket.resume());socket.on('data',consume);if(head.length)consume(head);
  peer.on(udp?'message':'data',data=>{if(!socket.write(frame(data))&&!udp)peer.pause();});if(!udp)socket.on('drain',()=>peer.resume());
  peer.on('error',()=>socket.destroy());peer.on('end',()=>socket.end(frame(Buffer.alloc(0),8)));const endPeer=()=>{if(udp){try{peer.close();}catch{}}else peer.destroy();};socket.on('error',endPeer);socket.on('close',endPeer);
 });
 await new Promise((resolve,reject)=>{server.once('error',reject);server.listen(0,'127.0.0.1',resolve);});
 return {port:server.address().port,close:()=>{for(const s of sockets)s.destroy();server.close();}};
}
