/** Scoped capabilities for the dedicated Worker preset. */
import { createHash } from "node:crypto";

export const name = "ffa-work-restricted-tools";
export const inject = ["tools"];

const editLeases = new Map();
const snapshots = new WeakMap();
const registrations = new WeakMap();
const workerSession = /^ffa-work-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/;
const digest = /^[0-9a-f]{64}$/;

export function bindEdit(sessionId, taskId, transport, turn = 1) {
  if (editLeases.has(sessionId)) throw new Error("Duplicate edit lease");
  const lease = { taskId, turn, ...transport, disposers: [] };
  editLeases.set(sessionId, lease);
  return () => {
    if (editLeases.get(sessionId) === lease) editLeases.delete(sessionId);
    for (const dispose of lease.disposers.splice(0)) dispose();
  };
}

const cuaNames = new Set(["cua_get_api_reference", "cua_run_code", "cua_reset"]);

async function cuaRpc(transport, method, params, signal) {
  const response = await fetch(`http://127.0.0.1:${transport.port}/mcp`, {
    method: "POST", redirect: "error", signal,
    headers: { Authorization: "Bearer " + transport.token, "Content-Type": "application/json" },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }),
  });
  if (!response.ok) throw new Error("Worker CUA transport rejected the request");
  const packet = await response.json();
  if (packet?.jsonrpc !== "2.0" || packet.id !== 1 || packet.error || !packet.result) {
    throw new Error("Invalid Worker CUA response");
  }
  return packet.result;
}

export async function bindCua(sessionId, taskId, transport, turn, signal) {
  const { tools, nextCursor } = await cuaRpc(transport, "tools/list", {},
    AbortSignal.any([signal, AbortSignal.timeout(10_000)]));
  if (nextCursor || !Array.isArray(tools) || tools.length !== cuaNames.size ||
      new Set(tools.map(tool => tool?.name)).size !== cuaNames.size ||
      !tools.every(tool => cuaNames.has(tool?.name) && typeof tool.description === "string" &&
        tool.description.trim() && tool.inputSchema?.type === "object")) {
    throw new Error("Invalid Worker CUA catalog");
  }
  signal.throwIfAborted();
  return bindEdit(sessionId, taskId, { cua: { transport, tools, signal } }, turn);
}

function registerCua(agent, session, lease, installed) {
  const { transport, tools, signal } = lease.cua;
  const valid = caller => caller === agent && caller.session === session && !signal.aborted &&
    editLeases.get(session.id) === lease && scopedTurn(session, lease);
  for (const { name, description, inputSchema } of tools) {
    if (installed.has(name)) continue;
    const dispose = agent.ctx.tools.register({
      name, description, parameters: inputSchema, timeoutMs: 660_000,
      output: { schema: { type: "string" }, render: (_args, value) => [{ type: "text", text: value }] },
      async execute(args, exec) {
        if (!valid(exec.agent)?.owned) throw new Error("Inactive Worker CUA turn");
        const combined = exec.signal ? AbortSignal.any([signal, exec.signal]) : signal;
        const result = await cuaRpc(transport, "tools/call", { name, arguments: args }, combined);
        combined.throwIfAborted();
        if (!valid(exec.agent)?.owned || !Array.isArray(result.content) ||
            !result.content.every(part => part.type === "text" && typeof part.text === "string")) {
          throw new Error("Invalid Worker CUA result");
        }
        const text = result.content.map(part => part.text).join("\n");
        if (result.isError) throw new Error(text || "Worker CUA call failed");
        return text;
      },
    }, { when: ({ agent: caller }) => Boolean(valid(caller)) });
    installed.add(name);
    lease.disposers.push(() => {
      installed.delete(name);
      dispose();
    });
  }
}

function scopedTurn(session, { taskId, turn }) {
  let open = false;
  let owned = false;
  for (const event of session.snapshotEvents()) {
    const data = event?.data;
    if (event?.type === "turn/start") {
      if (data?.turn > turn || open) return null;
      open = data?.turn === turn;
    } else if (open && event?.type === "turn/end") {
      return null;
    } else if (open && event?.type === "user/message" &&
               (data?.source?.kind === "user" || data?.source?.rpcId !== undefined)) {
      if (data.source.rpcId !== taskId) return null;
      owned = true;
    }
  }
  return open ? { owned } : null;
}

function parse(value) {
  if (typeof value !== "string" || Buffer.byteLength(value) > 48_000) return null;
  try { return JSON.parse(value); } catch { return null; }
}

function verifiedFile(call, message) {
  const text = message?.content?.length === 1 && message.content[0]?.type === "text" && message.content[0].text;
  if (message?.role !== "tool" || message.isError !== false) return null;
  const receipt = parse(text);
  const args = parse(call.arguments);
  const name = args?.file;
  if (!receipt || typeof name !== "string" || !name || name.length > 240 || /[\x00-\x1f]/.test(name)) return null;
  if (call.name === "ffa_work_read_file") {
    if (receipt.content === null && receipt.sha256 === null) return [name, { content: null, sha256: null }];
    if (typeof receipt.content !== "string" || Buffer.byteLength(receipt.content) > 32_768) return null;
    const hash = createHash("sha256").update(receipt.content).digest("hex");
    const withBom = createHash("sha256").update("\uFEFF" + receipt.content).digest("hex");
    return receipt.sha256 === hash || receipt.sha256 === withBom ?
      [name, { content: receipt.content, sha256: receipt.sha256 }] : null;
  }
  if (typeof args.content !== "string" || receipt.bytes !== Buffer.byteLength(args.content) ||
      receipt.bytes > 32_768 || typeof receipt.sha256 !== "string" || !digest.test(receipt.sha256) ||
      createHash("sha256").update(args.content).digest("hex") !== receipt.sha256) return null;
  return [name, { content: args.content, sha256: receipt.sha256 }];
}

function continuationSnapshot(session) {
  if (!session || typeof session.snapshotEvents !== "function") return null;
  if (snapshots.has(session)) return snapshots.get(session);
  const task = workerSession.exec(session.id ?? "")?.[1];
  if (!task || session.id.length !== 45) return null;
  const files = new Map();
  const calls = new Map();
  let open = false;
  let owned = false;
  for (const event of session.snapshotEvents()) {
    const data = event?.data;
    if (event?.type === "turn/start") {
      if (open || data?.turn !== 1) break;
      open = true;
    } else if (open && event?.type === "user/message" && data?.source?.kind === "user") {
      if (data.source.rpcId !== task) break;
      owned = true;
    } else if (open && event?.type === "turn/end") {
      if (data?.turn === 1 && data.reason?.kind === "completed" && owned) {
        snapshots.set(session, files);
        return files;
      }
      break;
    } else if (owned && data?.turn === 1 && event?.type === "tool/call" &&
               (data.name === "ffa_work_read_file" || data.name === "ffa_work_write_file")) {
      calls.set(data.callId, data);
    } else if (owned && data?.turn === 1 && event?.type === "tool/result") {
      const message = data.message;
      const call = calls.get(message?.toolCallId);
      if (call && message.source?.kind === "tool" && message.source.callId === call.callId && call.step === data.step) {
        calls.delete(call.callId);
        const file = verifiedFile(call, message);
        if (file) files.set(...file);
      }
    }
  }
  return null;
}

function readContinuation(tool, args, session) {
  const files = continuationSnapshot(session);
  if (tool === "list_files" && files?.size) return JSON.stringify({ read_file: [...files.keys()] });
  if (tool === "read_file" && files?.has(args?.file)) return JSON.stringify({ content: files.get(args.file).content });
  throw new Error("此文件没有可供续聊读取的首轮记录。");
}

const file = { type: "string", minLength: 1, maxLength: 240 };
const definitions = [
  ["list_files", "List files for this Worker edit. Follow-up turns list only files with verified snapshots in the original edit turn.", {}],
  ["read_file", "Read a registered isolated file or its verified final snapshot on follow-up. Reuse the snapshot to answer questions about this edit.", { file }],
  ["write_file", "Stage full UTF-8 text in the isolated copy. Supply the SHA-256 from ffa_work_read_file, or null for a registered missing file.", {
    file, expected_sha256: { type: ["string", "null"] }, content: { type: "string", maxLength: 32768 },
  }],
];

async function invoke(tool, args, exec) {
  const session = exec.agent?.session;
  const lease = editLeases.get(session?.id);
  if (lease?.cua) throw new Error("No project operations during CUA");
  const active = lease && scopedTurn(session, lease)?.owned;
  if (tool === "ask_user") {
    const question = args?.question;
    if (!active || typeof question !== "string" || !question.trim() || question.length > 450) {
      throw new Error("当前回合没有可用的提问请求。");
    }
    const service = exec.agent.ctx.get("userQuestions");
    return JSON.stringify(await service.ask({
      agent: exec.agent, signal: exec.signal, questions: [{ id: "work-answer", question }],
    }));
  }
  if (!active || !lease.port) {
    if (tool !== "write_file") return readContinuation(tool, args, session);
    throw new Error("Worker edit authorization is unavailable");
  }
  try {
    const list = tool === "list_files";
    const response = await fetch(`http://127.0.0.1:${lease.port}/mcp`, {
      method: "POST", redirect: "error", signal: exec.signal,
      headers: { Authorization: "Bearer " + lease.token, "Content-Type": "application/json" },
      body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: list ? "tools/list" : "tools/call",
        params: list ? {} : { name: tool, arguments: args } }),
    });
    const length = Number(response.headers.get("content-length"));
    if (!response.ok || !Number.isSafeInteger(length) || length < 1 || length > 131072) throw new Error();
    const data = await response.json();
    if (data?.jsonrpc !== "2.0" || data.id !== 1 || data.result?.isError === true) throw new Error();
    const text = list ? JSON.stringify(Object.fromEntries(data.result.tools
      .filter(({ name }) => name === "read_file" || name === "write_file")
      .map(({ name, inputSchema }) => [name, inputSchema.properties.file.enum]))) : data.result?.content?.[0]?.text;
    if (typeof text !== "string" || Buffer.byteLength(text) > 48000) throw new Error();
    return text;
  } catch {
    throw new Error("Worker could not complete the scoped file operation");
  }
}

export function registerEditAgent(agent) {
  const session = agent?.session;
  const lease = editLeases.get(session?.id);
  if (!lease && !continuationSnapshot(session)?.size) return;
  const installed = registrations.get(agent) ?? new Set();
  registrations.set(agent, installed);
  if (lease?.cua) return registerCua(agent, session, lease, installed);
    // Register in the exact Agent so the preset's inherited-tool mask stays intact.
    const available = [];
    if (lease?.port || continuationSnapshot(session)?.size) available.push(...definitions);
    if (lease && typeof agent.ctx.get?.("userQuestions")?.ask === "function") available.push([
      "ask_user", "Ask the owner a concise question in the active Work turn when a decision or missing detail is required.",
      { question: { type: "string", minLength: 1, maxLength: 450 } },
    ]);
    for (const [tool, description, properties] of available) {
      const mutates = tool === "write_file";
      const temporary = mutates || tool === "ask_user";
      if (installed.has(tool) || mutates && !lease?.port) continue;
      const dispose = agent.ctx.tools.register({
        name: "ffa_work_" + tool, description, timeoutMs: 300_000,
        parameters: { type: "object", properties, required: Object.keys(properties), additionalProperties: false },
        output: { schema: { type: "string" }, render: (_args, value) => [{ type: "text", text: value }] },
        execute: (args, exec) => invoke(tool, args, exec),
      }, {
        when({ agent: caller }) {
          if (caller?.session !== session) return false;
          const current = editLeases.get(session.id);
          if (current?.cua) return false;
          return Boolean((current && (!temporary || current === lease) &&
              (tool === "ask_user" || current.port) && scopedTurn(session, current)) ||
            (!temporary && continuationSnapshot(session)?.size));
        },
      });
      installed.add(tool);
      if (temporary) lease.disposers.push(() => {
        installed.delete(tool);
        dispose();
      });
    }
}

export function apply(ctx) {
  ctx.tools.restrict({ allow: [] });
  ctx.on("agent/created", ({ agent }) => registerEditAgent(agent));
}

export default { name, inject, apply };
