import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import {pathToFileURL} from "node:url";
import {execFile} from "node:child_process";
import {promisify} from "node:util";
import {randomBytes,createHmac,createHash,timingSafeEqual} from "node:crypto";
import plugin,{browserRequestAllowed,configureStandalone,readSafe,supportsHostAction} from "../examples/dsh/ffa-bilibili-settings/server.mjs";

const read = name => fs.readFileSync(new URL(name,import.meta.url),"utf8");
const actions = JSON.parse(read("actions.json"));
const sourceVersion = read("../plugins/fat_fish_core/metadata.yaml").match(/^version:\s*([0-9.]+)/m)?.[1];
const files = new Map([
  ["/ffa-bilibili/FatFish.svg",["image/svg+xml",read("../examples/dsh/ffa-bilibili-settings/FatFish.svg")]],
  ["/",["text/html",read("index.html")]],
  ["/react.js",["text/javascript",read("node_modules/react/umd/react.production.min.js")]],
  ["/dom.js",["text/javascript",read("node_modules/react-dom/umd/react-dom.production.min.js")]],
  ["/boot.js",["text/javascript",read("boot.js")]],
  ["/settings.js",["text/javascript",read("../examples/dsh/ffa-bilibili-settings/client.js")]],
]);
const digest = value => createHash("sha256").update(value).digest("hex");
const nonce = () => randomBytes(24).toString("hex");
const revision = state => digest(JSON.stringify(state?.settings ?? null));
const fail = (status,error) => { throw Object.assign(new Error(error),{status}); };

export function unitArgs(action,unit) {
  if (typeof unit!=="string" || !["start","restart","stop","is-active"].includes(action) ||
      (unit!=="ffa-llbot.service" && !/^fat-fish-core(?:@[a-z0-9_-]+)?\.service$/.test(unit))) fail(403,"服务或操作不可用。");
  return ["--user","--no-ask-password",action,unit];
}
async function systemd(action,unit) {
  return promisify(execFile)("/usr/bin/systemctl",unitArgs(action,unit),{timeout:100000});
}
async function payload(req) {
  const chunks=[];
  let size=0;
  for await (const chunk of req) {
    size+=chunk.length;
    if (size>4096) fail(413,"请求过大。");
    chunks.push(chunk);
  }
  try { return JSON.parse(Buffer.concat(chunks).toString()); }
  catch { fail(400,"请求格式错误。"); }
}
function validate(body) {
  const {section,action,values}=body??{};
  if (!body || Object.keys(body).length!==3 || !/^[a-z-]+$/.test(section) ||
      typeof section!=="string" || typeof action!=="string" || !/^[a-z-]{1,48}$/.test(action) ||
      !Array.isArray(values) || values.some(x=>typeof x!=="string")) fail(400,"无效操作。");
  if (section==="host") {
    if (!supportsHostAction(action) || values.length>3) fail(400,"不支持此宿主操作。");
    return; // The shared host adapter also checks platform selections and package digests.
  }
  if (action==="personal" && !["简短","标准","详细"].includes(values[0])) fail(400,"回复长度无效。");
  const range=actions[section]?.[action];
  if (!Array.isArray(range) || values.length<range[0] || values.length>range[1] ||
      values.some(x=>!x.trim() || [...x].length>(action==="persona"?300:150) ||
        /[\x00-\x08\x0b\x0c\x0e-\x1f]/.test(x) || (action!=="persona" && /[\r\n\t]/.test(x))))
    fail(400,"不支持的设置或参数。");
}

export function panel(config,{admin,viewer,now=Date.now,run=systemd}) {
  const {directory,alias,unit}=config;
  if (typeof admin!=="string" || admin.trim().length<14 || (viewer!==undefined && (typeof viewer!=="string" || viewer.trim().length<14 || viewer===admin)))
    throw Error("请为管理和只读账户分别配置至少 14 位的不同口令。");
  if (typeof alias!=="string" || !/^[\p{L}\d _-]{1,32}$/u.test(alias??"") || !path.isAbsolute(directory) ||
      path.basename(directory)!=="ffa-dsh-bili-settings" || path.basename(path.dirname(directory))!=="private" ||
      path.relative(directory,fs.realpathSync.native(directory))!=="") throw Error("实例配置无效。");
  const {llbotUnit}=config;
  if (unit==="ffa-llbot.service" || (llbotUnit!==undefined && (!unit || llbotUnit!=="ffa-llbot.service"))) fail(403,"QQ 服务配置无效。");
  if (unit!==undefined) unitArgs("is-active",unit);
  const bridge=!!(config.python && config.controls);
  configureStandalone(config);
  let route;
  plugin.apply({effect(){},webServer:{register(value){route=value;}}});
  const sessions=new Map(), attempts=[], recent=new Map();
  const journal=path.join(directory,"panel.jsonl");
  if (fs.existsSync(journal)) {
    const st=fs.lstatSync(journal);
    if (!st.isFile() || st.nlink!==1) throw Error("审计文件无效。");
    for (const line of fs.readFileSync(journal,"utf8").split("\n").filter(Boolean)) {
      const item=JSON.parse(line);
      if (item.id && item.alias===alias) recent.set(item.id,item);
    }
  }
  function log(role,action,result,extra={}) {
    const item={at:now(),alias,role,action,result,...extra};
    fs.appendFileSync(journal,JSON.stringify(item)+"\n",{mode:0o600,flush:true});
    if (item.id && item.alias===alias) recent.set(item.id,item);
  }
  const publicEntry=({at,alias,role,action,result,id})=>({at,alias,role,action,result,id});
  async function serviceStatus(target=unit) {
    try {return (await run("is-active",target)).stdout.trim()==="active"?"ready":"offline";}
    catch(e) {return e.code===3?"offline":"unknown";}
  }
  async function currentState() {
    if (unit && await serviceStatus()!=="ready") return null;
    const state=await readSafe(directory,"state.json",25000);
    if (!unit && config.controls && state) {
      const pid=state.health?.pid;
      if (!Number.isSafeInteger(pid) || pid<1) return null;
      try { process.kill(pid,0); } catch { return null; }
    }
    return state;
  }
  let writing=false;
  const server=http.createServer(async(req,res)=>{
    const send=(code,data)=>{res.writeHead(code,{"Content-Type":"application/json; charset=utf-8"});res.end(JSON.stringify(data));};
    res.setHeader("Cache-Control","no-store");
    res.setHeader("X-Content-Type-Options","nosniff");
    res.setHeader("Content-Security-Policy","default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; style-src 'self' 'unsafe-inline'; img-src 'self' data:");
    try {
      const host="127.0.0.1:"+req.socket.localPort;
      if (req.headers.host!==host || !browserRequestAllowed(req) ||
          (req.method==="POST" && req.headers.origin!=="http://"+host)) fail(403,"请从本机面板访问。");
      const post=req.method==="POST";
      if (!post && files.has(req.url)) {
        const [type,data]=files.get(req.url);
        res.writeHead(200,{"Content-Type":type+"; charset=utf-8"});res.end(data);return;
      }
      const cookie="fish_"+req.socket.localPort;
      const token=req.headers.cookie?.split(/;\s*/).find(x=>x.startsWith(cookie+"="))?.slice(cookie.length+1);
      const session=sessions.get(token);
      for (const [key,value] of sessions) if (value.until<=now()) {
        sessions.delete(key);
        log(value.role,"expired","ok");
      }
      if (post && req.url==="/login") {
        while (attempts.length && attempts[0]<=now()-60000) attempts.shift();
        const {password}=await payload(req)??{};
        if (attempts.length>=6) fail(429,"尝试过于频繁，请稍后重试。");
        const matches=secret=>secret && typeof password==="string" &&
          timingSafeEqual(Buffer.from(digest(secret)),Buffer.from(digest(password)));
        const role=matches(admin)?"admin":matches(viewer)?"viewer":null;
        if (!role) { attempts.push(now());log("anonymous","login","denied");fail(401,"口令不正确。"); }
        const key=nonce();
        sessions.delete(token);
        sessions.set(key,{role,until:now()+3600000});
        res.setHeader("Set-Cookie",cookie+"="+key+"; Path=/; HttpOnly; SameSite=Strict");
        log(role,"login","ok");return send(200,{ok:true});
      }
      if (!session || !sessions.has(token)) fail(401,"请重新登录。");
      const {role}=session;
      if (post && req.url==="/logout") {
        sessions.delete(token);log(role,"logout","ok");
        res.setHeader("Set-Cookie",cookie+"=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0");
        return send(200,{ok:true});
      }
      if (!post && req.url.startsWith("/operations/")) {
        if (role!=="admin") fail(403,"只读账户不能查看操作明细。");
        const entry=recent.get(req.url.slice("/operations/".length));
        if (!entry) fail(404,"没有此操作。");
        return send(200,{ok:true,entry:publicEntry(entry)});
      }
      if (req.url!==route.path) fail(404,"此入口不可用。");
      const forward=async body=>{
        const input={receiptOwner:digest(token).slice(0,32),acceptsState:state=>req.headers["if-match"]===revision(state),
          operationId:req.headers["x-ffa-id"],method:req.method,headers:req.headers,socket:req.socket,
          async *[Symbol.asyncIterator](){yield Buffer.from(JSON.stringify(body));}};
        let code,data;
        await route.handler(input,{writeHead(n){code=n;},end(raw){data=JSON.parse(raw);}});
        return {code,data};
      };
      if (!post) {
        const {code,data}=await forward();
        if (!data.ok) return send(code,data);
        const stat=await fs.promises.stat(path.join(directory,"state.json")).catch(()=>null);
        if (unit) {
          const status=await serviceStatus();
          if (status!=="ready") data.state=null;
          data.health.checked_at=now();
          const qqService=data.health.components.find(row=>row.name==="LLBot 控制台");
          if (qqService && llbotUnit) {
            qqService.status=await serviceStatus(llbotUnit);
            qqService.detail="服务状态由 systemd 提供，请另行核对 QQ 在线状态。";
          }
          data.health.components[0]={name:"肥鱼助手核心",status:status==="ready"&&!data.state?"degraded":status,
            detail:status==="ready"?"systemd 服务运行中，请核对设置快照。":"请核对用户服务状态。"};
        }
        if (!unit && config.controls && !await currentState()) data.state=null;
        const lifecycle=recent.get(data.lifecycle?.operationId);
        if (lifecycle?.result==="accepted" && data.lifecycle.state!=="running") {
          const {id,action,role:actor,fingerprint}=lifecycle;
          log(actor,action,data.lifecycle.state==="done"?"completed":"rejected",{id,fingerprint});
        }
        const receipt=data.result;
        if (receipt?.id && ["queued","pending"].includes(recent.get(receipt.id)?.result)) {
          const {id,action,role:actor,fingerprint}=recent.get(receipt.id);
          log(actor,action,receipt.applied===false || !receipt.ok?"rejected":"applied",{id,fingerprint});
        }
        const canManage=role==="admin";
        const desktop=bridge && !unit;
        data.panel={alias,role,source:"mailbox",awaitingOwner:canManage && !!data.state?.status?.owner && !data.state?.settings,
          capabilities:{settings:canManage && !!data.state?.settings,lifecycle:canManage && (!!unit || desktop),
            llbot:canManage && (!!llbotUnit || desktop),desktop:canManage && desktop,plugins:canManage && bridge,platforms:canManage && bridge,maintenance:canManage && bridge},
          host:unit?"Linux":process.platform==="win32"?"Windows":"Linux",
          version:sourceVersion,revision:revision(data.state),sampled:stat?.mtimeMs,systemd:!!unit,
          history:[...recent.values()].slice(-12).reverse().map(publicEntry)};
        if (!canManage) {
          // Project a small explicit status view. Future task and identity fields
          // must not silently expand the viewer's access.
          const features=data.state?.settings?.chat?.features;
          data.panel.history=[];
          data.panel.revision=null;
          const summary=health=>({checked_at:health.checked_at,components:health.components.map(({name,status})=>({name,status}))});
          return send(code,{ok:true,panel:data.panel,health:summary(data.health),bili_health:summary(data.bili_health),
            state:data.state?{status:{},settings:{chat:{features:{webresearch:features?.webresearch===true,
              naturalcommand:features?.naturalcommand===true}}}}:null});
        }
        return send(code,data);
      }
      const body=await payload(req);
      validate(body);
      const listing=body.section==="host" && body.action==="plugin-reviews";
      if (role!=="admin") fail(403,"只读账户不能修改设置。");
      const id=req.headers["x-ffa-id"];
      if (!/^[a-f0-9]{32}$/.test(id??"") || req.headers["x-ffa-instance"]!==encodeURIComponent(alias))
        fail(400,"请重新选择实例。");
      const action=body.section+"."+body.action;
      if (listing) {
        if (!bridge) fail(403,"此宿主未配置插件管理。");
        if (!sessions.has(token) || session.until<=now()) fail(401,"请重新登录。");
        const {code,data}=await forward(body);
        return send(code,data);
      }
      // Bind retries to the original payload without retaining preference or feedback text.
      const fingerprint=createHmac("sha256",admin).update(JSON.stringify([alias,action,body.values])).digest("hex");
      const operation={id,fingerprint};
      if (recent.has(id)) {
        const previous=recent.get(id);
        if (previous.action!==action || previous.fingerprint!==fingerprint) fail(409,"请求编号已使用。");
        if (previous.result==="rejected") fail(409,"原操作未通过，请核对操作记录。");
        return send(previous.result==="queued"?202:200,{ok:true,id,message:"已受理过此请求，请核对操作记录。",entry:publicEntry(previous)});
      }
      if (writing) fail(409,"有操作正在执行，请稍后再试。");
      writing=true;
      try {
        const state=await currentState();
        if (req.headers["if-match"]!==revision(state)) fail(409,"设置已更改，请刷新后核对。");
        if (body.section!=="host" && !state?.settings) fail(409,state?.status?.owner?"请先在聊天平台核验主人身份。":"核心离线或快照过期。");
        if (!unit && body.section==="host" && (!config.python || !config.controls)) fail(403,"尚未配置桌面控制。");
        const qqService=llbotUnit && body.section==="host" && ["llbot-start","llbot-stop"].includes(body.action);
        const service=qqService || (unit && body.section==="host" && ["start","stop","restart"].includes(body.action));
        if (service && body.values.length) fail(400,"服务操作无需附加参数。");
        if (unit && body.section==="host" && !service &&
            (!bridge || ["astrbot","llbot","llbot-start","llbot-stop"].includes(body.action)))
          fail(403,"此宿主不支持桌面操作。");
        if (!sessions.has(token) || session.until<=now()) fail(401,"请重新登录。");
        log(role,action,"pending",operation);
        if (service) {
          if (qqService) await run(body.action.slice(6),llbotUnit);
          else await run(body.action,unit);
          log(role,action,"completed",operation);
          return send(200,{ok:true,id,message:"服务操作完成，请核对最新状态。"});
        }
        const {code,data}=await forward(body);
        log(role,action,data.ok?(code===202?"queued":data.completed?"completed":"accepted"):code===503?"pending":"rejected",operation);
        return send(code,data);
      } finally {writing=false;}
    } catch (e) {send(e.status??503,{ok:false,error:e.status?e.message:"操作结果待核对，请检查状态和操作记录。"});}
  });
  return server;
}

if (process.argv[1] && import.meta.url===pathToFileURL(process.argv[1]).href) {
  const config=JSON.parse(fs.readFileSync(process.argv[2],"utf8").replace(/^\uFEFF/,""));
  const port=config.port??6210;
  if (!Number.isInteger(port)||port<1024||port>65535) throw Error("端口无效");
  const options={admin:process.env.FFA_PANEL_PASSWORD,viewer:process.env.FFA_PANEL_VIEWER};
  delete process.env.FFA_PANEL_PASSWORD;
  delete process.env.FFA_PANEL_VIEWER;
  panel(config,options).listen(port,"127.0.0.1",()=>console.log("肥鱼助手 http://127.0.0.1:"+port));
}
