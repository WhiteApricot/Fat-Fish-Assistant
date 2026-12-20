// The management process owns QR challenges. The browser never supplies a UID,
// a path or an authentication token for the platform.
import {execFile} from "node:child_process";
import path from "node:path";

const failure = (status, message) => { throw Object.assign(new Error(message), {status}); };
const unavailable = () => failure(503, "无法调用 B 站账号工具，请检查本机配置。");

async function invoke(config, payload) {
  const {python, controls, directory} = config;
  if (![python, controls, directory].every(p=>typeof p==="string" && path.isAbsolute(p)) ||
      path.basename(controls)!=="desktop_controls.py" ||
      path.basename(directory)!=="ffa-dsh-bili-settings" ||
      path.basename(path.dirname(directory))!=="private") unavailable();
  const args=["-I","-B","-X","utf8",controls,"bili-account","--instance",path.dirname(path.dirname(directory))];
  const output=await new Promise(resolve=>{
    const child=execFile(python,args,{timeout:['check','refresh'].includes(payload.action)?54000:30000,maxBuffer:65536,windowsHide:true},
      (error, stdout)=>resolve(error ? "" : stdout));
    child.stdin.on("error",()=>{});
    child.stdin.end(JSON.stringify(payload));
  });
  try { return JSON.parse(output); } catch { unavailable(); }
}

const hour=3600000;
export function createBiliAccount(config, run=invoke, now=Date.now) {
  let pending, busy=false, nextQR=0, timer, started=false, reading;
  const read=()=>reading??=run(config,{action:"status"}).finally(()=>{reading=undefined;});
  function schedule(delay) {
    if (!started) return;
    clearTimeout(timer);
    timer=setTimeout(async()=>{
      let next=hour;
      try {
        const result=await run(config,{action:"refresh"});
        if (!result?.ok) next=60000;
        else if (result.checkedAt) next=Math.max(1000,Math.min(hour,result.checkedAt+hour-now()));
      } catch { next=60000; }
      schedule(next);
    },delay);
    timer.unref?.();
  }
  async function account(body, owner, role="admin", principal) {
    if (!owner || typeof owner!=="string" || !["admin","manager","member","viewer"].includes(role))
      failure(403, "请重新登录。");
    if (!body || Object.keys(body).length!==1 || !["status","check","qr","poll","cancel"].includes(body.action))
      failure(400, "不支持此账号操作。");
    let {action}=body;
    const canCheck=role==="admin" || role==="manager";
    if (action==="check" && (!canCheck || (role==="manager" &&
        (typeof principal!=="string" || !principal || principal.length>200))))
      failure(403, "仅主人和全局管理员可检查功能。");
    if (!["status","check"].includes(action) && role!=="admin") failure(403, "仅主人可管理登录。");
    let expired=false;
    if (busy && action!=="status") failure(409, "上一项账号操作还未结束，请稍后再试。");
    if (pending && pending.secret.expiresAt<=now() && action!=="status") {
      expired=action==="poll" && pending.owner===owner;
      pending=null;
    }
    if (action==="cancel" || expired) {
      if (pending?.owner===owner) pending=null;
      action="status";
    }
    if (action==="poll" && pending?.owner!==owner) failure(409, "当前页面没有有效二维码，请重新生成。");
    if (action==="qr" && now()<nextQR) failure(429, "请稍后再生成二维码。");
    if (action==="poll" && now()<pending.nextPoll) failure(429, "请稍后再查询扫码状态。");
    if (action==="qr") { nextQR=now()+3000; pending=null; }
    if (action==="poll") pending.nextPoll=now()+2000;
    if (action!=="status") busy=true;
    try {
      const payload={action};
      if (action==="poll") payload._challenge=pending.secret;
      if (action==="check") payload._principal=role==="admin"?"owner":"manager:"+principal;
      const out=await (action==="status"?read():run(config,payload));
      if (!out?.ok) {
        if (action==="poll") pending=null;
        if (out?.reason==="quota") failure(429,"每人 5 分钟内最多检查 5 次，请稍后再试。");
        if (out?.reason==="busy") failure(409,"正在检查功能，请稍后查看结果。");
        unavailable();
      }
      const {_challenge,ok,configured,enabled,login,checkedAt,note,canScan,capabilities,qr}=out;
      const rows=(capabilities||[]).map(({kind,name,status,detail})=>({kind,name,status,detail}));
      const data={ok,checkedAt,canCheck,capabilities:rows,canScan:false,
        note:checkedAt?"以下为最近一次核验结果。":"等待首次功能核验。"};
      if (role==="admin") {
        Object.assign(data,{configured,enabled,login,note,canScan});
        if (qr) data.qr=qr;
        if (expired) data.qr={state:"expired",note:"二维码已过期，请重新扫码。"};
      }
      if (action==="qr" && _challenge) pending={owner,secret:_challenge,nextPoll:now()+2000};
      if (action==="poll" && !["waiting","scanned"].includes(qr?.state)) pending=null;
      if (action==="poll" && qr?.state==="verified") schedule(1000);
      return data;
    } finally { if (action!=="status") busy=false; }
  }
  account.start=()=>{
    if (!started && (run!==invoke || (config.python && config.controls))) { started=true; schedule(1000); }
  };
  account.close=()=>{started=false;clearTimeout(timer);pending=null;};
  return account;
}
