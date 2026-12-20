import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import fs from "node:fs/promises";
import http from "node:http";
import {execFileSync} from "node:child_process";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {once} from "node:events";
import {consoles} from "../panel/console.mjs";

async function listen(t,server) {
  server.listen(0,"127.0.0.1");
  await once(server,"listening");
  t.after(()=>{server.close();server.closeAllConnections();});
  return server.address().port;
}
async function fixture(t,build) {
  let active=true;
  const requests=[];
  const app=http.createServer((req,res)=>{
    requests.push(req);
    res.writeHead(200,{"Set-Cookie":"upstream_secret=forbidden","Access-Control-Allow-Origin":"*"});
    if(req.url==="/api/v1/plugins/meme_manager/views/app") {
      return res.end(JSON.stringify({status:"ok",data:{
        content_path:"/api/v1/plugins/meme_manager/views/app/_t/test-plugin-scoped-asset-token-123/"
      }}));
    }
    res.end(req.url==="/"? "<title>LLBot</title>":"ok");
  });
  app.on("upgrade",(req,socket)=>{
    requests.push(req);
    socket.on("error",()=>socket.destroy());
    socket.write("HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Accept: fake\r\n\r\n");
  });
  const port=await listen(t,app);
  const config=build?await build(port):{};
  const bridge=consoles(config,key=>active && key==="owner",build?undefined:{
    llbot:async()=>({port,auth:"sensitive-hash",public:{app:"llbot"}}),
    astrbot:async()=>({port,auth:"sensitive-bearer",public:{app:"astrbot",user:"demo"}}),
  });
  t.after(()=>bridge.close());
  const panel=http.createServer((req,res)=>bridge.open(req,res,req.headers["x-test-owner"]));
  const base="http://127.0.0.1:"+await listen(t,panel);
  const open=async(app,role="owner")=>fetch(base+"/console/"+app,{headers:{"x-test-owner":role},redirect:"manual"});
  const login=async app=>{
    const response=await open(app);
    assert.equal(response.status,303);
    const location=new URL(response.headers.get("location"));
    assert.equal(location.hostname,app==="llbot"?"127.0.0.2":"127.0.0.3");
    assert.equal(location.port,new URL(base).port);
    assert.match(location.hash,/^#[a-f0-9]{64}$/);
    assert.equal(location.search,"");
    const {origin}=location;
    const bootstrap=await fetch(location);
    assert.equal(bootstrap.status,200);
    assert.match(bootstrap.headers.get("content-security-policy"),/script-src 'nonce-/);
    assert.doesNotMatch(await bootstrap.text(),/sensitive/);
    const exchange=(source=origin)=>fetch(origin+"/_ffa/session",{method:"POST",
      headers:{"content-type":"application/json",origin:source},body:JSON.stringify({ticket:location.hash.slice(1)})});
    assert.equal((await exchange("https://outside.invalid")).status,403);
    const session=await exchange();
    assert.equal(session.status,200);
    assert.equal((await exchange()).status,403);
    const data=await session.json();
    assert.doesNotMatch(JSON.stringify(data),/sensitive/);
    const cookies=session.headers.getSetCookie();
    assert.match(cookies[0],/HttpOnly; Path=\/; SameSite=Strict/);
    assert.doesNotMatch(cookies.join(" "),/sensitive/);
    const cookie=cookies.map(c=>c.split(";")[0]).join("; ");
    return {origin,cookie,data};
  };
  return {port,login,open,requests,revoke(){active=false;}};
}

test("local apps require separate one-use handoffs and reject cross-site or expired access",async t=>{
  const f=await fixture(t);
  assert.equal((await f.open("llbot","viewer")).status,403);
  const ll=await f.login("llbot"), astro=await f.login("astrbot");
  const headers={cookie:ll.cookie};
  assert.equal((await fetch(ll.origin)).status,403);
  assert.equal((await fetch(astro.origin,{headers})).status,403);
  assert.equal((await fetch(ll.origin,{method:"POST",headers})).status,403);
  assert.equal((await fetch(ll.origin,{headers:{...headers,origin:astro.origin}})).status,403);
  await new Promise((resolve,reject)=>{
    http.get(ll.origin,{headers:{...headers,host:"untrusted.invalid"}},res=>{
      res.resume();
      try {assert.equal(res.statusCode,403);resolve();} catch(e){reject(e);}
    }).on("error",reject);
  });
  assert.equal(f.requests.length,0);
  const resp=await fetch(ll.origin+"/api/status",{headers:{...headers,origin:ll.origin,"x-webui-token":"fake"}});
  assert.equal(await resp.text(),"ok");
  assert.equal(resp.headers.get("set-cookie"),null);
  assert.equal(resp.headers.get("access-control-allow-origin"),null);
  assert.equal(f.requests[0].headers.cookie,"webui_token_"+f.port+"=sensitive-hash");
  assert.equal(f.requests[0].headers["x-webui-token"],"sensitive-hash");
  assert.equal((await fetch(astro.origin+"/api/status",{headers:{cookie:astro.cookie}})).status,200);
  assert.equal(f.requests[1].headers.authorization,"Bearer sensitive-bearer");
  assert.equal(f.requests[1].headers.cookie,undefined);
  f.revoke();
  assert.equal((await fetch(ll.origin,{headers})).status,403);
  assert.equal(f.requests.length,2);
});

test("websocket upgrades check same origin and existing streams close after panel logout",async t=>{
  const f=await fixture(t);
  const {origin,cookie}=await f.login("llbot");
  const upgrade=source=>new Promise((resolve,reject)=>{
    http.get(origin+"/events",{headers:{cookie,origin:source,connection:"Upgrade",upgrade:"websocket",
      "sec-websocket-version":"13","sec-websocket-key":"MDEyMzQ1Njc4OWFiY2RlZg=="}}
    ).on("upgrade",(_,socket)=>resolve(socket)).on("error",reject);
  });
  await assert.rejects(upgrade("https://outside.invalid"));
  assert.equal(f.requests.length,0);
  const socket=await upgrade(origin);
  assert.equal(f.requests.length,1);
  const closed=once(socket,"close",{signal:AbortSignal.timeout(3500)});
  f.revoke();
  socket.resume();
  await closed;
});

test("LLBot reads a managed installation and dynamic port, exposing only an opaque placeholder",async t=>{
  const tmp=await fs.mkdtemp(path.join(await fs.realpath(os.tmpdir()),"ffa-console-"));
  t.after(()=>fs.rm(tmp,{recursive:true,force:true}));
  const llbotRoot=path.join(tmp,"managed");
  const home=path.join(tmp,"llbot");
  await fs.mkdir(llbotRoot);
  await fs.mkdir(path.join(home,"bin/llbot/data"),{recursive:true});
  await fs.writeFile(path.join(home,"bin/llbot/data/webui_token.txt"),"sensitive-demo\n");
  await fs.writeFile(path.join(llbotRoot,"installation.json"),JSON.stringify({components:{llbot:{path:home}}}));
  const f=await fixture(t,async port=>{
    await fs.writeFile(path.join(llbotRoot,"llbot-launch.json"),JSON.stringify({path:home,port}));
    return {llbotRoot};
  });
  const {origin,cookie}=await f.login("llbot");
  const hash=createHash("sha256").update("sensitive-demo").digest("hex");
  assert.ok(!cookie.includes(hash));
  assert.equal((await fetch(origin+"/api/status",{headers:{cookie}})).status,200);
  assert.equal(f.requests[0].headers.cookie,undefined);
  assert.equal(f.requests[1].headers["x-webui-token"],hash);
});

test("Linux console uses the registered distribution and refuses detached service",async t=>{
  const home=await fs.mkdtemp(path.join(await fs.realpath(os.tmpdir()),"ffa-managed-"));
  t.after(()=>fs.rm(home,{recursive:true,force:true}));
  await fs.mkdir(path.join(home,"bin/llbot/data"),{recursive:true});
  await fs.writeFile(path.join(home,"bin/llbot/data/webui_token.txt"),"fixture-only");
  const config={unit:"fat-fish-core.service",llbotHome:home};
  const f=await fixture(t,async port=>Object.assign(config,{llbotPort:port}));
  assert.equal((await f.open("llbot")).status,503);
  config.llbotUnit="ffa-llbot.service";
  await f.login("llbot");
});

test("AstrBot login consumes the native launcher result without exposing a bearer and retains second factor", async t=>{
  const root=await fs.mkdtemp(path.join(await fs.realpath(os.tmpdir()),"ffa-astr-"));
  t.after(()=>fs.rm(root,{recursive:true,force:true}));
  const python=execFileSync(process.platform==="win32"?"python":"python3",["-c","import sys;print(sys.executable)"],{encoding:"utf8"}).trim();
  const launcher=path.join(root,"dashboard_login.py");
  const mock=async(port,mode)=>{
    const info={token:"sensitive-bearer",user:"owner",password_upgrade_required:true,expires:Math.floor(Date.now()/1000)+60};
    const fragment=mode==="automatic"?"#ffa-login="+encodeURIComponent(JSON.stringify(info)):"";
    const out=JSON.stringify({ok:true,data:{mode,url:"http://127.0.0.1:"+port+"/"+fragment}});
    await fs.writeFile(launcher,"print("+JSON.stringify(out)+")\n");
  };
  const f=await fixture(t,async port=>{
    await mock(port,"automatic");
    return {python,controls:path.join(root,"desktop_controls.py"),directory:path.join(root,"private/ffa-dsh-bili-settings")};
  });
  const auto=await f.login("astrbot");
  assert.equal(auto.data.password_upgrade_required,true);
  await fetch(auto.origin+"/api/stats",{headers:{cookie:auto.cookie}});
  assert.equal(f.requests.at(-1).headers.authorization,"Bearer sensitive-bearer");
  await mock(f.port,"two_factor");
  const manual=await f.login("astrbot");
  assert.equal(manual.data.manual,true);
  await fetch(manual.origin+"/api/stats",{headers:{cookie:manual.cookie}});
  assert.equal(f.requests.at(-1).headers.authorization,undefined);
});

test("AstrBot scopes opaque iframe resources to opened views without forwarding dashboard credentials",async t=>{
  const f=await fixture(t);
  const {origin,cookie}=await f.login("astrbot");
  const token="test-plugin-scoped-asset-token-123";
  const meme="/api/v1/plugins/meme_manager/views/app/_t/"+token+"/";
  const memory="/api/v1/plugins/astrbot_plugin_livingmemory/views/dashboard/_t/"+token+"2/";
  const bridge="/api/plugin/page/bridge-sdk.js?asset_token="+token;
  const sandbox=(pathname,extra={})=>new Promise((resolve,reject)=>{
    const headers={"sec-fetch-site":"cross-site",origin:"null","sec-fetch-dest":"script",...extra};
    http.get(origin+pathname,{headers},response=>{
      response.resume();
      resolve(response);
    }).on("error",reject);
  });
  assert.equal((await sandbox(meme+"a_manage/index.html")).statusCode,403);
  const metadata=await fetch(origin+"/api/v1/plugins/meme_manager/views/app",{headers:{cookie}});
  assert.equal((await metadata.json()).data.content_path,meme);
  const native=f.requests.shift();
  assert.equal(native.headers.authorization,"Bearer sensitive-bearer");
  assert.equal(native.headers["accept-encoding"],"identity");
  assert.equal((await sandbox(meme+"?asset_token="+token,{"sec-fetch-dest":"iframe"})).statusCode,200);
  assert.equal((await sandbox(meme+"a_manage/index.html?asset_token="+token)).statusCode,200);
  assert.equal((await sandbox(bridge)).statusCode,200);
  assert.equal((await sandbox(bridge+"-wrong")).statusCode,403);
  assert.equal((await sandbox(meme.replace("meme_manager","other")+"private.js")).statusCode,403);
  assert.equal((await sandbox(meme+"style.css",{origin:"https://outside.invalid"})).statusCode,403);
  assert.equal((await sandbox(meme+"style.css?asset_token=other")).statusCode,403);
  assert.equal((await sandbox("/api/config",{cookie})).statusCode,403);
  assert.equal((await fetch(origin+memory,{headers:{cookie}})).status,200);
  for(const file of ["assets/app.min.js","vendor/lucide-subset.js","assets/styles.min.css"]) {
    const result=await sandbox(memory+file);
    assert.equal(result.statusCode,200);
    assert.equal(result.headers["access-control-allow-origin"],"*");
  }
  for(const req of f.requests) {
    assert.equal(req.headers.authorization,undefined);
    assert.equal(req.headers.cookie,undefined);
  }
  f.revoke();
  assert.equal((await sandbox(memory+"assets/app.min.js")).statusCode,403);
  assert.equal((await sandbox(bridge)).statusCode,403);
});
