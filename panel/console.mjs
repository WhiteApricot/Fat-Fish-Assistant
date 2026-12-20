// Owner-only proxies for loopback apps. Each app has a separate origin, one-time handoff
// and opaque browser session. No panel cookie or upstream login URL is forwarded.
import http from "node:http";
import https from "node:https";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import {createHash,randomBytes} from "node:crypto";
import {execFile} from "node:child_process";
import {promisify} from "node:util";

const run=promisify(execFile);
const random=()=>randomBytes(32).toString("hex");
const hosts={llbot:"127.0.0.2",astrbot:"127.0.0.3"};
const target="127.0.0.1";
const loopback=ip=>/^(?:::ffff:)?127\.\d+\.\d+\.\d+$/.test(ip);
const instance=config=>path.dirname(path.dirname(config.directory));
const readJSON=async file=>JSON.parse((await fs.readFile(file,"utf8")).replace(/^\ufeff/,""));
function check(value) { if(!value) throw Error("Invalid local console"); }
function checkPort(port) { check(Number.isInteger(port) && port>=1024 && port<=65535); }

async function llbot(config) {
  let home,port=config.llbotPort??3080;
  if (config.unit && !config.llbotRoot) {
    check(config.llbotUnit==="ffa-llbot.service");
    // Older registrations predate llbotHome. Never guess between installations.
    home=config.llbotHome;
    if(home===undefined){
      const root=os.homedir();
      const matches=(await fs.readdir(root,{withFileTypes:true})).filter(
        row=>row.isDirectory() && /^llbot-\d+\.\d+\.\d+$/.test(row.name));
      check(matches.length===1);
      home=path.join(root,matches[0].name);
    }
    check(path.isAbsolute(home));
  } else {
    const root=config.llbotRoot??path.dirname(instance(config));
    check(path.isAbsolute(root));
    const record=await readJSON(path.join(root,"installation.json"));
    home=record.components.llbot.path;
    check(path.isAbsolute(home));
    try {
      const launch=await readJSON(path.join(root,"llbot-launch.json"));
      check(!launch.path || path.relative(home,launch.path)==="");
      port=launch.port;
    } catch(error) { if(error.code!=="ENOENT") throw error; }
  }
  checkPort(port);
  const file=path.join(home,"bin/llbot/data/webui_token.txt");
  const stat=await fs.lstat(file);
  check(stat.isFile() && stat.nlink===1 && stat.size<=4096 && path.relative(file,await fs.realpath(file))==="");
  const password=(await fs.readFile(file,"utf8")).trim();
  check(password && !/[\0\r\n]/.test(password));
  // Do not send the authorization header to another service on a stale port.
  await new Promise((resolve,reject)=>{
    const request=http.get({host:target,port,path:"/",agent:false},response=>{
      let size=0,body="";
      response.on("data",chunk=>{
        size+=chunk.length;
        if(size>65536) return response.destroy(Error());
        body+=chunk;
      });
      response.on("error",reject);
      response.on("end",()=>{
        if(response.statusCode===200 && (body.includes("<title>LLBot</title>") ||
          body.includes("@luckylillia-dev/plugin-sdk/webui"))) resolve();
        else reject(Error());
      });
    });
    request.on("error",reject);
    request.setTimeout(3500,()=>request.destroy(Error()));
  });
  return {port,auth:createHash("sha256").update(password).digest("hex"),public:{app:"llbot"}};
}

async function astrbot(config) {
  check(path.isAbsolute(config.python) && path.isAbsolute(config.controls) &&
    path.basename(config.controls)==="desktop_controls.py");
  const tool=path.join(path.dirname(config.controls),"dashboard_login.py");
  const {stdout}=await run(config.python,["-I","-B","-X","utf8",tool,"--instance",instance(config)],
    {windowsHide:true,timeout:35000,maxBuffer:65536});
  const {ok,data}=JSON.parse(stdout);
  check(ok && ["automatic","two_factor"].includes(data.mode));
  const url=new URL(data.url);
  check(url.hostname===target && url.protocol==="http:" && !url.username && !url.password);
  const port=Number(url.port);
  checkPort(port);
  if(data.mode==="two_factor") return {port,public:{app:"astrbot",manual:true}};
  check(url.hash.startsWith("#ffa-login="));
  const state=JSON.parse(decodeURIComponent(url.hash.slice(11)));
  check(typeof state.token==="string" && /^[\x21-\x7e]{1,8192}$/.test(state.token) &&
    typeof state.user==="string" && state.expires*1000>Date.now());
  const upgrade=!!state.password_upgrade_required;
  const md5=!!state.md5_pwd_hint && !upgrade;
  return {port,auth:state.token,public:{app:"astrbot",user:state.user,
    password_upgrade_required:upgrade,md5_pwd_hint:md5,change_pwd_hint:!!state.change_pwd_hint || md5}};
}

// Bootstrap runs on the isolated origin. The visible token only satisfies the
// upstream UI's client-side login check. It grants no authority on either app.
const bootstrap=`<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>肥鱼助手 · 打开控制台</title><p>正在打开控制台…</p>
<script nonce="NONCE">
(async()=>{
  const ticket=location.hash.slice(1);
  history.replaceState(null,"",location.pathname);
  try {
    const response=await fetch("/_ffa/session",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({ticket})});
    if(!response.ok) throw Error();
    const info=await response.json();
    if(info.app==="llbot") return location.replace("/");
    for(const key of ["token","user","password_upgrade_required","md5_pwd_hint","change_pwd_hint"])
      localStorage.removeItem(key);
    if(info.manual) return location.replace("/#/auth/login");
    localStorage.setItem("token",info.placeholder);
    localStorage.setItem("user",info.user);
    for(const key of ["password_upgrade_required","md5_pwd_hint","change_pwd_hint"])
      if(info[key]) localStorage.setItem(key,"true");
    location.replace(info.password_upgrade_required||info.change_pwd_hint ? "/#/auth/setup" : "/#/dashboard/default");
  } catch {
    document.querySelector("p").textContent="链接无效或已过期，请回到肥鱼助手重新打开控制台。";
  }
})();
</script></html>`;

const clientHeaders=["accept","accept-encoding","accept-language","user-agent","content-type","content-length",
  "range","if-range","if-modified-since","if-none-match","last-event-id","x-requested-with"];
const serverHeaders=["content-type","content-length","content-encoding","content-disposition","content-range",
  "accept-ranges","etag","last-modified","vary","x-webui-auth"];
const select=(headers,names)=>Object.fromEntries(names.filter(k=>headers[k]!==undefined).map(k=>[k,headers[k]]));
function fail(res,status=403) {
  if(res.headersSent) return res.destroy();
  res.writeHead(status,{"Content-Type":"text/plain; charset=utf-8","Cache-Control":"no-store"});
  res.end(status===502?"控制台暂时不可用，请检查对应服务。":"请从肥鱼助手的运行总览重新打开控制台。");
}

// AstrBot's sandboxed plugin frames use a scoped asset path. Their scripts,
// fonts and child pages can arrive with Origin: null and without cookies.
// Remember a scope only after its first authenticated request succeeds; no
// dashboard bearer is ever attached to these scoped (read-only) requests.
function pluginAsset(req) {
  if(!["GET","HEAD"].includes(req.method)) return;
  const [pathname,query]=req.url.split("?",2);
  const params=new URLSearchParams(query);
  if(params.getAll("asset_token").length>1) return;
  const echoed=params.get("asset_token");
  const bridge=["/api/plugin/page/bridge-sdk.js","/api/v1/plugins/page-bridge-sdk.js"].includes(pathname);
  const match=/^\/api\/v1\/plugins\/([A-Za-z0-9_.-]{1,128})\/views\/([A-Za-z0-9_.-]{1,128})\/_t\/([A-Za-z0-9_.-]{24,4096})\/([A-Za-z0-9_./%~-]*)$/.exec(pathname);
  if(!bridge && !match) return;
  if(match && (echoed!==null && echoed!==match[3] ||
      pathname.split("/").some(part=>part==="." || part==="..") ||
      /%(?:25|2e|2f|5c|00)/i.test(pathname))) return;
  const token=bridge?echoed:match[3];
  if(!token || !/^[A-Za-z0-9_.-]{24,4096}$/.test(token)) return;
  return {key:createHash("sha256").update(token).digest("hex"),
    path:bridge?null:match[1]+"/"+match[2],entry:!bridge && match[4]===""};
}

function rememberView(session,asset) {
  if(!asset?.entry) return;
  session.views.set(asset.key,asset.path);
  if(session.views.size>64) session.views.delete(session.views.keys().next().value);
}

// Chrome can already use an opaque origin when it loads the first iframe.
// Learn the exact scoped URL from the authenticated dashboard metadata.
function observeEntry(session,response) {
  const chunks=[];
  let size=0;
  response.on("data",part=>{
    size+=part.length;
    if(size<=65536) chunks.push(part);
  });
  response.once("end",()=>{
    if(size>65536) return;
    try {
      const data=JSON.parse(Buffer.concat(chunks).toString("utf8"));
      if(data.status==="ok" && typeof data.data?.content_path==="string")
        rememberView(session,pluginAsset({method:"GET",url:data.data.content_path}));
    } catch { /* Non-metadata responses cannot authorize a plugin view. */ }
  });
}

function forward(req,res,session,active,head,asset) {
  const ws=head!==undefined;
  const {port,auth}=session;
  const headers=select(req.headers,clientHeaders);
  const metadata=session.public.app==="astrbot" && !ws && req.method==="GET" &&
    /^\/api\/(?:plugin\/page\/entry|v1\/plugins\/(?:view|page|[A-Za-z0-9_.-]+\/(?:views|pages)\/[A-Za-z0-9_.-]+))$/.test(req.url.split("?")[0]);
  if(metadata) headers["accept-encoding"]="identity";
  const base="http://"+target+":"+port;
  if(req.headers.origin) headers.origin=base;
  if(req.headers.referer) headers.referer=base+"/";
  if(session.public.app==="llbot") {
    headers.cookie="webui_token_"+port+"="+auth;
    headers["x-webui-token"]=auth;
  } else if(asset) {
    delete headers.origin;
    delete headers.referer;
  } else if(auth) {
    headers.authorization="Bearer "+auth;
  } else if(req.headers.authorization) {
    // Native two-factor flow, only after an explicit successful manual login.
    headers.authorization=req.headers.authorization;
  }
  if(ws) {
    Object.assign(headers,select(req.headers,["sec-websocket-protocol","sec-websocket-key",
      "sec-websocket-version","sec-websocket-extensions"]),{connection:"Upgrade",upgrade:"websocket"});
  }
  const outgoing=http.request({host:target,port,method:req.method,path:req.url,headers,agent:false});
  const closed=()=>ws?res.destroy():fail(res,502);
  active.add(res);
  res.once("close",()=>{ active.delete(res); outgoing.destroy(); });
  outgoing.once("error",closed);
  outgoing.once("response",response=>{
    if(ws) {response.destroy();return closed();}
    const filtered=select(response.headers,serverHeaders);
    if(metadata && response.statusCode===200) observeEntry(session,response);
    if(asset) {
      if (response.headers.location) {response.destroy();return closed();}
      if(response.statusCode===200) rememberView(session,asset);
      if(response.headers["access-control-allow-origin"]==="*")
        filtered["access-control-allow-origin"]="*";
      Object.assign(filtered,select(response.headers,["cross-origin-resource-policy","content-security-policy","x-frame-options"]));
    }
    const location=response.headers.location;
    if(location) {
      let url;
      try { url=new URL(location,base); } catch {}
      if(url?.origin!==base || url.pathname.startsWith("//") || (auth && location.includes(auth))) {
        response.destroy();
        return closed();
      }
      filtered.location=url.pathname+url.search+url.hash;
    }
    res.writeHead(response.statusCode,filtered);
    response.on("error",()=>res.destroy());
    response.pipe(res);
  });
  outgoing.once("upgrade",(response,peer,initial)=>{
    if(!ws || res.destroyed || response.statusCode!==101) {peer.destroy();return closed();}
    const filtered=select(response.headers,["sec-websocket-accept","sec-websocket-protocol","sec-websocket-extensions"]);
    const lines=Object.entries(filtered).map(([k,v])=>k+": "+v);
    res.write(["HTTP/1.1 101 Switching Protocols","Connection: Upgrade","Upgrade: websocket",...lines,"",""].join("\r\n"));
    res.on("close",()=>peer.destroy());
    peer.on("close",()=>res.destroy());
    res.on("error",()=>peer.destroy());
    peer.on("error",()=>res.destroy());
    if(initial.length) res.write(initial);
    if(head.length) peer.write(head);
    peer.pipe(res).pipe(peer);
  });
  if(ws) outgoing.end();
  else req.pipe(outgoing);
}

function proxy(host,port,isOwner,secure=null) {
  const remote=!!secure;
  const address=(remote?new URL(secure.origin).hostname:host)+":"+port;
  const origin=(remote?"https://":"http://")+address;
  const cookie=(remote?"__Host-":"")+"fish_console_"+port;
  // Ports separate browser origins but share cookies. Bind both the handoff and
  // subsequent remote console sessions to the HttpOnly parent session.
  const parent=(req,row)=>!remote || !!row && req.headers.cookie?.split(/;\s*/).includes(
    "__Host-fish_"+secure.port+"="+row.owner);
  const tickets=new Map(), sessions=new Map();
  const valid=value=>value && isOwner(value.owner,remote) && value.until>Date.now();
  function prune(force=false) {
    for(const [key,value] of tickets) if(force || !valid(value)) tickets.delete(key);
    for(const [key,value] of sessions) if(force || !valid(value)) {
      sessions.delete(key);
      for(const socket of value.active) socket.destroy();
    }
  }
  const accept=(req,ws,asset=false)=>{
    const h=req.headers;
    const initial=req.url==="/_ffa/open" && req.method==="GET" && !ws;
    if((remote?!req.socket.encrypted:!loopback(req.socket.remoteAddress)) || h.host!==address ||
       !/^\/(?!\/)/.test(req.url) || req.url.includes("\\") || req.url.includes("#") ||
       (h.origin && h.origin!==origin && !(asset && h.origin==="null")) || req.headers["service-worker"] ||
       (!asset && !initial && h["sec-fetch-site"] && !["same-origin","none"].includes(h["sec-fetch-site"])) ||
       (ws && (req.method!=="GET" || h.upgrade?.toLowerCase()!=="websocket")) ||
       ((ws || !["GET","HEAD"].includes(req.method)) && h.origin!==origin)) return false;
    return true;
  };
  const sessionFor=req=>{
    const key=req.headers.cookie?.split(/;\s*/).find(c=>c.startsWith(cookie+"="))?.slice(cookie.length+1);
    const session=sessions.get(key);
    return valid(session) && parent(req,session)?session:null;
  };
  const handle=async(req,res)=>{
    res.setHeader("Cache-Control","no-store");
    res.setHeader("Referrer-Policy","no-referrer");
    res.setHeader("X-Content-Type-Options","nosniff");
    res.setHeader("Content-Security-Policy","frame-ancestors 'self'");
    try {
      const asset=host===hosts.astrbot?pluginAsset(req):null;
      const regular=accept(req,false);
      if(!regular && (!asset || !accept(req,false,true))) return fail(res);
      if(req.url==="/_ffa/open" && req.method==="GET") {
        const nonce=random();
        res.writeHead(200,{"Content-Type":"text/html; charset=utf-8",
          "Content-Security-Policy":"default-src 'none'; connect-src 'self'; script-src 'nonce-"+nonce+"'; frame-ancestors 'none'; base-uri 'none'"});
        return res.end(bootstrap.replace("NONCE",nonce));
      }
      if(req.url==="/_ffa/session" && req.method==="POST") {
        if(req.headers["content-type"]!=="application/json") return fail(res);
        let body="";
        for await(const chunk of req) {
          if(body.length+chunk.length>128) return fail(res);
          body+=chunk;
        }
        const {ticket}=JSON.parse(body);
        const session=tickets.get(ticket);
        tickets.delete(ticket);
        if(!valid(session) || !parent(req,session) || sessions.size>=128) return fail(res);
        const id=random(), placeholder=random();
        const attributes="; Path=/; SameSite=Strict"+(remote?"; Secure":"");
        const cookies=[cookie+"="+id+"; HttpOnly"+attributes];
        if(session.public.app==="llbot") cookies.push("webui_token_"+port+"="+placeholder+attributes);
        sessions.set(id,{...session,until:Date.now()+3600000,active:new Set(),views:new Map()});
        res.writeHead(200,{"Content-Type":"application/json","Set-Cookie":cookies});
        return res.end(JSON.stringify({...session.public,placeholder}));
      }
      let session=regular?sessionFor(req):null;
      if(!session && asset) session=[...sessions.values()].find(item=>item.views.has(asset.key) &&
        (!asset.path || item.views.get(asset.key)===asset.path) && valid(item));
      if(!session || req.url.startsWith("/_ffa/")) return fail(res);
      forward(req,res,session,session.active,undefined,asset);
    } catch { fail(res); }
  };
  const server=remote?https.createServer({...secure.material,headersTimeout:10000,requestTimeout:60000},handle)
    :http.createServer(handle);
  server.maxConnections=200;
  server.on("upgrade",(req,socket,head)=>{
    socket.on("error",()=>socket.destroy());
    try {
      const session=sessionFor(req);
      if(!session || !accept(req,true) || req.url.startsWith("/_ffa/")) return socket.destroy();
      forward(req,socket,session,session.active,head);
    } catch {socket.destroy();}
  });
  const timer=setInterval(prune,1000);
  timer.unref();
  const ready=new Promise((resolve,reject)=>{
    server.once("error",error=>{clearInterval(timer);reject(error);});
    server.listen(port,remote?secure.bind:host,resolve);
  });
  return {
    ready,port,
    refresh:material=>server.setSecureContext(material),
    ticket(data,owner) {
      prune();
      check(tickets.size<64 && isOwner(owner,remote) && server.listening);
      const id=random();
      tickets.set(id,{...data,owner,until:Date.now()+30000});
      return origin+"/_ffa/open#"+id;
    },
    close() {
      clearInterval(timer);
      prune(true);
      server.close();
      server.closeAllConnections();
    },
  };
}

export function consoles(config,isOwner,login={llbot,astrbot}) {
  const apps=new Map();
  const external=new Map();
  let closed=false, parentOrigin=null;
  function stopPublic(){
    parentOrigin=null;
    for(const service of external.values())service.close();
    external.clear();
  }
  return {
    stopPublic,
    publicReady:app=>!!parentOrigin && (!app || external.has(app)),
    refreshPublic(material){for(const service of external.values())service.refresh(material);},
    async startPublic(options,commit=()=>{}){
      // Prepare replacements before retiring any proxy. A busy port cannot
      // disconnect the existing consoles or the main HTTPS listener.
      const prepared=new Map();
      try {
        for(const name of ["astrbot","llbot"]){
          const port=options.ports?.[name+"Port"];
          if(!port || port===external.get(name)?.port)continue;
          const service=proxy(hosts[name],port,isOwner,options);
          prepared.set(name,service);
          await service.ready;
        }
        check(!closed);
        commit();
        for(const [name,old] of external){
          if(options.ports?.[name+"Port"]!==old.port){
            old.close();
            external.delete(name);
          }
        }
        for(const [name,service] of prepared)external.set(name,service);
        parentOrigin=external.size?options.origin:null;
      } catch(error){for(const service of prepared.values())service.close();throw error;}
    },
    async open(req,res,owner) {
      const app=req.url==="/console/llbot"?"llbot":req.url==="/console/astrbot"?"astrbot":null;
      const port=req.socket.localPort;
      const remote=!!req.socket.encrypted;
      const origin=remote?parentOrigin:"http://"+target+":"+port;
      if(!app || closed || !origin || (remote && !external.has(app)) || !isOwner(owner,remote) || req.method!=="GET" ||
        req.headers.host!==new URL(origin).host || (!remote && !loopback(req.socket.remoteAddress)) ||
        req.headers.origin && req.headers.origin!==origin) return fail(res);
      try {
        if(!remote && !apps.has(app)) apps.set(app,proxy(hosts[app],port,isOwner));
        const service=(remote?external:apps).get(app);
        try { await service.ready; } catch(error) {if(!remote)apps.delete(app);throw error;}
        if(closed || !isOwner(owner,remote)) return fail(res);
        const data=await login[app](config);
        checkPort(data.port);
        check(!closed && data.port!==port);
        const location=service.ticket(data,owner);
        res.writeHead(303,{"Location":location,"Cache-Control":"no-store","Referrer-Policy":"no-referrer"});
        res.end();
      } catch {
        res.writeHead(503,{"Content-Type":"text/plain; charset=utf-8","Cache-Control":"no-store"});
        res.end("暂时无法打开 "+(app==="llbot"?"LLBot":"AstrBot")+"，请检查服务、登录配置和本机端口。");
      }
    },
    close() { closed=true; stopPublic(); for(const service of apps.values()) service.close(); },
  };
}
