import assert from "node:assert/strict";
import {execFileSync} from "node:child_process";
import {randomBytes} from "node:crypto";
import {once} from "node:events";
import fs from "node:fs";
import https from "node:https";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {panel} from "../panel/server.mjs";

const loop="127.0.0.1", route="/ffa-bilibili/api/settings";
const id=()=>randomBytes(16).toString("hex");
async function local(server) {
  server.listen(0,loop);
  await once(server,"listening");
  return server.address().port;
}
test("TLS opt-in, chat credentials only, role isolation and immediate revocation",async t=>{
  const tmp=fs.mkdtempSync(path.join(fs.realpathSync.native(os.tmpdir()),"panel-secure-"));
  const directory=path.join(tmp,"ffa-dsh-bili-settings");
  const root=path.join(tmp,"private");
  const workspace=path.join(root,path.basename(directory));
  fs.mkdirSync(workspace,{recursive:true});
  t.after(()=>fs.rmSync(tmp,{recursive:true,force:true}));
  const cert=path.join(tmp,"cert.pem"), key=path.join(tmp,"key.pem");
  const conf=path.join(tmp,"openssl.cnf");
  fs.writeFileSync(conf,"[req]\ndistinguished_name=subject\n[subject]\n");
  execFileSync("openssl",["req","-config",conf,"-x509","-newkey","rsa:2048","-nodes","-days","1","-subj","/CN=panel",
    "-addext","subjectAltName=IP:"+loop,"-keyout",key,"-out",cert],{stdio:"pipe"});
  const bearer=id()+id(), code=id().slice(0,24), session=id();
  let redeemed=false,role="member",writes=0,subject="principal";
  const service=net.createServer(socket=>{
    let raw="";
    socket.on("data",chunk=>{
      raw+=chunk;
      if(!raw.includes("\n"))return;
      const req=JSON.parse(raw);
      assert.equal(req.key,bearer);
      if(req.op==="redeem" && req.code===code && !redeemed){
        redeemed=true;socket.end(JSON.stringify({session,role,subject}));return;
      }
      let result={denied:true};
      if(req.session===session){
        if(req.op==="check")result={role,subject:"principal"};
        if(req.op==="snapshot")result={role,chat:{personal:"标准",platforms:[]}};
        if(req.op==="apply"){writes++;result={accepted:true,message:"保存成功"};}
      }
      socket.end(JSON.stringify(result));
    });
  });
  fs.writeFileSync(path.join(root,"panel-link.json"),JSON.stringify({port:await local(service),key:bearer}),{mode:0o600});
  t.after(()=>service.close());
  const reserve=net.createServer(),port=await local(reserve);
  await new Promise(done=>reserve.close(done));
  const origin="https://"+loop+":"+port, admin=id();
  const server=panel({directory:workspace,llbotRoot:tmp,alias:"PrivateOffice",python:process.execPath,
    controls:path.join(tmp,"unused.py"),unit:"fat-fish-core.service"},{admin,run:async()=>({stdout:"inactive"})});
  const base="http://"+loop+":"+await local(server);
  t.after(()=>server.close());
  const post=(url,body,cookie="")=>fetch(base+url,{method:"POST",headers:{
    "content-type":"application/json",origin:base,cookie},body:JSON.stringify(body)});
  const cookie=(await post("/login",{password:admin})).headers.get("set-cookie").split(";")[0];
  const toggle=enabled=>post("/access",{enabled},cookie);
  assert.equal((await toggle(true)).status,409);
  const config=path.join(root,"panel-https.json");
  fs.writeFileSync(config,JSON.stringify({origin:"https://wrong.example:"+port,cert,key,bind:loop}));
  assert.equal((await toggle(true)).status,409);
  const security=(action,extra={})=>post("/security",{action,...extra},cookie);
  assert.equal((await security("save",{host:"wrong.example",port,bind:loop,cert,key,mode:"manual"})).status,409);
  assert.equal((await security("save",{host:loop,port,bind:loop,cert,key,mode:"manual"})).status,200);
  const localInfo=()=>fetch(base+"/security",{headers:{cookie}}).then(r=>r.json());
  assert.equal((await localInfo()).access.url,origin);
  assert.equal((await security("test")).status,200);
  const rules={ttl:120,hours:3,members:true,moderators:true,attempts:5};
  assert.equal((await security("policy",{...rules,ttl:0})).status,400);
  assert.equal((await security("policy",rules)).status,200);
  assert.deepEqual((await localInfo()).policy,rules);
  const other=await post("/login",{password:admin});
  const otherCookie=other.headers.get("set-cookie").split(";")[0];
  const row=(await localInfo()).sessions.find(x=>!x.current);
  assert.equal((await security("revoke",{id:row.id})).status,200);
  assert.equal((await fetch(base+route,{headers:{cookie:otherCookie}})).status,401);
  const ca=fs.readFileSync(cert);
  function request(url,body,headers={},baseURL=origin){
    return new Promise((resolve,reject)=>{
      const req=https.request(baseURL+url,{agent:false,method:body?"POST":"GET",ca,
        headers:{origin:baseURL,"content-type":"application/json",...headers}},res=>{
        let raw="";res.on("data",chunk=>raw+=chunk);
        res.once("end",()=>resolve({status:res.statusCode,raw,location:res.headers.location,cookie:res.headers["set-cookie"]?.[0]}));
      });
      req.on("error",reject);
      req.end(body?JSON.stringify(body):undefined);
    });
  }
  await assert.rejects(request(route));
  assert.equal((await toggle(true)).status,200);
  assert.equal((await request("/login",{password:admin})).status,401);
  assert.equal((await request("/login",{password:code},{origin:"https://evil.example"})).status,403);
  assert.equal((await request(route,null,{cookie:"__Host-fish_"+port+"="+cookie.split("=")[1]})).status,401);
  const auth=await request("/login",{password:code});
  assert.equal(auth.status,200);
  assert.match(auth.cookie,/HttpOnly; SameSite=Strict; Secure/);
  assert.equal((await request("/login",{password:code})).status,401);
  const headers={cookie:auth.cookie.split(";")[0]};
  const snapshot=await request(route,null,headers);
  assert.equal(snapshot.status,200);
  assert.doesNotMatch(snapshot.raw,/PrivateOffice|health|maintenance|history|resources|lifecycle|ownerAccounts/);
  const {panel:info}=JSON.parse(snapshot.raw);
  assert.equal(info.role,"member");
  const mine=JSON.parse((await request("/security",null,headers)).raw);
  assert.equal(mine.sessions.length,1);
  assert.equal(mine.manage,false);
  assert.equal(mine.access,null);
  assert.equal(mine.publicEndpoints,undefined);
  assert.equal(mine.events.length,0);
  const adminDevice=(await localInfo()).sessions.find(s=>s.current);
  assert.equal((await request("/security",{action:"revoke",id:adminDevice.id},headers)).status,403);
  assert.equal((await request("/security",{action:"policy",...rules},headers)).status,403);
  assert.equal((await request("/ffa-bilibili/api/account",{action:"check"},{...headers,"x-ffa-view":id()})).status,403);
  for(const url of ["/console/llbot","/console/astrbot","/access","/operations/fake","/ffa-bilibili/api/account"])
    assert.equal((await request(url,url==="/access"?{enabled:false}:null,headers)).status,403);
  Object.assign(headers,{"x-ffa-instance":encodeURIComponent(info.alias),"x-ffa-id":id(),"if-match":info.revision});
  assert.equal((await request(route,{section:"host",action:"stop",values:[]},headers)).status,403);
  const body={section:"chat",action:"personal",values:["简短"]};
  assert.equal((await request(route,body,{...headers,"if-match":"stale"})).status,409);
  assert.equal((await request(route,body,headers)).status,200);
  assert.equal((await request(route,body,headers)).status,409);
  assert.equal(writes,1);
  role="admin";
  assert.equal((await request(route,null,headers)).status,401);
  role="owner";
  redeemed=false;
  const ownerLogin=await request("/login",{password:code});
  const remoteOwner={cookie:ownerLogin.cookie.split(";")[0]};
  const ownerInfo=JSON.parse((await request(route,null,remoteOwner)).raw).panel;
  assert.equal(ownerInfo.capabilities.console,false);
  assert.equal((await request("/console/astrbot",null,remoteOwner)).status,403);
  assert.equal((await request("/access",{enabled:false},remoteOwner)).status,403);
  assert.equal((await request("/security",{action:"revoke",id:adminDevice.id},remoteOwner)).status,403);
  assert.equal((await request("/security",{action:"revoke-all"},remoteOwner)).status,200);
  assert.equal((await request(route,null,remoteOwner)).status,401);
  await toggle(false);
  await assert.rejects(request(route));
  redeemed=false;
  // Optional public consoles require both a live owner and a browser-bound ticket.
  const upstream=http.createServer((req,res)=>{
    if(req.url==="/")return res.end("<title>LLBot</title>");
    assert.match(req.headers.cookie,/^webui_token_\d+=[a-f0-9]{64}$/);
    res.end("proxied");
  });
  const upstreamPort=await local(upstream);
  t.after(()=>upstream.close());
  const home=path.join(tmp,"client");
  fs.mkdirSync(path.join(home,"bin/llbot/data"),{recursive:true});
  fs.writeFileSync(path.join(home,"bin/llbot/data/webui_token.txt"),"private-test");
  fs.writeFileSync(path.join(tmp,"installation.json"),JSON.stringify({components:{llbot:{path:home}}}));
  fs.writeFileSync(path.join(tmp,"llbot-launch.json"),JSON.stringify({path:home,port:upstreamPort}));
  const a=net.createServer(),b=net.createServer();
  const astrbotPort=await local(a),llbotPort=await local(b);
  const cfg={host:loop,port,bind:loop,cert,key,mode:"manual",astrbotPort,llbotPort};
  for(const bad of [astrbotPort,port,65536,"22",443]){
    assert.equal((await security("save",{...cfg,llbotPort:bad})).status,400);
  }
  await new Promise(done=>a.close(done));
  assert.equal((await security("save",{...cfg,llbotPort:null})).status,200);
  assert.equal((await toggle(true)).status,200);
  assert.equal((await localInfo()).publicEndpoints.astrbotPort,astrbotPort);
  assert.equal((await localInfo()).publicEndpoints.llbotPort,null);
  await toggle(false);
  assert.equal((await security("save",cfg)).status,200);
  assert.equal((await toggle(true)).status,503);
  await new Promise(done=>b.close(done));
  assert.equal((await toggle(true)).status,200);
  const proxy="https://"+loop+":"+llbotPort;
  assert.equal((await request("/",null,{},proxy)).status,403);
  assert.equal((await request("/",null,{},"https://"+loop+":"+astrbotPort)).status,403);
  for(role of ["member","admin"]){
    redeemed=false;
    const limited={cookie:(await request("/login",{password:code})).cookie.split(";")[0]};
    assert.equal((await request("/console/llbot",null,limited)).status,403);
    assert.equal((await request("/security",{action:"proxies",astrbotPort:null,llbotPort:null,code},limited)).status,403);
  }
  redeemed=false;role="owner";
  const main=(await request("/login",{password:code})).cookie.split(";")[0];
  assert.equal(JSON.parse((await request(route,null,{cookie:main})).raw).panel.capabilities.console,true);
  const ownerView=JSON.parse((await request("/security",null,{cookie:main})).raw);
  assert.equal(ownerView.access,null);
  assert.deepEqual(ownerView.publicEndpoints,{url:origin,enabled:true,astrbotPort,llbotPort});
  const updatePorts=(astro,ll,extra={})=>request("/security",
    {action:"proxies",astrbotPort:astro,llbotPort:ll,code,...extra},{cookie:main});
  assert.equal((await updatePorts(null,llbotPort,{host:"untrusted.example"})).status,400);
  assert.equal((await updatePorts(null,llbotPort)).status,403);
  redeemed=false;subject="different";
  assert.equal((await updatePorts(null,llbotPort)).status,403);
  redeemed=false;subject="principal";
  assert.equal((await updatePorts(upstreamPort,llbotPort)).status,409);
  assert.equal((await localInfo()).publicEndpoints.astrbotPort,astrbotPort);
  redeemed=false;
  assert.equal((await updatePorts(null,llbotPort)).status,200);
  assert.equal((await localInfo()).publicEndpoints.astrbotPort,null);
  await assert.rejects(request("/",null,{},"https://"+loop+":"+astrbotPort));
  assert.equal((await request("/console/astrbot",null,{cookie:main})).status,403);
  assert.deepEqual(JSON.parse((await request(route,null,{cookie:main})).raw).panel.capabilities.consoles,
    {astrbot:false,llbot:true});
  redeemed=false;
  assert.equal((await updatePorts(astrbotPort,llbotPort)).status,200);
  assert.equal((await request("/",null,{},"https://"+loop+":"+astrbotPort)).status,403);
  const handoff=async()=>{
    const res=await request("/console/llbot",null,{cookie:main});
    assert.equal(res.status,303);
    const target=new URL(res.location);
    assert.equal(target.origin,proxy);
    return {ticket:target.hash.slice(1)};
  };
  const exchange=(body,cookie)=>request("/_ffa/session",body,{cookie},proxy);
  assert.equal((await exchange(await handoff(),"")).status,403);
  const ticket=await handoff();
  const grant=await exchange(ticket,main);
  assert.equal(grant.status,200);
  assert.match(grant.cookie,/^__Host-fish_console_.*HttpOnly.*Secure/);
  assert.equal((await exchange(ticket,main)).status,403);
  const child=grant.cookie.split(";")[0];
  const both={cookie:main+"; "+child};
  assert.equal((await request("/api",null,{cookie:child},proxy)).status,403);
  assert.equal((await request("/api",null,{...both,origin},proxy)).status,403);
  assert.equal((await request("/api",null,both,proxy)).raw,"proxied");
  assert.equal((await request("/logout",{},{cookie:main})).status,200);
  assert.equal((await request("/api",null,both,proxy)).status,403);
  await toggle(false);
  await assert.rejects(request("/",null,{},proxy));
  redeemed=false;
  const localAuth=await post("/login",{password:code});
  const localOwner=localAuth.headers.get("set-cookie").split(";")[0];
  const overview=await fetch(base+route,{headers:{cookie:localOwner}});
  assert.equal((await overview.json()).panel.capabilities.console,true);
  role="member";
  assert.equal((await fetch(base+"/console/llbot",{headers:{cookie:localOwner}})).status,401);
});
