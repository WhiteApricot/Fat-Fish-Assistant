import assert from "node:assert/strict";
import fs from "node:fs";
import {once} from "node:events";
import os from "node:os";
import path from "node:path";
import {randomBytes} from "node:crypto";
import test from "node:test";
import {execFileSync} from "node:child_process";
import {Worker} from "node:worker_threads";
import {panel,unitArgs} from "../panel/server.mjs";

// Some Windows installations select ports forbidden by Fetch (e.g. 6667).
// Probe a high range atomically, without releasing the port before serving.
function listenLocal(server,ready) {
  let attempts=16;
  function bind() {
    function connected() {
      server.off("error",retry);
      ready(server.address().port);
    }
    function retry(error) {
      server.off("listening",connected);
      if (--attempts && ["EADDRINUSE","EACCES"].includes(error.code)) bind();
      else throw error;
    }
    server.once("listening",connected);
    server.once("error",retry);
    server.listen(15000+Math.floor(Math.random()*30000),"127.0.0.1");
  }
  bind();
}

const api="/ffa-bilibili/api/settings";
const alias="测试机";
const unit="fat-fish-core@test.service";
const admin=randomBytes(16).toString("hex");
const viewer=randomBytes(16).toString("hex");
const id=()=>randomBytes(16).toString("hex");
const change={section:"chat",action:"persona",values:["private preference".repeat(350)]};
const host=action=>({section:"host",action,values:[]});

test("systemd controls only allow a fixed user service without a shell",()=>{
  assert.deepEqual(unitArgs("start",unit),["--user","--no-ask-password","start",unit]);
  for (const value of ["sshd.service","fat-fish-core;echo.service","-h",null,[unit]])
    assert.throws(()=>unitArgs("stop",value));
  assert.throws(()=>unitArgs("enable",unit));
  assert.throws(()=>panel({alias,unit,llbotUnit:"sshd.service"},{admin}));
  assert.throws(()=>panel({alias,unit:"ffa-llbot.service"},{admin}));
  assert.throws(()=>panel({alias},{admin:"weak"}));
  assert.throws(()=>panel({alias},{admin,viewer:admin}));
});

test("management and mailbox in an isolated instance",async t=>{
  const tmp=fs.mkdtempSync(path.join(fs.realpathSync.native(os.tmpdir()),"fish-panel-"));
  // Preserve the instance path but exercise user-supplied Windows drive casing.
  const base=process.platform==="win32"?tmp.replace(/^[A-Z]:/,drive=>drive.toLowerCase()):tmp;
  const directory=path.join(base,"private","ffa-dsh-bili-settings");
  fs.mkdirSync(directory,{recursive:true});
  const file=name=>path.join(directory,name+".json");
  const put=(name,value)=>fs.writeFileSync(file(name),JSON.stringify(value));
  const state={status:{},settings:{chat:{persona:"original"}}};
  const calls=[];
  let time=Date.now(),active=true,release;
  const llbotUnit="ffa-llbot.service", qqCalls=[];
  let qqActive=false;
  const run=async(action,target)=>{
    if(target===llbotUnit){
      if(action==="is-active")return {stdout:qqActive?"active":"inactive"};
      qqCalls.push(action);qqActive=action==="start";return;
    }
    assert.equal(target,unit);
    if (action==="is-active") return {stdout:active?"active":"inactive"};
    calls.push(action);
    if (action==="restart") await new Promise(resolve=>{release=resolve;});
    if (action==="stop") throw new Error("uncertain");
    active=true;
  };
  const server=panel({directory,alias,unit,llbotUnit},{admin,viewer,now:()=>time,run});
  t.after(async()=>{
    await new Promise(resolve=>server.close(resolve));
    fs.rmSync(tmp,{force:true,recursive:true});
  });
  const port=await new Promise(resolve=>listenLocal(server,resolve));
  const origin="http://127.0.0.1:"+port;
  async function request(url,cookie="",body,extra={}) {
    const init={headers:{origin,cookie,"content-type":"application/json",...extra}};
    if (body!==undefined) Object.assign(init,{method:"POST",body:JSON.stringify(body)});
    const response=await fetch(origin+url,init);
    const data=await response.json();
    return {status:response.status,data,cookie:response.headers.get("set-cookie")};
  }
  async function login(password) {
    const result=await request("/login","",{password});
    assert.equal(result.status,200);
    assert.match(result.cookie,/HttpOnly; SameSite=Strict/);
    return result.cookie.split(";")[0];
  }
  let token,revision;
  const post=(body,key=id(),extra={})=>request(api,token,body,{
    "if-match":revision,"x-ffa-id":key,"x-ffa-instance":encodeURIComponent(alias),...extra
  });
  const refresh=async()=>{
    const {data,status}=await request(api,token);
    assert.equal(status,200);
    revision=data.panel.revision;
    return data;
  };

  await t.test("authentication, rate limit, origins, static file boundary and role",async()=>{
    assert.equal((await request(api)).status,401);
    assert.equal((await request("/login","",{password:admin},{origin:"https://example.org"})).status,403);
    assert.equal((await request("/login","",{password:admin},{"sec-fetch-site":"cross-site"})).status,403);
    for (let i=0;i<6;i++) assert.equal((await request("/login","",{password:"no"})).status,401);
    assert.equal((await request("/login","",{password:admin})).status,429);
    time+=61000;
    token=await login(viewer);
    assert.equal((await refresh()).panel.capabilities.lifecycle,false);
    assert.equal((await post(host("start"))).status,403);
    assert.equal((await post(host("llbot-start"))).status,403);
    assert.equal((await request("/server.mjs",token)).status,404);
    assert.equal((await request("/logout",token,{})).status,200);
    assert.equal((await request(api,token)).status,401);
    token=await login(admin);
    time+=3600001;
    assert.equal((await request(api,token)).status,401);
    token=await login(admin);
  });
  await t.test("offline, stale, wrong target, unknown operation, revision and shape",async()=>{
    assert.equal((await refresh()).state,null);
    assert.equal((await post(change)).status,409);
    put("state",state);
    assert.equal((await post(change)).status,409);
    await refresh();
    assert.equal((await post(change,id(),{"x-ffa-instance":"another"})).status,400);
    assert.equal((await post(change,"../filename")).status,400);
    assert.equal((await post({...change,section:"unknown"})).status,400);
    assert.equal((await post({...change,values:[1]})).status,400);
    assert.equal((await post({...change,action:"personal",values:["other"]})).status,400);
    assert.equal((await post({...change,values:["x".repeat(4*1024*1024)]})).status,413);
    assert.equal((await post(host("shell"))).status,400);
    assert.equal((await post(host("astrbot"))).status,403);
    fs.utimesSync(file("state"),0,0);
    assert.equal((await refresh()).state,null);
    assert.equal((await post(change)).status,409);
    assert.ok(!fs.existsSync(file("request")));
  });
  await t.test("one publication, conflict detection, receipts and redacted history",async()=>{
    put("state",state);
    await refresh();
    const key=id();
    assert.equal((await post(change,key)).status,202);
    assert.equal((await post(change,key)).status,202);
    assert.equal((await post({...change,values:["new"]},key)).status,409);
    assert.equal((await post(change)).status,409);
    const queued=JSON.parse(fs.readFileSync(file("request")));
    assert.equal(queued.id,key);
    assert.deepEqual(queued.values,change.values);
    fs.unlinkSync(file("request"));
    put("result",{id:key,ok:true,applied:true});
    const {panel:metadata}=await refresh();
    assert.equal(metadata.history.find(item=>item.id===key).result,"applied");
    const {data}=await request("/operations/"+key,token);
    assert.equal(data.entry.result,"applied");
    assert.ok(!("fingerprint" in data.entry));
    assert.equal((await post(change,key)).status,200);
    assert.ok(!fs.existsSync(file("request")));
    const journal=fs.readFileSync(path.join(directory,"panel.jsonl"),"utf8");
    for (const secret of [admin,viewer,token.split("=")[1],change.values[0],directory])
      assert.equal(journal.includes(secret),false);
  });
  await t.test("personal memory receipts belong only to the submitting session",async()=>{
    const key=id(),secret="private memory example";
    put("state",{status:{owner:secret},settings:{chat:{work:{tasks:[secret]},platforms:[secret]}}});
    await refresh();
    const action={section:"memory",action:"search",values:[secret]};
    assert.equal((await post(action,key)).status,202);
    fs.unlinkSync(file("request"));
    put("result",{section:"memory",id:key,ok:true,message:secret});
    assert.equal((await refresh()).result.message,secret);
    assert.equal((await request(api,await login(admin))).data.result,null);
    const reader=await login(viewer);
    assert.ok(!JSON.stringify((await request(api,reader)).data).includes(secret));
    assert.equal((await request("/operations/"+key,reader)).status,403);
    assert.ok(!fs.readFileSync(path.join(directory,"panel.jsonl"),"utf8").includes(secret));
  });
  await t.test("offline start, active service lock and no retry after uncertain outcome",async()=>{
    assert.equal((await refresh()).panel.capabilities.llbot,true);
    assert.equal((await post(host("llbot-start"))).status,200);
    assert.equal((await refresh()).health.components.find(x=>x.name==="LLBot 控制台").status,"ready");
    assert.equal((await post(host("llbot-stop"))).status,200);
    assert.deepEqual(qqCalls,["start","stop"]);
    active=false;
    assert.equal((await refresh()).state,null);
    assert.equal((await post(change)).status,409);
    assert.equal((await post(host("start"))).status,200);
    await refresh();
    const key=id();
    const started=post(host("restart"),key);
    for (let i=0;i<100 && !release;i++) await new Promise(resolve=>setTimeout(resolve,5));
    assert.ok(release);
    try {
      assert.equal((await post(host("restart"),key)).data.entry.result,"pending");
      assert.equal((await post(host("stop"))).status,409);
    } finally {release();}
    assert.equal((await started).status,200);
    const failed=id();
    assert.equal((await post(host("stop"),failed)).status,503);
    assert.equal((await post(host("stop"),failed)).data.entry.result,"pending");
    assert.deepEqual(calls,["start","restart","stop"]);

    // Boot a clean module graph in the same temporary instance. No in-memory
    // lock or idempotency cache survives, and no real service can be started.
    const fresh=new Worker(`
      const {workerData:w,parentPort}=require("node:worker_threads");
      import(w.module).then(({panel})=>{
        const service=panel(w.config,{admin:w.admin,run:async()=>{throw Error("unexpected invocation");}});
        (${listenLocal})(service,port=>parentPort.postMessage(port));
      });
    `,{eval:true,workerData:{module:new URL("../panel/server.mjs",import.meta.url).href,
      config:{directory,alias,unit},admin}});
    try {
      const [port]=await once(fresh,"message");
      const restarted="http://127.0.0.1:"+port;
      const headers={origin:restarted,"content-type":"application/json"};
      const auth=await fetch(restarted+"/login",{method:"POST",headers,body:JSON.stringify({password:admin})});
      const replay=await fetch(restarted+api,{method:"POST",headers:{...headers,
        cookie:auth.headers.get("set-cookie").split(";")[0],"x-ffa-id":failed,"x-ffa-instance":encodeURIComponent(alias)},
        body:JSON.stringify(host("stop"))});
      assert.equal((await replay.json()).entry.result,"pending");
    } finally {await fresh.terminate();}
  });
});



test("desktop adapter checks the owning process and keeps the panel alive after stop",async t=>{
  const python=execFileSync("python",["-c","import sys; print(sys.executable)"],{encoding:"utf8",windowsHide:true}).trim();
  const tmp=fs.mkdtempSync(path.join(fs.realpathSync.native(os.tmpdir()),"fish-desktop-"));
  const directory=path.join(tmp,"private","ffa-dsh-bili-settings");
  const controls=path.join(tmp,"desktop_controls.py");
  const state=path.join(directory,"state.json");
  fs.mkdirSync(directory,{recursive:true});
  fs.writeFileSync(controls,`
from pathlib import Path
import json, sys
instance = Path(sys.argv[sys.argv.index("--instance")+1])
assert instance == Path(__file__).parent
if sys.argv[1] == "health":
    if (instance / "probe-error").exists():
        sys.exit(1)
    print(json.dumps({"pid": None, "platforms": {"configured": ["qq"], "enabled": ["qq"]},
                      "maintenance":{"editable": True, "revision":"a"*64}}))
elif sys.argv[1] == "model-select":
    assert sys.argv[-2:] == ["--revision=" + "a"*64, "--selection=chat-v1"]
    print(json.dumps({"ok":True,"message":"updated"}))
elif sys.argv[1] == "stop":
    (instance / "private" / "ffa-dsh-bili-settings" / "state.json").unlink()
elif sys.argv[1] == "start":
    assert sys.argv[-3:] == ["--platform", "qq", "--select-platforms"]
    print("DESKTOP_MEMORY:ready")
else:
    sys.exit(1)
`);
  const worker=new Worker(`
    const {workerData:w,parentPort}=require("node:worker_threads");
    import(w.module).then(({panel})=>{
      const service=panel(w.config,{admin:w.admin});
      (${listenLocal})(service,port=>parentPort.postMessage(port));
    });
  `,{eval:true,workerData:{module:new URL("../panel/server.mjs",import.meta.url).href,
    config:{directory,alias,controls,python},admin}});
  t.after(async()=>{
    await worker.terminate();
    fs.rmSync(tmp,{force:true,recursive:true});
  });
  const [port]=await once(worker,"message");
  const origin="http://127.0.0.1:"+port;
  const headers={origin,"content-type":"application/json"};
  const login=await fetch(origin+"/login",{method:"POST",headers,body:JSON.stringify({password:admin})});
  headers.cookie=login.headers.get("set-cookie").split(";")[0];
  const get=()=>fetch(origin+api,{headers}).then(r=>r.json());
  const write=async body=>{
    const key=id(), current=await get();
    const response=await fetch(origin+api,{method:"POST",headers:{...headers,
      "x-ffa-id":key,"x-ffa-instance":encodeURIComponent(alias),"if-match":current.panel.revision},
      body:JSON.stringify(body)});
    assert.equal(response.status,200);
    for (let i=0;i<100;i++) {
      const latest=await get();
      const result=latest.panel.history.find(item=>item.id===key)?.result;
      if (result==="completed") return latest;
      assert.equal(result,"accepted");
      await new Promise(resolve=>setTimeout(resolve,50));
    }
    assert.fail("desktop action did not complete");
  };
  fs.writeFileSync(state,JSON.stringify({settings:{},status:{},health:{pid:-1}}));
  assert.equal((await get()).state,null);
  fs.writeFileSync(state,JSON.stringify({settings:{},status:{},health:{pid:process.pid}}));
  assert.ok((await get()).state);
  assert.equal((await write(host("stop"))).state,null);
  const changed=await write({...host("model-select"),values:["a".repeat(64),"chat-v1"]});
  assert.equal(changed.panel.history[0].result,"completed");
  let probed=changed;
  for (let i=0;i<100 && !probed.maintenance;i++) {
    await new Promise(resolve=>setTimeout(resolve,30));
    probed=await get();
  }
  assert.equal(probed.maintenance.revision,"a".repeat(64));
  assert.ok(probed.lastSuccess>0);
  fs.writeFileSync(path.join(tmp,"probe-error"),"");
  const started=await write({...host("start-selected"),values:["qq"]});
  assert.equal(started.lifecycle.state,"done");
  assert.equal(started.panel.capabilities.lifecycle,true);
  let failed=started;
  for(let i=0;i<100 && !(failed.health.checked_at>probed.lastSuccess);i++){
    await new Promise(resolve=>setTimeout(resolve,40));
    failed=await get();
  }
  assert.ok(failed.health.checked_at>probed.lastSuccess);
  assert.equal(failed.lastSuccess,probed.lastSuccess);
  assert.equal(failed.health.lastSuccess,probed.lastSuccess);
  assert.equal(failed.health.components[0].status,"unknown");
});

test("one DSH section renders the shared management navigation and owner settings",async()=>{
  const {runInNewContext}=await import("node:vm");
  const {createRequire}=await import("node:module");
  const local=createRequire(new URL("../panel/package.json",import.meta.url));
  const React=local("react");
  const {renderToStaticMarkup}=local("react-dom/server");
  const source=fs.readFileSync(new URL("../examples/dsh/ffa-bilibili-settings/client.js",import.meta.url),"utf8");
  const registered=[];
  let tab="overview";
  const data={state:{status:{},settings:{"daily-recommendation":{enabled:true},mine:{enabled:true,topics:["主题示例"]},
    chat:{personal:"标准",ownerWeb:true,ownerSources:true,
    commands:{global:true,owner:true},features:{webresearch:true},platforms:[{key:"fixture",label:"测试平台",ownerBound:true,
      groups:[{id:"1",name:"开发群",editable:true,mode:"mention",cooldown:60,commands:true,web:true,sources:true}]}],
      work:{effects:[],tasks:[{id:"job-1",action:"screen.capture",created:1,platform:"qq",state:"running",canCancel:true}]}}}},
    maintenance:{editable:true,providers:["primary"],provider:"primary",segmented:true,release:"sealed",
      snapshots:[{id:"test",verified:true}],upgrade:false,rollback:true},
    usageMode:"developer",platforms:{configured:["qq"],enabled:["qq"]},health:{components:[]}};
  let index;
  const react={...React,useState(initial){
    const position=index++;
    return React.useState(position===0?tab:position===1?data:initial);
  }};
  const registration={effect:fn=>fn(),slots:{inject:(_,fn)=>fn(),
    register:(descriptor,component)=>registered.push({descriptor,component})}};
  runInNewContext(source,{window:{__ModuleLoader__:{load({factory}){factory(()=>react).apply(registration);}}}});
  assert.equal(registered.length,1);
  assert.equal(registered[0].descriptor.label(),"肥鱼助手");
  const render=key=>{
    tab=key;index=0;
    return renderToStaticMarkup(React.createElement(registered[0].component));
  };
  for (const [key,expected] of Object.entries({
    overview:"健康检查",about:"GNU AGPL v3",plugins:"市场插件审核",work:"启动本机 Work APP",chat:"全局联网搜索",private:"私聊偏好",
    access:"群白名单",memory:"/memory status",account:"B 站机器人账号",
    schedules:"兴趣偏好",interaction:"互动范围",maintenance:"验证恢复",
  })) {
    const markup=render(key);
    assert.equal(markup.split('aria-current="page"').length,2,key);
    assert.ok(markup.includes(expected),key);
  }
  for (const [key,labels] of Object.entries({
    overview:["启动所选","打开 AstrBot 设置","关闭核心","Lucky Lillia Bot","启动 LLBot","停止 LLBot","打开 LLBot 设置","主人已绑定","面板往返延迟"],
    work:["请求取消","历史记录","执行中","截图"],access:["群白名单","管理","开发群"],
    memory:["暂停记忆","开启记忆","检索范围","个人记忆","内容卡"],
    maintenance:["回滚到上一版","保存模型","原生分段回复","创建备份","已验证","运行诊断"],
  })) {
    const view=render(key);
    for (const label of labels) assert.ok(view.includes(label),label);
  }
  const daily=render("schedules").split('<h3>每日推荐</h3>')[1].split('</section>')[0];
  for(const label of ["兴趣偏好","添加主题","移除 主题示例","每日最多推荐"]) assert.ok(daily.includes(label),label);
  assert.doesNotMatch(daily,/<section|每日推荐 · 兴趣偏好/);
  assert.doesNotMatch(render("overview"),/后台启动 LLBot|服务控制/);
  data.panel={role:"viewer",host:"Windows"};
  assert.doesNotMatch(render("overview"),/启动所选|关闭核心/);
  for (const key of ["maintenance","memory","work","access","plugins"]) {
    assert.match(render(key),/只读账户/);
    assert.doesNotMatch(render(key),/请求取消|创建备份|检索关键词|开发群|市场插件审核/);
  }
  delete data.panel;
  const prefs=render("private");
  for (const label of ["个人回复长度","私聊自然语言指令","允许私聊联网","展示检索来源","补充人格要求"])
    assert.ok(prefs.includes(label),label);
  assert.doesNotMatch(render("chat"),/个人回复长度|允许私聊联网|展示检索来源/);
  assert.match(render("chat"),/自主更新兴趣/);
  assert.doesNotMatch(render("access"),/选择白名单群聊|接入向导|主人已绑定/);
  assert.doesNotMatch(render("overview"),/连接与安全/);
  data.panel={role:"member",capabilities:{security:true}};
  assert.match(render("security"),/连接与安全/);
  assert.match(render("account"),/功能检查/);
  for (const key of ["chat","overview","private","account","access"]) {
    assert.doesNotMatch(render(key),/全局联网搜索|全局账号黑名单|插件中心|关闭核心|添加群聊|健康检查|B 站机器人账号/);
  }
  assert.match(render("access"),/开发群/);
  data.panel.role="manager";
  assert.match(render("account"),/功能检查/);
  assert.doesNotMatch(render("account"),/B 站机器人账号/);
  assert.match(render("chat"),/全局联网搜索/);
  assert.doesNotMatch(render("chat"),/开发者模式|个人回复长度|自主更新兴趣/);
  data.panel={role:"admin",systemd:true,capabilities:{console:true,lifecycle:true,llbot:true,security:true},
    access:{enabled:false,configured:false}};
  data.resources={cpu:25,memory:{total:20,used:10},disk:{total:20,used:6}};
  data.health.components=[{name:"系统",status:"ready",detail:"systemd 服务运行中，请核对设置快照。"}];
  const overview=render("overview");
  assert.doesNotMatch(overview,/systemd|设置快照|默认模型|插件目录/);
  for (const label of ["打开 LLBot 设置","打开 AstrBot 设置","连接与安全","CPU 使用率","内存已用","磁盘已用","25%","50%","30%"])
    assert.ok(overview.includes(label),label);
});

test("DSH personal receipts require the original page nonce",async t=>{
  const tmp=fs.mkdtempSync(path.join(fs.realpathSync.native(os.tmpdir()),"fish-private-"));
  const directory=path.join(tmp,"private","ffa-dsh-bili-settings");
  fs.mkdirSync(directory,{recursive:true});
  const plugin=(await import("../examples/dsh/ffa-bilibili-settings/server.mjs?private-test")).default;
  let handler;
  plugin.apply({effect(){},connection:{requestRejection(req){
    return req.headers.cookie==="dsh=valid"?undefined:401;
  }},webServer:{register(route){handler=route.handler;}}});
  const previous=process.env.FFA_DSH_BILI_SETTINGS_DIR;
  process.env.FFA_DSH_BILI_SETTINGS_DIR=directory;
  t.after(()=>{
    if (previous===undefined) delete process.env.FFA_DSH_BILI_SETTINGS_DIR;
    else process.env.FFA_DSH_BILI_SETTINGS_DIR=previous;
    fs.rmSync(tmp,{recursive:true,force:true});
  });
  const owner=id();
  const put=(name,value)=>fs.writeFileSync(path.join(directory,name+".json"),JSON.stringify(value));
  put("state",{status:{},settings:{}});
  let revision;
  async function request(view,body,cookie="dsh=valid") {
    const headers={cookie,"if-match":revision,host:"127.0.0.1",origin:"http://127.0.0.1","content-type":"application/json","x-ffa-view":view};
    let code,data;
    await handler({headers,method:body?"POST":"GET",socket:{remoteAddress:"127.0.0.1"},
      async *[Symbol.asyncIterator](){yield Buffer.from(JSON.stringify(body));}},
      {writeHead(n){code=n;},end(raw){data=JSON.parse(raw);}});
    return {code,data};
  }
  const query={section:"memory",action:"search",values:["term"]};
  assert.equal((await request(owner,undefined,"")).code,401);
  assert.equal((await request(owner,query,"dsh=forged")).code,401);
  assert.equal((await request(undefined,query)).code,403);
  assert.equal((await request(owner,query)).code,409);
  revision=(await request(owner)).data.revision;
  assert.match(revision,/^[a-f0-9]{64}$/);
  put("state",{status:{},settings:{chat:{persona:"elsewhere"}}});
  assert.equal((await request(owner,query)).code,409);
  assert.equal((await request(owner,host("stop"))).code,409);
  // A read-only review query reaches its own parameter checks even with a stale revision.
  assert.equal((await request(owner,{...host("plugin-reviews"),values:["invalid"]})).code,400);
  assert.equal(fs.existsSync(path.join(directory,"request.json")),false);
  const updated=(await request(owner)).data.revision;
  assert.notEqual(updated,revision);
  revision=updated;
  const queued=await request(owner,query);
  assert.equal(queued.code,202);
  put("result",{id:queued.data.id,section:"memory",message:"private"});
  assert.equal((await request(id())).data.result,null);
  assert.equal((await request(undefined)).data.result,null);
  assert.equal((await request(owner)).data.result.message,"private");
  put("result",{id:id(),section:"memory",message:"other process"});
  assert.equal((await request(owner)).data.result,null);
  const trust=action=>({section:"group",action:"trust-"+action,values:["qq","123","on"]});
  fs.unlinkSync(path.join(directory,"request.json"));
  assert.equal((await request(owner,trust("confirm"))).code,409);
  const review=await request(owner,trust("review"));
  assert.equal(review.code,202);
  fs.unlinkSync(path.join(directory,"request.json"));
  assert.equal((await request(id(),trust("confirm"))).code,409);
  assert.equal((await request(owner,{...trust("confirm"),values:["qq","124","on"]})).code,409);
  assert.equal((await request(owner,trust("confirm"))).code,202);
  const confirmed=JSON.parse(fs.readFileSync(path.join(directory,"request.json")));
  assert.deepEqual(confirmed.values,["qq","123",review.data.id]);
  assert.equal((await request(owner,trust("confirm"))).code,409);
  const requestFile=path.join(directory,"request.json");
  const group=(action,value)=>({section:"group",action,values:["lark","123",value]});
  fs.unlinkSync(requestFile);
  const search=await request(owner,group("memory-search","term"));
  assert.equal(search.code,202);
  put("result",{id:search.data.id,section:"memory",message:"private group memory"});
  assert.equal((await request(id())).data.result,null);
  assert.equal((await request(owner)).data.result.message,"private group memory");
  for (const [kind,value] of [["moderator","ou_user"],["memory-delete","a".repeat(24)],["memory-reset","reset"]]) {
    fs.unlinkSync(requestFile);
    const pending=await request(owner,group(kind+"-review",value));
    assert.equal(pending.code,202);
    fs.unlinkSync(requestFile);
    assert.equal((await request(id(),group(kind+"-confirm",value))).code,409);
    assert.equal((await request(owner,group(kind+"-confirm","wrong"))).code,409);
    const wrong=kind==="memory-delete"?"memory-reset":"memory-delete";
    assert.equal((await request(owner,group(wrong+"-confirm",value))).code,409);
    assert.equal((await request(owner,group(kind+"-confirm",value))).code,202);
    assert.deepEqual(JSON.parse(fs.readFileSync(requestFile)).values,["lark","123",pending.data.id]);
  }
  revision=undefined;
  fs.unlinkSync(path.join(directory,"request.json"));
  assert.equal((await request(undefined,{section:"chat",action:"web-on",values:[]})).code,202);
});

test("Linux controls keep owner data and desktop consoles locked",async t=>{
  const python=execFileSync("python",["-c","import sys; print(sys.executable)"],{encoding:"utf8",windowsHide:true}).trim();
  const tmp=fs.mkdtempSync(path.join(fs.realpathSync.native(os.tmpdir()),"fish-desktop-"));
  const directory=path.join(tmp,"private","ffa-dsh-bili-settings");
  const controls=path.join(tmp,"desktop_controls.py");
  const state=path.join(directory,"state.json");
  fs.mkdirSync(directory,{recursive:true});
  fs.writeFileSync(controls,`
from pathlib import Path
import json, sys
instance = Path(sys.argv[sys.argv.index("--instance")+1])
assert instance == Path(__file__).parent
assert sys.argv[sys.argv.index("--systemd-unit")+1] == "fat-fish-core@test.service"
if sys.argv[1]=="health":
    print(json.dumps({"pid": None, "platforms":{"configured":["lark"],"enabled":[]},
                      "maintenance":{"editable":False}}))
elif sys.argv[1]=="plugin-reviews":
    print(json.dumps({"reviews":[]}))
elif sys.argv[1]=="start":
    assert sys.argv[-3:]==["--platform","lark","--select-platforms"]
else:
    raise ValueError("Unexpected action")
`);
  const worker=new Worker(`
    const {workerData:w,parentPort}=require("node:worker_threads");
    import(w.module).then(({panel})=>{
      const service=panel(w.config,{admin:w.admin,run:async()=>({stdout:"active"})});
      (${listenLocal})(service,port=>parentPort.postMessage(port));
    });
  `,{eval:true,workerData:{module:new URL("../panel/server.mjs",import.meta.url).href,
    config:{directory,alias,unit,controls,python},admin}});
  t.after(async()=>{
    await worker.terminate();
    fs.rmSync(tmp,{force:true,recursive:true});
  });
  const [port]=await once(worker,"message");
  const origin="http://127.0.0.1:"+port;
  const headers={origin,"content-type":"application/json"};
  const login=await fetch(origin+"/login",{method:"POST",headers,body:JSON.stringify({password:admin})});
  headers.cookie=login.headers.get("set-cookie").split(";")[0];
  const get=()=>fetch(origin+api,{headers}).then(r=>r.json());
  fs.writeFileSync(state,JSON.stringify({status:{owner:"请先核验主人身份。"}}));
  let response=await get();
  const post=body=>fetch(origin+api,{method:"POST",headers:{...headers,"x-ffa-id":id(),
    "x-ffa-instance":encodeURIComponent(alias),"if-match":response.panel.revision},body:JSON.stringify(body)});
  assert.equal(response.panel.awaitingOwner,true);
  assert.equal(response.panel.capabilities.settings,false);
  assert.equal(response.panel.capabilities.desktop,false);
  assert.equal(response.panel.capabilities.plugins,true);
  for (const key of ["llbot","llbot-start","llbot-stop","astrbot"])
    assert.equal((await post(host(key))).status,403);
  assert.equal((await post(change)).status,409);
  assert.deepEqual((await (await post(host("plugin-reviews"))).json()).reviews,[]);
  for (let i=0;i<100&&!response.platforms;i++) {
    await new Promise(resolve=>setTimeout(resolve,40));response=await get();
  }
  assert.deepEqual(response.platforms.configured,["lark"]);
  assert.equal(response.maintenance.editable,false);
  assert.equal((await post({...host("start-selected"),values:["lark"]})).status,200);
  for (let i=0;i<100;i++) {
    response=await get();
    if (response.lifecycle.state==="done") return;
    await new Promise(resolve=>setTimeout(resolve,40));
  }
  assert.fail("Selected Linux launch did not complete");
});
