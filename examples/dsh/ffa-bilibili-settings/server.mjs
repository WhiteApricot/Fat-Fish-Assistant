import fs from 'node:fs';
import os from 'node:os';
import { createBiliAccount } from './bili-account.mjs';
import path from 'node:path';
import { createHash, randomBytes } from 'node:crypto';
import { execFile, spawn } from 'node:child_process';

const route = '/ffa-bilibili/api/settings';
const instanceFile = new URL('./local-instance.json', import.meta.url);
let pinned;
export function configureStandalone(config) {
  if (pinned) throw new Error('One instance per management process');
  pinned = Object.freeze({...config});
}
async function instanceConfig() {
  return pinned ?? JSON.parse(await fs.promises.readFile(instanceFile, 'utf8'));
}

async function localDirectory() {
  const value = pinned?.directory ?? process.env.FFA_DSH_BILI_SETTINGS_DIR ?? (await instanceConfig()).directory;
  if (typeof value !== 'string' || !path.isAbsolute(value)
      || path.basename(value) !== 'ffa-dsh-bili-settings' || path.basename(path.dirname(value)) !== 'private') {
    throw new Error('尚未配置肥鱼助手的设置目录。');
  }
  const stat = await fs.promises.lstat(value);
  if (!stat.isDirectory() || stat.isSymbolicLink() || path.relative(value, await fs.promises.realpath(value)) !== '') {
    throw new Error('请为肥鱼助手选择本机上的设置目录。');
  }
  return value;
}

export function browserRequestAllowed(req, connection) {
  if (!['127.0.0.1', '::1', '::ffff:127.0.0.1'].includes(req.socket?.remoteAddress)) return false;
  const host = req.headers?.host ?? '';
  if (!/^(localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?$/i.test(host)) return false;
  const site = req.headers['sec-fetch-site'];
  if (site && !['same-origin', 'none'].includes(site)) return false;
  const origin = req.headers.origin;
  const sameOrigin = origin === 'http://' + host || origin === 'https://' + host;
  if (origin && !sameOrigin) return false;
  if (req.method === 'GET') return true;
  if (req.method !== 'POST' || req.headers['content-type']?.split(';')[0] !== 'application/json') return false;
  if (sameOrigin || (!origin && site === 'same-origin')) return true;
  // The desktop shell forwards its authenticated requests after stripping Origin and Sec-Fetch-Site.
  // Verify the forwarded session with the Host rather than trusting any cookie presented on loopback.
  return !origin && !site && !!req.headers.cookie && typeof connection?.requestRejection === 'function'
    && connection.requestRejection(req) == null;
}

export async function readSafe(directory, name, maxAgeMs = Infinity) {
  const target = path.join(directory, name);
  try {
    const stat = await fs.promises.lstat(target);
    if (!stat.isFile() || stat.nlink !== 1 || stat.size > (name === 'state.json' ? 262144 : 16384) || stat.mtimeMs > Date.now() + 5000 || Date.now() - stat.mtimeMs > maxAgeMs) return null;
    return JSON.parse(await fs.promises.readFile(target, 'utf8'));
  } catch {
    return null;
  }
}

async function settingsPending(directory) {
  for (const name of ['request.json', 'processing.json']) {
    if (await fs.promises.lstat(path.join(directory, name)).then(() => true, () => false)) return true;
  }
  return false;
}

function respond(res, code, payload) {
  res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(JSON.stringify(payload));
}

function enqueue(dir, request, id = randomBytes(16).toString("hex")) {
  const target = path.join(dir, 'request.json');
  if (fs.existsSync(target) || fs.existsSync(path.join(dir, 'processing.json'))) {
    return null;
  }
  const temporary = path.join(dir, '.' + randomBytes(16).toString('hex'));
  try {
    fs.writeFileSync(temporary, JSON.stringify({ ...request, id, created_at: Date.now() / 1000 }), { flag: 'wx', mode: 0o600 });
    const lock = path.join(dir, '.publishing');
    try { fs.mkdirSync(lock); }
    catch (error) { if (error.code === 'EEXIST') return null; throw error; }
    try {
      if (fs.existsSync(target) || fs.existsSync(path.join(dir, 'processing.json'))) return null;
      fs.renameSync(temporary, target);
    } finally { fs.rmdirSync(lock); }
  } finally {
    if (fs.existsSync(temporary)) fs.unlinkSync(temporary);
  }
  return id;
}

let lifecycle = null;
const hostErrors = Object.freeze({
  llbot_port_blocked: "Windows 无法绑定 LLBot 管理端口，请检查本机端口限制。",
  llbot_port_conflict: "LLBot 管理端口正由其他服务使用，请检查端口设置。",
  llbot_unconfigured: "请先为当前实例配置 LLBot 安装目录和客户端令牌。",
  llbot_launch_failed: "LLBot 启动失败，请检查官方发行包和本机启动日志。",
  llbot_unavailable: "LLBot 管理页暂未就绪，请检查本机启动日志。",
});

function hostResult(output) {
  const marker = typeof output === "string" ? output.match(/^DESKTOP_RESULT:([a-z_]+)\s*$/m)?.[1] : undefined;
  return marker === "dashboard_port" || marker === "llbot_login" || Object.hasOwn(hostErrors, marker) ? marker : undefined;
}

async function hostCommand(directory, action, values = null) {
  const { python, controls, llbotPort = 3080, llbotRoot } = await instanceConfig();
  const port = Number(llbotPort);
  if (![python, controls].every(value => typeof value === "string" && path.isAbsolute(value)) ||
      path.basename(controls) !== "desktop_controls.py" || !Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error("Unconfigured local controls");
  }
  const files = await Promise.all([fs.promises.stat(python), fs.promises.stat(controls)]);
  if (!files.every(file => file.isFile())) throw new Error("Unconfigured local controls");
  const instance = path.dirname(path.dirname(directory));
  const argv = ["-B", controls, action, "--instance", instance];
  if (pinned?.unit) {
    argv.unshift("-I");
    argv.push("--systemd-unit", pinned.unit);
  } else argv.push("--llbot-port", String(port));
  if (!pinned?.unit && ["llbot", "llbot-start", "llbot-stop", "health", "start", "restart", "stop"].includes(action) && typeof llbotRoot === "string" && path.isAbsolute(llbotRoot)) {
    argv.push("--llbot-root", llbotRoot);
  }
  if (values !== null) {
    for (const platform of values) argv.push("--platform", platform);
    argv.push("--select-platforms");
  }
  return { python, argv };
}

let hostProbe = null;
let successfulProbe = null;
const settingsRevision = state => createHash("sha256").update(JSON.stringify(state?.settings ?? null)).digest("hex");
async function refreshHostHealth(directory, explicit) {
  const now = Date.now();
  const cooldown = explicit ? 3000 : 30000;
  if (hostProbe?.directory === directory && (hostProbe.running || now - hostProbe.started < cooldown)) return;
  const probe = {directory, started: now, running: true, result: hostProbe?.directory === directory ? hostProbe.result : null};
  hostProbe = probe;
  try {
    const {python, argv} = await hostCommand(directory, "health");
    execFile(python, argv, {windowsHide: true, timeout: 5000, maxBuffer: 32768}, (error, stdout) => {
      probe.running = false;
      try {
        const data=error ? null : JSON.parse(stdout);
        const checkedAt=Date.now();
        if (data && typeof data==="object" && Object.hasOwn(data,"pid") && hostProbe===probe)
          successfulProbe={directory,checkedAt};
        probe.result={checkedAt,data};
      } catch {
        probe.result = {checkedAt: Date.now(), data: null};
      }
    });
  } catch {
    probe.running = false;
    probe.result = {checkedAt: now, data: null};
  }
}

function runtimeHealthDetail(current) {
  return ({
    waiting_for_handshake: "等待 DeepSeek Harness 启动握手。",
    runtime_not_configured: "尚未配置 DeepSeek Harness 任务环境。",
    handshake_verified: "本次启动握手已通过。",
    handshake_timeout: "DeepSeek Harness 启动握手超时。",
    handshake_failed: "无法完成 DeepSeek Harness 层的启动握手。",
  })[current?.runtime_reason] ?? ({
    ready: "本次启动的任务环境检查已通过。",
    degraded: "本次启动的任务环境检查未通过。",
    disabled: "未启用任务环境。",
  })[current?.runtime] ?? "等待任务环境启动检查。";
}

export function biliHealthView(probe, snapshot) {
  const host = probe?.data;
  const current = host?.pid && snapshot?.pid === host.pid ? snapshot : null;
  return {checked_at: probe?.checkedAt ?? null, components: [
    {name:"B 站资料目录", status:host ? (host.bili_data ? "ready" : "offline") : "unknown",
      detail:"检查已配置的 B 站资料目录是否可写。"},
    {name:"FFmpeg 可见性", status:host ? (host.bili_media ? "ready" : "offline") : "unknown",
      detail:"检查实例能否找到 FFmpeg。实际提取画面和声音需要再核验隔离运行环境。"},
    {name:"B 站私信读取", status:current?.bilibili ?? "unknown",
      detail:current?.bilibili === "ready" ? "近期已确认肥鱼助手能读取 B 站私信。日常私信仅限主人。" : "近期未确认 B 站私信可读。"},
    {name:"B 站深度阅读环境", status:current?.runtime ?? "unknown", detail:runtimeHealthDetail(current)}
  ]};
}

const memoryDetails = Object.freeze({
  ready: "长期记忆已就绪。",
  starting: "长期记忆正在启动，尚未就绪。",
  unavailable: "长期记忆暂不可用，请检查记忆配置和向量服务。",
  disabled: "长期记忆已停用。",
  unknown: "长期记忆状态待确认。"
});

export function lifecycleResult(action, code, output) {
  const detail = hostResult(output);
  const result = { action, state: code === 0 ? "done" : "failed", detail, detailMessage: hostErrors[detail] };
  if (action === "start" || action === "restart") {
    const marker = output.match(/^DESKTOP_MEMORY:([a-z_]+)\s*$/m)?.[1];
    if (Object.hasOwn(memoryDetails, marker)) {
      result.memoryMessage = (action === "start" ? "上次启动检查时，" : "上次重启检查时，") + memoryDetails[marker];
    }
  }
  return result;
}

function ticks() {
  return os.cpus().reduce(([idle,total],{times})=>[
    idle+times.idle,total+Object.values(times).reduce((a,b)=>a+b,0)
  ],[0,0]);
}
let previous=ticks(), lastSample;
export function resources(directory) {
  const sampled=Date.now();
  if (lastSample && sampled-lastSample.sampled<950) return lastSample;
  const [idle,total]=ticks();
  const elapsed=total-previous[1];
  const cpu=elapsed>0?Math.min(100,Math.max(0,Math.round(100*(1-(idle-previous[0])/elapsed)))):null;
  previous=[idle,total];
  let available=os.freemem(),disk=null;
  if (process.platform==='linux') {
    try {
      const kb=fs.readFileSync('/proc/meminfo','utf8').match(/^MemAvailable:\s+(\d+)/m);
      if (kb) available=Number(kb[1])*1024;
    } catch {}
  }
  try {
    const {bfree,blocks,bsize}=fs.statfsSync(directory);
    disk={used:(blocks-bfree)*bsize,total:blocks*bsize};
  } catch {}
  lastSample={cpu,memory:{used:os.totalmem()-available,total:os.totalmem()},disk,uptime:os.uptime(),load:os.loadavg()[0],sampled};
  return lastSample;
}

export function healthView(probe, snapshot) {
  const host = probe?.data;
  const running = host && Number.isInteger(host.pid) && host.pid > 0;
  const current = running && snapshot?.pid === host.pid ? snapshot : null;
  const reportsMemory = running && Object.hasOwn(host, "memory_status");
  const memory = reportsMemory && typeof host.memory_status === "string" && Object.hasOwn(memoryDetails, host.memory_status)
    ? host.memory_status : "unknown";
  const settingsReady = current && host.dashboard !== false;
  const coreReady = settingsReady && (!Object.hasOwn(host, "core_ready") || host.core_ready === true)
    && (!reportsMemory || memory === "ready" || memory === "disabled");
  const coreDetail = settingsReady ? (coreReady ? "核心设置服务和管理端口已就绪。" : "设置服务已响应，核心尚未完全就绪。")
    : running ? "进程已启动，等待核心状态。" : host ? "核心未运行。" : "暂未取得本机状态。";
  const row = (name, status, detail) => ({name, status, detail});
  const enabled = host?.platforms?.enabled;
  const platform = (id, name, status, detail) => Array.isArray(enabled) && !enabled.includes(id)
    ? row(name, "disabled", "未选择启动。") : row(name, status, detail);
  return {checked_at: probe?.checkedAt ?? null, components: [
    row("肥鱼助手核心", coreReady ? "ready" : running ? "degraded" : host ? "offline" : "unknown",
        coreDetail + (reportsMemory ? memoryDetails[memory] : "")),
    row("长期记忆", memory, memoryDetails[memory]),
    platform("qq", "QQ", current?.qq_configured === false ? "disabled" : host?.qq ?? "unknown",
        current?.qq_configured === false ? "未启用。" : host?.qq === "ready" ? "QQ 已连接，机器人账号核验通过。"
          : host?.qq === "offline" ? "QQ 当前未连接。" : "等待近期连接和账号核验。"),
    platform("lark", "飞书", current?.feishu ?? "unknown", ({
      ready: "长连接已建立。", offline: "长连接尚未建立。", disabled: "未启用。"
    })[current?.feishu] ?? "暂无可核验的长连接状态。"),
    platform("bilibili", "Bilibili", current?.bilibili ?? "unknown", ({
      ready: "近期私信读取已验证账号。", disabled: "未配置账号或私信服务。"
    })[current?.bilibili] ?? "暂无近期账号回执。"),
    row("DeepSeek Harness 任务环境", current?.runtime ?? "unknown", runtimeHealthDetail(current)),
    row("Work APP", current?.work ?? "unknown", current?.work_detail ?? "等待核心上报设备状态。"),
    row("LLBot 控制台", host?.llbot ?? "unknown", ({
      ready: "本机管理页已响应。", offline: "LLBot 不在运行中。", degraded: "本机管理端口不可用。"
    })[host?.llbot] ?? "暂未核验本机管理页。")
  ]};
}

const maintenanceActions = new Set(["model-select","segments-on","segments-off","backup-create",
  "backup-verify","release-upgrade","release-rollback"]);
export function supportsHostAction(action) {
  if (maintenanceActions.has(action)) return true;
  return pluginActions.has(action) || ["start", "restart", "stop", "start-selected", "restart-selected",
    "mode-developer", "mode-daily", "astrbot", "llbot", "llbot-start", "llbot-stop"].includes(action);
}
const pluginActions = new Set(["plugin-reviews", "plugin-feedback", "plugin-feedback-source", "plugin-feedback-apply", "plugin-feedback-dismiss", "plugin-dialog-on", "plugin-dialog-off", "plugin-adapt", "plugin-draft-allow", "plugin-draft-deny", "plugin-analyze", "plugin-approve", "plugin-reject", "plugin-revoke", "plugin-tools-on", "plugin-tools-global", "plugin-tools-off"]);
const reviewsInProgress = new Set();

function reviewTarget(name, digest) {
  return typeof name === "string" && /^[_\p{ID_Start}][_\p{ID_Continue}]*$/u.test(name)
    && typeof digest === "string" && /^[a-f0-9]{64}$/.test(digest);
}

function publicFeedback(report, name) {
  if (report == null) return;
  if (!report || !reviewTarget(name,report.id)
      || !["source","proposal","active","native","conflict","existing","uncertain"].includes(report.status)
      || typeof report.summary !== "string" || typeof report.impact !== "string"
      || ![report.files,report.tests].every(arr=>Array.isArray(arr)&&arr.every(v=>typeof v==="string"))) {
    throw new Error("Invalid feedback");
  }
  const {id,status,summary,impact,files,tests}=report;
  return {id,status,summary,impact,files,tests};
}

function publicReview(item) {
  if (!item || !reviewTarget(item.plugin, item.sha256)
      || !["pending", "approved", "installed"].includes(item.status)
      || typeof item.analysis !== "string"
      || ["display_name","author","suggestion","impact_summary","approval_summary"].some(k=>item[k]!==undefined && typeof item[k]!=="string")
      || ["guided_advice","risk_override","high_risk"].some(k=>item[k]!==undefined && typeof item[k]!=="boolean")
      || (item.risk_notes!==undefined && (!Array.isArray(item.risk_notes)||item.risk_notes.some(k=>typeof k!=="string")))
      || (item.warnings!==undefined && (!Array.isArray(item.warnings)||item.warnings.some(k=>typeof k!=="string")))
      || (item.capabilities!==undefined && (!Array.isArray(item.capabilities)||item.capabilities.some(k=>typeof k!=="string")))
      || !["issues", "permissions", "adaptations"].every(key =>
        Array.isArray(item[key]) && item[key].every(line => typeof line === "string"))
      || (item.tools !== undefined && (!Array.isArray(item.tools) || !item.tools.every(name => typeof name === "string" && name.trim())))
      || (item.link_dialog_available !== undefined && typeof item.link_dialog_available !== "boolean")
      || (item.link_dialog_enabled !== undefined && typeof item.link_dialog_enabled !== "boolean")
      || (item.owner_tools !== undefined && typeof item.owner_tools !== "boolean")
      || (item.tool_sha256 !== undefined && !reviewTarget(item.plugin,item.tool_sha256))
      || (item.tool_scope !== undefined && !["off","owner","global"].includes(item.tool_scope))
      || (item.review_level !== undefined && !["notice","confirm","blocked"].includes(item.review_level))
      || typeof item.can_analyze !== "boolean"
      || (item.source_id!==undefined&&!reviewTarget(item.plugin,item.source_id))
      || (item.draft_only!==undefined&&typeof item.draft_only!=="boolean")
      || typeof item.requires_alias_verification !== "boolean"
      || typeof item.can_approve !== "boolean" || typeof item.can_revoke !== "boolean") {
    throw new Error("Invalid plugin review");
  }
  const {plugin, sha256, status, issues, analysis, permissions, adaptations, can_approve, can_revoke, can_analyze, requires_alias_verification} = item;
  return {plugin, sha256, status, issues, analysis, permissions, adaptations, can_approve, can_revoke, can_analyze, requires_alias_verification,
    feedback:publicFeedback(item.feedback,item.plugin), source_id:item.source_id, draft_only:item.draft_only, display_name:item.display_name, author:item.author, capabilities:item.capabilities, suggestion:item.suggestion, warnings:item.warnings,
    guided_advice:item.guided_advice, impact_summary:item.impact_summary, approval_summary:item.approval_summary,
    risk_notes:item.risk_notes, risk_override:item.risk_override, high_risk:item.high_risk,
    review_level:item.review_level, tool_scope:item.tool_scope, tool_sha256:item.tool_sha256,
    link_dialog_available:item.link_dialog_available, link_dialog_enabled:item.link_dialog_enabled,
    tools:item.tools ?? [], owner_tools:item.owner_tools ?? false};
}

// Offline controls use the same local instance as lifecycle actions. Never pass arbitrary CLI options.
async function pluginAction(dir, body, res) {
  const {action, values} = body;
  const listing = action === "plugin-reviews";
  const reporting = action === "plugin-feedback";
  const feedbackAction = ["plugin-feedback-source","plugin-feedback-apply","plugin-feedback-dismiss"].includes(action);
  const globalReport = reporting && values[0] === "" && values[1] === "";
  const accepted = action === "plugin-approve" && ["accept-risk","alias-verified-risk"].includes(values[2]);
  const verified = action === "plugin-approve" && ["alias-verified","alias-verified-risk"].includes(values[2]);
  const sourceAction=["plugin-adapt","plugin-draft-allow","plugin-draft-deny"].includes(action);
  const catalog = (sourceAction || feedbackAction || action==="plugin-tools-on" || action==="plugin-tools-global")
    && reviewTarget(values[0], values[2]);
  if (reporting && (typeof values[2] !== "string" || !values[2].trim()
      || [...values[2]].length > 800 || /[\x00-\x08\x0b-\x1f\x7f]/.test(values[2]))) {
    return respond(res, 400, {ok:false, error:"请用 1 到 800 个字描述遇到的问题。"});
  }
  if (((sourceAction||feedbackAction)&&!catalog)||!pluginActions.has(action) || (listing ? values.length !== 0
      : values.length !== (reporting || verified || accepted || catalog ? 3 : 2) || (!globalReport && !reviewTarget(values[0], values[1])))) {
    return respond(res, 400, {ok:false, error:"插件标识、操作或包摘要无效，请刷新审核列表。"});
  }
  const key = JSON.stringify([dir, values[0]]);
  if (!listing && reviewsInProgress.has(key)) {
    return respond(res, 409, {ok:false, error:"正在处理此插件，请稍后刷新。"});
  }
  if (!listing) reviewsInProgress.add(key);
  try {
    const {python, argv} = await hostCommand(dir, action);
    if (!listing && !globalReport) argv.push("--plugin", values[0], "--sha256", values[1]);
    if (accepted) argv.push("--accept-risk");
    if (verified) argv.push("--alias-verified");
    if (catalog) argv.push(sourceAction||feedbackAction?"--source-id":"--tool-sha256", values[2]);
    const {error, stdout} = await new Promise((resolve,reject) => {
      const child = execFile(python, ["-X", "utf8", ...argv],
        {windowsHide:true, timeout:reporting||feedbackAction?300000:sourceAction||action==="plugin-dialog-on"?200000:action === "plugin-analyze" ? 110000 : 30000, maxBuffer:2 * 1024 * 1024},
        (error, stdout) => resolve({error, stdout}));
      // Never expose the problem text on the child process command line.
      if (reporting) {
        child.stdin.on("error",reject);
        child.stdin.end(JSON.stringify({problem:values[2].trim()}),"utf8");
      }
    });
    const result = JSON.parse(stdout);
    if (result?.ok === false && typeof result.message === "string" && result.message) {
      return respond(res, 409, {ok:false, error:result.message});
    }
    if (error) throw error;
    if (listing && Array.isArray(result?.reviews)) {
      return respond(res, 200, {ok:true, reviews:result.reviews.map(publicReview)});
    }
    if (listing || result?.ok !== true || typeof result.message !== "string" || !result.message) {
      throw new Error("Missing receipt");
    }
    hostProbe = null;
    return respond(res, 200, {ok:true, message:result.message});
  } catch {
    return respond(res, 503, {ok:false, error:listing
      ? "读取插件审核列表失败，请检查本机控制入口和肥鱼助手版本。"
      : "未能确认操作结果，请刷新审核列表核对后再试。"});
  } finally {
    if (!listing) reviewsInProgress.delete(key);
  }
}

async function maintenanceAction(directory, action, values) {
  const target = ["model-select","backup-verify"].includes(action);
  if (values.length !== (target ? 2 : 1) || values.some(x=>typeof x!=="string")
      || !/^[a-f0-9]{64}$/.test(values[0])
      || (target && !/^[a-zA-Z0-9_.:-]{1,80}$/.test(values[1]))) throw Error("Invalid maintenance selector");
  const {python,argv}=await hostCommand(directory,action);
  argv.push("--revision="+values[0]);
  if (target) argv.push("--selection="+values[1]);
  try {
    return await new Promise((resolve,reject)=>{
      execFile(python,["-X","utf8",...argv],{windowsHide:true,timeout:action.startsWith("release-")?0:600000,maxBuffer:8192},(error,stdout)=>{
        if (error) return reject(error);
        try {
          const reply=JSON.parse(stdout);
          if (reply.ok!==true || typeof reply.message!=="string") throw Error("Missing receipt");
          resolve(reply.message);
        } catch (err) { reject(err); }
      });
    });
  } finally { hostProbe=null; }
}

async function hostAction(directory, requestAction, values, operationId) {
  if (maintenanceActions.has(requestAction)) return maintenanceAction(directory,requestAction,values);
  const selected = ["start-selected", "restart-selected"].includes(requestAction);
  const action = selected ? requestAction.slice(0, -"-selected".length) : requestAction;
  if (!["mode-developer", "mode-daily", "start", "restart", "stop", "astrbot", "llbot", "llbot-start", "llbot-stop"].includes(action)) throw new Error("Unknown local action");
  const set = new Set(values);
  if (set.size !== values.length || values.some(item => !["qq", "lark", "bilibili"].includes(item))
      || (values.length && !selected)) throw new Error("Invalid platform selection");
  const {python, argv} = await hostCommand(directory, action, selected ? values : null);
  if (["start", "restart", "stop"].includes(action)) {
    if (lifecycle?.state === "running") throw new Error("Lifecycle busy");
    const child = spawn(python, ["-X", "utf8", ...argv], { windowsHide: true, stdio: ["ignore", "pipe", "ignore"] });
    lifecycle = { action, state: "running", operationId };
    let output = "";
    child.stdout.setEncoding("utf8");
    child.stdout.on("data", chunk => { output = (output + chunk).slice(-2048); });
    child.on("error", () => { hostProbe = null; });
    child.on("close", code => {
      lifecycle = {...lifecycleResult(action, code, output),operationId};
      hostProbe = null;
    });
    return "已提交服务操作。页面会显示启动、重启或关闭结果。";
  }
  await new Promise((resolve, reject) => execFile(python, argv, { windowsHide: true, timeout: 40000 }, (error, stdout) => {
    hostProbe = null;
    const hint = hostErrors[hostResult(stdout)];
    if (error && hint) reject(new LLBotHostError(hint));
    else if (error) reject(error);
    else resolve();
  }));
  if (action === "mode-daily" || action === "mode-developer") return "已更新肥鱼助手使用模式。";
  if (action === "llbot-stop") return "LLBot 已停止，QQ 收发已暂停。";
  return action === "llbot-start" ? "LLBot 已启动，请核对 QQ 在线状态。" : "已在浏览器打开本机管理页。";
}

class LLBotHostError extends Error {}

// A mailbox is shared by the panel and desktop. Never return a private receipt
// to another page, session or process, including after a management restart.
let privateReceipt, trustReview;
function receiptOwner(req) {
  return pinned ? req.receiptOwner : req.headers["x-ffa-view"];
}
export default {
  name: 'ffa-bilibili-settings',
  inject: ['webServer', 'connection'],
  apply(ctx) {
    if (!pinned) {
      const logo = fs.readFileSync(new URL('./FatFish.svg', import.meta.url));
      const removeLogo = ctx.webServer.register({
        kind: 'exact', path: '/ffa-bilibili/FatFish.svg',
        handler(req, res) {
          if (req.method !== 'GET' && req.method !== 'HEAD') {
            res.writeHead(405, {Allow: 'GET, HEAD'});
            return res.end();
          }
          res.writeHead(200, {'Content-Type':'image/svg+xml','X-Content-Type-Options':'nosniff',
            'Content-Security-Policy':"default-src 'none'; sandbox"});
          res.end(req.method === 'HEAD' ? undefined : logo);
        },
      });
      ctx.effect(() => removeLogo);
      // Standalone mode registers its own route, authenticated with a panel owner session.
      let binding, account, disposed=false;
      async function boundAccount() {
        const config = await instanceConfig();
        if (config.directory !== await localDirectory() || disposed) throw new Error();
        const current = JSON.stringify([config.directory, config.python, config.controls]);
        if (current !== binding) {
          account?.close();
          account = createBiliAccount(config);
          binding = current;
          account.start();
        }
        return account;
      }
      // An unconfigured desktop copy may still serve the ordinary settings channel.
      void boundAccount().catch(()=>{});
      const removeAccount = ctx.webServer.register({
        kind: 'exact', path: '/ffa-bilibili/api/account',
        async handler(req, res) {
          try {
            const connection = ctx.get?.('connection') || ctx.connection;
            const rejection = typeof connection?.requestRejection === 'function'
              ? connection.requestRejection(req) : 403;
            const view = req.headers['x-ffa-view'];
            if (rejection != null || req.method !== 'POST' || !browserRequestAllowed(req, connection)
                || typeof view !== 'string' || !/^[0-9a-f]{32}$/i.test(view)) {
              return respond(res, rejection === 401 ? 401 : 403,
                {ok:false, error:'请通过本机 DeepSeek Harness 设置页访问。'});
            }
            const chunks = [];
            let total = 0;
            for await (const chunk of req) {
              total += chunk.length;
              if (total > 256) return respond(res, 413, {ok:false, error:'账号请求过大。'});
              chunks.push(chunk);
            }
            let body;
            try { body = JSON.parse(Buffer.concat(chunks).toString('utf8')); }
            catch { return respond(res, 400, {ok:false, error:'账号请求无效。'}); }
            const localAccount = await boundAccount();
            const owner = createHash('sha256').update((req.headers.cookie || '') + '\n' + view).digest('hex');
            return respond(res, 200, await localAccount(body, owner, "admin"));
          } catch (error) {
            return respond(res, error.status ?? 503, {ok:false,
              error:error.status ? error.message : '暂时无法核验 B 站账号，请检查本机控制配置。'});
          }
        },
      });
      ctx.effect(() => () => { disposed=true; account?.close(); removeAccount(); });
    }
    const dispose = ctx.webServer.register({
      kind: 'exact',
      path: route,
      handler: async (req, res) => {
        try {
          const connection=ctx.get?.('connection') || ctx.connection;
          if (!pinned) {
            // DSH's connection service authenticates desktop peers and web sessions.
            // Loopback and the presence of a Cookie alone are insufficient.
            const rejection=typeof connection?.requestRejection==="function"
              ? connection.requestRejection(req) : 403;
            if (rejection!=null) return respond(res,rejection===401?401:403,
              {ok:false,error:"请先登录 DeepSeek Harness。"});
          }
          if (!browserRequestAllowed(req, connection)) {
            return respond(res, 403, { ok: false, error: '请通过本机 DeepSeek Harness 设置页访问。' });
          }
          const dir = await localDirectory();
          if (req.method === 'GET') {
            const [result, state, pending] = await Promise.all([
              readSafe(dir, 'result.json'), readSafe(dir, 'state.json', 25000), settingsPending(dir),
            ]);
            const probe = hostProbe?.directory === dir ? hostProbe.result : null;
            const health = healthView(probe, state?.health);
            const bili_health = biliHealthView(probe, state?.health);
            const lastSuccess = successfulProbe?.directory === dir ? successfulProbe.checkedAt : null;
            health.lastSuccess=lastSuccess;
            bili_health.lastSuccess=lastSuccess;
            const settings = state && {status: state.status, features: state.features, settings: state.settings};
            respond(res, 200, { ok: true, state: settings, resources:resources(dir), settings_pending: pending, lifecycle, health, bili_health,
              lastSuccess, ...(!pinned && {revision:settingsRevision(state)}),
              pluginReview: probe?.data?.plugin_review, usageMode: probe?.data?.usage_mode, platforms: probe?.data?.platforms ?? null,
              maintenance: probe?.data?.maintenance ?? null,
              result: result?.section!=="memory" || (privateReceipt && privateReceipt.dir===dir &&
                privateReceipt.id===result.id && privateReceipt.owner===receiptOwner(req)) ? result : null });
            if (!pinned?.unit || (pinned.python && pinned.controls)) setImmediate(()=>{ void refreshHostHealth(dir, req.headers['x-ffa-refresh-health'] === '1'); });
            return;
          }
          const chunks = [];
          let total = 0;
          for await (const chunk of req) {
            total += chunk.length;
            if (total > 4 * 1024 * 1024) return respond(res, 413, { ok: false, error: '设置请求过大。' });
            chunks.push(chunk);
          }
          const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
          if (!body || Object.keys(body).length !== 3 || typeof body.section !== 'string'
              || typeof body.action !== 'string' || !Array.isArray(body.values)) {
            return respond(res, 400, { ok: false, error: '设置请求无效。' });
          }
          // Compare after the complete request arrives, against the shared
          // mailbox. Pre-panel desktop clients supplied neither header.
          const state = await readSafe(dir, "state.json", 25000);
          const listing = body.section==="host" && body.action==="plugin-reviews";
          const expected = req.headers["if-match"];
          if (!pinned && !listing && (expected!==undefined || req.headers["x-ffa-view"]!==undefined)
              && expected!==settingsRevision(state)) {
            return respond(res,409,{ok:false,error:"实例设置已变化，请刷新后核对。"});
          }
          if (body.section === "host" && body.action.startsWith("plugin-")) {
            return await pluginAction(dir, body, res);
          }
          if (body.section === "host") {
            if (body.values.length > 3 || !supportsHostAction(body.action))
              return respond(res, 400, {ok:false, error:"不支持此宿主操作。"});
            try {
              const message=await hostAction(dir, body.action, body.values, pinned ? req.operationId : undefined);
              return respond(res, 200, {ok:true,message,completed:maintenanceActions.has(body.action)});
            } catch (error) {
              return respond(res, 409, {ok: false, error: maintenanceActions.has(body.action) ? "操作未确认，请核对最新状态、停机标记与恢复点。" : error instanceof LLBotHostError ? error.message
                : "本机操作未完成。请确认服务或桌面启动入口已配置。"});
            }
          }
          if (pinned && !req.acceptsState(state)) {
            return respond(res, 409, {ok:false, error:"实例状态已变化，请刷新后核对。"});
          }
          if (!state?.status) {
            return respond(res, 409, { ok: false, error: '肥鱼助手尚未就绪，请稍后刷新。' });
          }
          if (body.section === "daily-recommendation" && !Object.hasOwn(state.settings || {}, body.section)) {
            return respond(res, 409, { ok: false, error: '请更新肥鱼助手后再设置每日推荐。' });
          }
          const owner=receiptOwner(req);
          const privateResult=body.section==="memory" || body.section==="group" && body.action.startsWith("memory-");
          if (privateResult && !/^[0-9a-f]{32}$/.test(owner??"")) {
            return respond(res,403,{ok:false,error:"请重新打开设置页后再操作记忆。"});
          }
          const trust=body.section==="group" && /^(trust|moderator|memory-delete|memory-reset)-(review|confirm|cancel)$/.test(body.action);
          const kind=body.action.slice(0,body.action.lastIndexOf("-"));
          const review=body.action.endsWith("-review");
          let values=body.values;
          if (trust) {
            if (!/^[0-9a-f]{32}$/.test(owner??"") || values.length!==3 ||
                (kind==="trust" ? !["on","off"].includes(values[2]) : typeof values[2]!=="string" || !values[2].trim()))
              return respond(res,403,{ok:false,error:"请重新打开设置页并核对群聊。"});
            if (!review) {
              if (!trustReview || trustReview.dir!==dir || trustReview.owner!==owner || trustReview.kind!==kind ||
                  trustReview.target!==JSON.stringify(values) || Date.now()>=trustReview.until)
                return respond(res,409,{ok:false,error:"请在发起预览的页面重新核对群聊权限。"});
              values=[values[0],values[1],trustReview.id];
            }
          }
          const id = enqueue(dir, { section: body.section, action: body.action, values }, pinned ? req.operationId : undefined);
          if (id && trust) trustReview=review ? {dir,id,owner,kind,target:JSON.stringify(values),until:Date.now()+90000} : null;
          if (id && privateResult) privateReceipt={dir,id,owner};
          return id ? respond(res, 202, { ok: true, id })
            : respond(res, 409, { ok: false, error: '肥鱼助手正在处理上一条设置，请稍候。' });
        } catch {
          return respond(res, 503, { ok: false, error: '未能连接本机的肥鱼助手，请确认它已启动。' });
        }
      },
    });
    ctx.effect(() => dispose);
  },
};
