import fs from "node:fs";
import path from "node:path";
import https from "node:https";
import net from "node:net";
import {X509Certificate,randomBytes} from "node:crypto";

const fail=(status,message)=>{throw Object.assign(new Error(message),{status});};
const denied=()=>fail(403,"当前账号无权执行此操作。");
export const roles=new Map([["owner","admin"],["admin","manager"],["member","member"]]);

// This transport is internal to the core. No caller-controlled socket, principal or URL.
export async function panelCall(directory,request) {
  const descriptor=path.join(directory,"../panel-link.json");
  const stat=await fs.promises.lstat(descriptor);
  if(!stat.isFile() || stat.size>512 || (process.platform!=="win32" && stat.mode&0o077)) throw Error();
  const {port,key}=JSON.parse(await fs.promises.readFile(descriptor,"utf8"));
  if(!Number.isInteger(port) || port<1024 || port>65535 || !/^[a-f0-9]{64}$/.test(key)) throw Error();
  return new Promise((resolve,reject)=>{
    const socket=net.createConnection({host:"127.0.0.1",port});
    let raw="";
    const timer=setTimeout(()=>socket.destroy(new Error()),33000);
    socket.setEncoding("utf8");
    socket.on("connect",()=>socket.end(JSON.stringify({...request,key})+"\n"));
    socket.on("data",chunk=>{raw+=chunk;if(raw.length>8*1024*1024)socket.destroy(new Error());});
    socket.on("error",reject);
    socket.on("close",()=>{
      clearTimeout(timer);
      try {resolve(JSON.parse(raw));} catch {reject(new Error());}
    });
  });
}

export function proxyPorts({astrbotPort=null,llbotPort=null},port){
  if(astrbotPort===null && llbotPort===null)return null;
  if([astrbotPort,llbotPort].some(p=>p!==null && (!Number.isInteger(p)||p<1024||p>65535||p===port))||
     astrbotPort===llbotPort) fail(400,"请为每个启用的控制台填写不同的端口（1024 至 65535），并避开主面板端口。");
  return {astrbotPort,llbotPort};
}
const approval=c=>JSON.stringify([c.origin,c.bind,...(c.ports?[c.ports.astrbotPort,c.ports.llbotPort]:[])]);

export function configuration(file,override) {
  const row=override??JSON.parse(fs.readFileSync(file,"utf8"));
  const {origin,cert,key,bind="0.0.0.0"}=row;
  const url=new URL(origin);
  if(url.protocol!=="https:" || url.origin!==origin || !net.isIP(bind) ||
      !path.isAbsolute(cert) || !path.isAbsolute(key)) throw Error();
  const material={cert:fs.readFileSync(cert),key:fs.readFileSync(key),minVersion:"TLSv1.2"};
  const x=new X509Certificate(material.cert);
  const hostname=url.hostname.replace(/^\[|\]$/g,"");
  if(!(net.isIP(hostname)?x.checkIP(hostname):x.checkHost(hostname)) ||
      !(Date.parse(x.validFrom)<=Date.now() && Date.parse(x.validTo)>Date.now())) throw Error();
  const port=Number(url.port||443);
  return {origin,host:url.host,port,bind,material,ports:proxyPorts(row,port)};
}

export function publicAccess(directory,revoke,apps) {
  const file=path.join(directory,"../panel-https.json");
  const flag=path.join(directory,"../panel-public-enabled.json");
  let active, listener, busy=false, refresh;
  const sockets=new Set();
  function read(){
    try{return configuration(file);}catch{return null;}
  }
  function state(){
    const options=active??read();
    return {configured:!!options,enabled:!!active,url:options?.origin??""};
  }
  function allowed(req){
    const h=req.headers;
    return !!active && req.headers.host===active.host &&
      (!h.origin || h.origin===active.origin) &&
      (!h["sec-fetch-site"] || ["same-origin","none"].includes(h["sec-fetch-site"]) ||
        (req.method==="GET" && req.url==="/" && h["sec-fetch-mode"]==="navigate")) &&
      (req.method==="GET" || (req.method==="POST" && h.origin===active.origin &&
       h["content-type"]?.split(";")[0]==="application/json"));
  }
  function stop(){
    clearInterval(refresh);
    active=null;
    listener?.close();
    listener=null;
    for(const socket of sockets)socket.destroy();
    apps?.stopPublic();
    revoke();
  }
  async function set(enabled,handler){
    if(typeof enabled!=="boolean")fail(400,"请选择开启或关闭。");
    if(busy)fail(409,"正在更新公网入口。");
    busy=true;
    try {
      if(!enabled){
        fs.rmSync(flag,{force:true});
        stop();
      } else if(!active) {
        const options=read();
        if(!options)fail(409,"请先配置公网地址和匹配的有效证书。");
        try {
          listener=https.createServer({...options.material,requestTimeout:15000,headersTimeout:10000},handler);
          listener.maxConnections=200;
          listener.on("connection",s=>{sockets.add(s);s.once("close",()=>sockets.delete(s));});
          await new Promise((resolve,reject)=>{
            listener.once("error",reject);
            listener.listen(options.port,options.bind,resolve);
          });
          if(options.ports)await apps.startPublic(options);
          const tmp=flag+"."+randomBytes(8).toString("hex");
          fs.writeFileSync(tmp,approval(options),{mode:0o600,flag:"wx"});
          fs.renameSync(tmp,flag);
          active=options;
          refresh=setInterval(()=>{
            const next=read();
            if(!next || approval(next)!==approval(active))return stop();
            try {listener.setSecureContext(next.material);apps?.refreshPublic(next.material);}catch{stop();}
          },60000).unref();
        } catch {
          stop();
          fail(503,"无法开启公网入口，请检查证书、端口和监听权限。");
        }
      }
      return {ok:true,...state()};
    } finally {busy=false;}
  }
  function restore(handler){
    const options=read();
    if(options && fs.existsSync(flag) &&
       fs.readFileSync(flag,"utf8")===approval(options))
      set(true,handler).catch(()=>console.error("公网入口未启动，请通过本机面板检查配置。"));
  }
  async function proxies(body,authorized){
    if(!active || busy)fail(409,"公网配置正在变化，请稍后再试。");
    const current=active;
    const ports=proxyPorts(body,current.port);
    const row=JSON.parse(fs.readFileSync(file,"utf8"));
    const updated={...row,astrbotPort:ports?.astrbotPort??null,llbotPort:ports?.llbotPort??null};
    const next=configuration(file,updated);
    if(approval(configuration(file,row))!==approval(current))fail(409,"配置已变化，请重新检查。");
    function replace(name,value){
      const tmp=name+"."+randomBytes(8).toString("hex");
      fs.writeFileSync(tmp,value,{mode:0o600,flag:"wx"});
      try{fs.renameSync(tmp,name);}finally{fs.rmSync(tmp,{force:true});}
    }
    busy=true;
    try {
      await apps.startPublic(next,()=>{
        if(active!==current || !authorized())fail(403,"授权已过期，请重新登录。");
        replace(file,JSON.stringify(updated));
        try{replace(flag,approval(next));}
        catch(error){replace(file,JSON.stringify(row));throw error;}
        active=next;
      });
    }catch(error){
      if(error.status===403)throw error;
      fail(409,"无法保存控制台配置。请检查端口占用和配置文件权限。");
    }finally{busy=false;}
  }
  function endpoints(){
    return {enabled:!!active,url:active?.origin??"",astrbotPort:active?.ports?.astrbotPort??null,
      llbotPort:active?.ports?.llbotPort??null};
  }
  return {state,set,allowed,restore,stop,endpoints,proxies};
}

export async function scopedRequest({req,session,send,call,route,revision,payload,validate}) {
  const alias="肥鱼助手";
  const post=req.method==="POST";
  if(req.url!==route)denied();
  if(post){
    const body=await payload(req);
    validate(body);
    if(!["chat","group","platform-access"].includes(body.section))denied();
    const id=req.headers["x-ffa-id"];
    if(!/^[a-f0-9]{32}$/.test(id??"") || req.headers["x-ffa-instance"]!==encodeURIComponent(alias))
      fail(400,"请重新登录。");
    if(session.busy || session.used.has(id))fail(409,"请勿重复提交。");
    session.busy=true;
    try {
      const snapshot=await call({op:"snapshot"});
      if(roles.get(snapshot.role)!==session.role || !snapshot.chat)denied();
      if(req.headers["if-match"]!==revision({settings:{chat:snapshot.chat}}))
        fail(409,"设置已变更，请刷新后重试。");
      if(session.used.size>=512)fail(429,"操作次数已达上限，请重新登录。");
      session.used.add(id);
      const result=await call({op:"apply",id,body});
      if(result.denied)denied();
      if(!result.accepted)fail(409,result.message||"更改未生效。");
      return send(200,{ok:true,id,message:result.message,applied:true,completed:true});
    } finally {session.busy=false;}
  }
  const snapshot=await call({op:"snapshot"});
  if(roles.get(snapshot.role)!==session.role || !snapshot.chat)denied();
  const state={settings:{chat:snapshot.chat}};
  return send(200,{ok:true,state,panel:{alias,role:session.role,revision:revision(state),capabilities:{settings:true,security:true}}});
}
