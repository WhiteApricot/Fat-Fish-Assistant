import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import tls from "node:tls";
import {randomBytes, X509Certificate} from "node:crypto";
import {configuration,proxyPorts} from "./access.mjs";

const deny=(status,message)=>{throw Object.assign(Error(message),{status});};
const defaults={ttl:180,hours:1,members:true,moderators:true,attempts:6};
const socket="/run/fat-fish-cert.sock", store="/etc/fat-fish/tls";
function read(file,fallback=null) {
  try{return JSON.parse(fs.readFileSync(file,"utf8"));}catch{return fallback;}
}
function write(file,row) {
  const tmp=file+"."+randomBytes(8).toString("hex");
  fs.writeFileSync(tmp,JSON.stringify(row),{flag:"wx",mode:0o600});
  fs.renameSync(tmp,file);
}
function policy(row) {
  const {ttl,hours,members,moderators,attempts}=row??{};
  const between=(v,a,b)=>Number.isInteger(v)&&v>=a&&v<=b;
  if(!between(ttl,60,600)||!between(hours,1,24)||!between(attempts,3,20)||
     typeof members!=="boolean"||typeof moderators!=="boolean")deny(400,"请核对登录策略。");
  return {ttl,hours,members,moderators,attempts};
}
const automatic=()=>process.platform==="linux" && fs.existsSync(socket);
const authority=host=>net.isIPv6(host)?"["+host+"]":host;
function config(body) {
  const {port,mode}=body;
  let {cert,key}=body;
  const host=typeof body.host==="string"?body.host.trim().toLowerCase():"";
  const bind=body.bind||"0.0.0.0";
  if(!Number.isInteger(port)||port<1||port>65535 || !net.isIP(bind) || bind.includes("%") ||
    !["auto","manual"].includes(mode) || host.length>253 || host.includes("%") ||
    (!net.isIP(host)&&!/^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/.test(host)))
    deny(400,"请填写有效的公网 IP 或域名、监听地址和端口。");
  if(mode==="auto"){
    cert=store+"/current/fullchain.pem";key=store+"/current/privkey.pem";
  } else {
    for(const filename of [cert,key]){
      if(typeof filename!=="string"||!path.isAbsolute(filename)||filename.length>2048||
         filename.includes("\0")||filename.startsWith("\\\\")||filename.startsWith("//"))
        deny(400,"请使用服务器本机证书与私钥的绝对路径。");
      try {
        const stat=fs.statSync(filename);
        if(!stat.isFile()||stat.size>1024*1024)throw Error();
      } catch {deny(400,"请检查证书和私钥文件及读取权限。");}
    }
  }
  return {mode,bind,cert,key,...proxyPorts(body,port),origin:"https://"+authority(host)+(port===443?"":":"+port)};
}
function certJob(request){
  return new Promise(resolve=>{
    const client=net.createConnection(socket);
    let raw="";
    const timeout=setTimeout(()=>client.destroy(),255000);
    client.once("connect",()=>client.write(JSON.stringify(request)+"\n"));
    client.on("error",()=>client.destroy());
    client.on("data",chunk=>{raw+=chunk;if(raw.includes("\n")||raw.length>1024)client.destroy();});
    client.once("close",()=>{
      clearTimeout(timeout);
      try{resolve(JSON.parse(raw).status);}catch{resolve("failed");}
    });
  });
}
async function testAccess(file,enabled){
  try {
    const c=configuration(file);
    tls.createSecureContext(c.material);
    if(!enabled)return "证书与密钥匹配，入口未开启。开启后可检查监听。";
    const name=new URL(c.origin).hostname.replace(/^\[|\]$/g,"");
    const host=c.bind==="0.0.0.0"?"127.0.0.1":c.bind==="::"?"::1":c.bind;
    const ports=[c.port,...Object.values(c.ports??{}).filter(Boolean)];
    await Promise.all(ports.map(port=>new Promise((resolve,reject)=>{
      const client=tls.connect({host,port,servername:net.isIP(name)?undefined:name,
        checkServerIdentity:(_,cert)=>tls.checkServerIdentity(name,cert)},()=>{
          client.end();resolve();
        });
      client.setTimeout(5000,()=>client.destroy(Error()));
      client.once("error",reject);
    })));
    return "本机 HTTPS 握手与证书核验通过。外网还需放行对应端口。";
  } catch{deny(409,"请核对证书有效期、域名、信任链、私钥和监听状态。");}
}
function device(req) {
  const ua=req.headers["user-agent"]||"";
  const platform=/Android/.test(ua)?"Android":/iPhone|iPad/.test(ua)?"iOS":/Windows/.test(ua)?"Windows":
    /Macintosh/.test(ua)?"macOS":/Linux/.test(ua)?"Linux":"未知设备";
  const app=/Edg\//.test(ua)?"Edge":/Chrome\//.test(ua)?"Chrome":/Firefox\//.test(ua)?"Firefox":
    /Safari\//.test(ua)?"Safari":"浏览器";
  return platform+" · "+app;
}
export function security(directory,sessions,access,now,disconnect){
  const root=path.dirname(directory);
  const file=path.join(root,"panel-https.json"), prefs=path.join(root,"panel-policy.json");
  const journal=path.join(root,"panel-security.json");
  const events=read(journal,[]);
  let settings=policy(read(prefs,defaults)), pending=false, notice="";
  function describe(req){
    return {id:randomBytes(16).toString("hex"),created:now(),last:now(),device:device(req),
      ip:req.socket.remoteAddress};
  }
  function record(session,action,result="ok"){
    const {role,device,ip}=session;
    events.unshift({at:now(),role,device,ip,action,result});
    if(events.length>200)events.length=200;
    write(journal,events);
  }
  function info(){
    const row=read(file,{})??{};
    let url,certificate;
    try {url=new URL(row.origin);} catch{}
    const local=access.state(), host=url?.hostname.replace(/^\[|\]$/g,"")??"";
    if(local.configured){
      try {certificate=new X509Certificate(configuration(file).material.cert);}catch{}
    }
    const saved=row.mode==="auto"?read(store+"/status.json"):null;
    const failed=saved?.status==="failed"||!!notice;
    const suggestedHost=Object.values(os.networkInterfaces()).flat().find(r=>r.family==="IPv4"&&!r.internal &&
      !/^(10\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.)/.test(r.address))?.address??"";
    return {...local,astrbotPort:row.astrbotPort??null,llbotPort:row.llbotPort??null,url:url?.origin??"",host,port:url?Number(url.port||443):null,bind:row.bind??"0.0.0.0",
      mode:row.mode??(url?"manual":"auto"),cert:row.mode==="auto"?"":row.cert??"",key:row.mode==="auto"?"":row.key??"",
      issuer:certificate?.issuer?.split("\n").find(s=>s.startsWith("O="))?.slice(2)??certificate?.issuer??"",
      expires:certificate?Date.parse(certificate.validTo):null,automatic:automatic(),suggestedHost,
      status:pending?"pending":failed?"error":certificate?"ready":"idle",
      message:pending?"证书服务正在处理，请稍候。":notice||(failed?"证书签发或续期失败，请检查公网地址和 TCP 80。":
        url&&!certificate?"尚无匹配的有效证书，请申请或检查配置。":"")};
  }
  async function manage(req,me,body){
    const owner=me.role==="admin", local=!me.remote, manage=owner&&local;
    const visible=row=>owner||me===row||!!me.subject&&me.subject===row.subject;
    if(req.method==="GET"){
      return {ok:true,local,manage,publicEndpoints:owner?access.endpoints():undefined,access:manage?info():null,policy:owner?settings:undefined,
        events:owner?events.slice(0,60):[],
        sessions:[...sessions.values()].filter(visible).map(row=>{
          const {id,device,remote,role,created,last,until,ip}=row;
          return {id,device,remote,role,created,last,until,ip,current:row===me};
        })};
    }
    const action=body?.action;
    const done=(message,logout=false)=>({ok:true,message,logout});
    if(action==="revoke"||action==="revoke-all"){
      const victims=[...sessions].filter(([,row])=>visible(row)&&(local||row.remote)&&
        (action==="revoke-all"||body.id===row.id));
      if(!victims.length)deny(403,"没有可下线的设备。");
      for(const [token] of victims)disconnect(token);
      record(me,action==="revoke"?"设备下线":"全部下线");
      return done("已注销选中的登录。",victims.some(([,row])=>row===me));
    }
    if(!manage)deny(403,"请由主人从本机或 SSH 隧道管理连接。");
    if(action==="policy"){
      const next=policy(body);
      write(prefs,next);settings=next;
      for(const [token,row] of sessions){
        if(row.role==="member"&&!next.members)disconnect(token);
        else row.until=Math.min(row.until,row.created+next.hours*3600000);
      }
      record(me,"修改登录策略");return done("登录策略已更新。");
    }
    if(action==="test")return done(await testAccess(file,access.state().enabled));
    if(pending)deny(409,"请等待当前证书任务完成。");
    if(action==="save"){
      if(access.state().enabled)deny(409,"请先关闭公网入口再修改配置。");
      const row=config(body);
      if(row.mode==="manual"){
        try {tls.createSecureContext(configuration(file,row).material);}
        catch{deny(409,"证书与地址、密钥不匹配或证书已过期。");}
      }
      write(file,row);notice="";
      record(me,"保存公网配置");return done("地址已保存，公网入口仍处于关闭状态。");
    }
    if(action==="issue"||action==="renew"){
      const row=info();
      if(!row.host||row.mode!=="auto"||!automatic())deny(409,"请先配置地址并安装自动证书服务。");
      if(action==="issue"&&body.agree!==true)deny(400,"请先确认签发协议。");
      pending=true;
      const label=action==="issue"?"证书申请":"证书续期";
      void certJob({host:row.host,action,agree:body.agree===true}).then(status=>{
        pending=false;
        notice=status==="ready"?"":status==="cooldown"?"刚刚提交过，请在一分钟后再试。":"未能完成证书任务，请检查地址、端口和证书服务日志。";
        record(me,label,notice?"denied":"ok");
      }).catch(()=>{pending=false;notice="证书状态需要核对。";});
      return done(label+"已提交。");
    }
    deny(400,"未知安全操作。");
  }
  return {manage,record,describe,info,policy:()=>settings};
}
