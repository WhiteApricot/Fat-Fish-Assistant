import { createServer } from "node:http";
import { createHash, randomUUID, timingSafeEqual } from "node:crypto";
import { closeSync, constants, fstatSync, lstatSync, openSync, readSync, realpathSync } from "node:fs";
import { realpath } from "node:fs/promises";
import { isAbsolute } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { bindCua, bindEdit, registerEditAgent } from "./restricted.mjs";

export const name = "ffa-work-desktop";
export const inject = ["sessionController", "workspaceRegistry", "agentPresets"];

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const terminal = new Set(["succeeded", "failed", "cancelled"]);
const MODEL_NAME = /^[A-Za-z0-9_.-]{1,120}$/;

function visible(value, limit) {
  return typeof value === "string" ? value.replace(/[\x00-\x1f\x7f]/g, " ").trim().slice(0, limit) : "";
}

function questions(request) {
  if (!Array.isArray(request.questions) || request.questions.length < 1 || request.questions.length > 3) return null;
  const rows = [];
  for (const question of request.questions) {
    const title = visible(question?.question, 240);
    if (!title || typeof question.id !== "string" || question.id.length > 80 || rows.some((row) => row.id === question.id)) return null;
    if (question.options !== undefined && !Array.isArray(question.options)) return null;
    const options = (question.options ?? []).slice(0, 5).map((row) => [row?.label, visible(row?.label, 40)]);
    if (options.some(([label, safe]) => !safe || label.length > 256)) return null;
    rows.push({ id: question.id, title, options });
  }
  return rows;
}

function inputAnswer(rows, text) {
  const lines = text.split(/\r?\n/);
  return { answers: rows.map((row, index) => {
    const value = lines[index]?.trim() ?? "";
    const choice = /^\d{1,2}$/.test(value) ? row.options[Number(value) - 1]?.[0] : undefined;
    return { id: row.id, selected: choice ? [choice] : [], ...(choice ? {} : { custom: value }) };
  }) };
}

async function modelCatalog(controller) {
  const catalog = await controller.modelCatalog();
  const group = catalog.groups.find((row) => row.id === "deepseek-official");
  return (group?.models ?? []).filter((row) => MODEL_NAME.test(row.id) && row.reasoning?.efforts?.length)
    .map((row) => ({ engine: "dsh", model: row.id,
      efforts: row.reasoning.efforts.map((effort) => effort.id),
      default_effort: row.id === "deepseek-flash" ? "high" : row.reasoning.defaultEffort,
      is_default: row.id === "deepseek-flash" }));
}

export function readManagedToken(file) {
  if (typeof file !== "string" || file.length === 0 || file.length > 1024 || file.includes("\0") ||
      !isAbsolute(file) || (process.platform === "win32" && !/^[A-Za-z]:[\\/]/.test(file))) return null;
  const canonical = (path) => process.platform === "win32" ? path.toLowerCase().replaceAll("/", "\\") : path;
  let handle;
  try {
    if (canonical(realpathSync(file)) !== canonical(file)) return null;
    const entry = lstatSync(file);
    if (!entry.isFile() || entry.nlink !== 1 || entry.size < 43 || entry.size > 130) return null;
    handle = openSync(file, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0));
    const actual = fstatSync(handle);
    if (!actual.isFile() || actual.nlink !== 1 || actual.ino !== entry.ino || actual.dev !== entry.dev) return null;
    const buffer = Buffer.alloc(131);
    const size = readSync(handle, buffer);
    if (size !== actual.size || size > 130) return null;
    const text = buffer.subarray(0, size).toString("latin1");
    const match = /^([A-Za-z0-9_-]{43,128})(?:\r?\n)?$/.exec(text);
    return match?.[0] === text ? match[1] : null;
  } catch {
    return null;
  } finally {
    if (handle !== undefined) closeSync(handle);
  }
}

function committedTurn(history, requestId) {
  let matched = false;
  let summary = "";
  let turn;
  for (const { event } of history.records ?? []) {
    const data = event?.data;
    if (event?.type === "turn/start") {
      turn = data?.turn;
      matched = false;
      summary = "";
    } else if (event?.type === "user/message" && data?.source?.rpcId === requestId) {
      matched = true;
    } else if (matched && data?.turn === turn && event?.type === "assistant/message" &&
               !data.interrupted && Array.isArray(data.message?.content)) {
      const text = data.message.content.filter((block) => block.type === "text" && typeof block.text === "string")
        .map((block) => block.text).join("\n").trim();
      if (text) summary = text.slice(0, 16000);
    } else if (matched && data?.turn === turn && event?.type === "turn/end") {
      const reason = data.reason;
      const code = reason?.kind === "error" && reason.error?.code === "MISSING_CREDENTIAL" ?
        "engine_credentials_missing" : undefined;
      return { summary, success: reason?.kind === "completed" && Boolean(summary), code };
    }
  }
}

export function makeBridge(controller, policy) {
  const tasks = new Map();

  async function observe(task, body, allowed) {
    let unbind;
    try {
      const sessionId = body.session_id ?? ("ffa-work-" + body.task_id);
      let turnNumber = 1;
      let entry;
      if (body.session_id) {
        try {
          const opened = await controller.state({ sessionId }, AbortSignal.timeout(6000));
          if (opened.running || opened.queue?.length) {
            task.state = "failed";
            task.code = "native_session_busy";
            return;
          }
          entry = await controller.resolveAgent(sessionId);
          const session = entry.agent?.session;
          const header = session?.header;
          if (!header?.cwd || header.agentPreset !== allowed.preset ||
              (await realpath(header.cwd)).toLowerCase() !== (await realpath(body.cwd)).toLowerCase()) {
            throw new Error();
          }
          const priorTurn = session.snapshotEvents().findLast((event) => event.type === "turn/end")?.data?.turn;
          if (Number.isSafeInteger(priorTurn)) turnNumber = priorTurn + 1;
        } catch {
          task.state = "failed";
          task.code = "native_session_missing";
          return;
        }
      }
      if (body.cua) {
        unbind = await bindCua(sessionId, body.task_id, body.cua, turnNumber, task.cua.signal);
      } else if (body.edit || body.model) {
        unbind = bindEdit(sessionId, body.task_id, body.edit, turnNumber);
      }
      if (!body.session_id) {
        const created = await controller.create({ workspaceId: allowed.workspaceId, agentPreset: allowed.preset, sessionId });
        if (created.agentPreset !== allowed.preset || created.sessionId !== sessionId) {
          throw new Error("Preset or session mismatch");
        }
      }
      if (body.cua || body.model || body.session_id || body.edit && turnNumber > 1) {
        entry ??= await controller.resolveAgent(sessionId);
        if (!entry.agent?.session || entry.agent.session.id !== sessionId) throw new Error("Missing native agent");
        if (body.model) {
          const row = (await modelCatalog(controller)).find((candidate) => candidate.model === body.model);
          if (!row || !row.efforts.includes(body.effort)) {
            task.state = "failed";
            task.code = row ? "engine_effort_unavailable" : "engine_model_unavailable";
            return;
          }
          entry.agent.model.select({ provider: "deepseek-official", model: body.model, reasoningEffort: body.effort });
        }
        registerEditAgent(entry.agent);
      }
      task.session_id = sessionId;
      if (task.stop) {
        task.state = "cancelled";
        return;
      }
      await controller.prompt({
        sessionId: task.session_id,
        requestId: body.task_id,
        mode: "queue",
        content: [{ type: "text", text: body.goal }],
      }, AbortSignal.timeout(30_000));
      task.state = task.stop ? "cancelling" : "running";
      if (task.stop) await controller.cancel({ sessionId: task.session_id });
      const longLimit = 60 * 60 * 1000;
      const signal = AbortSignal.timeout(longLimit + 5_000);
      let result;
      let turn;
      for (;;) {
        result = await controller.wait({
          sessionId: task.session_id, timeoutMs: longLimit, maxMessages: 8,
        }, signal);
        if (result.reason === "input-required" && (task.pending || Date.now() - task.lastRequestSettled < 2500)) {
          await delay(200, undefined, { signal });
          continue;
        }
        if (result.reason !== "idle" || task.stop) break;
        // An accepted prompt can still be entering the driver when wait first reports idle.
        const address = { kind: "session", sessionId: task.session_id };
        const history = await controller.events({ address, maxMessages: 24 }, signal);
        // The original user message may precede the last page of a long tool turn.
        let page = history;
        const pages = [page.records ?? []];
        let previous = Infinity;
        while (body.cua && page.hasMore && !page.records.some(({ event }) => event.type === "turn/start")) {
          const beforeSeq = page.records[0]?.event?.seq;
          if (!Number.isSafeInteger(beforeSeq) || beforeSeq <= 0 || beforeSeq >= previous) throw new Error("Invalid history");
          previous = beforeSeq;
          page = await controller.events({ address, beforeSeq, throughSeq: history.cursor, maxMessages: 24 }, signal);
          pages.push(page.records);
        }
        turn = committedTurn({ records: pages.reverse().flat() }, body.task_id);
        if (turn) break;
        await delay(250, undefined, { signal });
      }
      if (result.reason === "input-required") {
        task.state = "waiting_input";
      } else if (result.reason === "idle") {
        task.summary = task.stop || !turn?.success ? "" : turn.summary;
        task.state = task.stop ? "cancelled" : turn?.success ? "succeeded" : "failed";
        if (task.state === "failed") task.code = turn?.code;
      } else {
        task.state = "outcome_unknown";
      }
    } catch {
      task.state = task.session_id ? "outcome_unknown" : task.stop ? "cancelled" : "failed";
    } finally {
      task.pending?.settle(undefined);
      task.cua?.abort();
      unbind?.();
    }
  }

  const handle = async (operation, body) => {
    if (operation === "models") return { models: await modelCatalog(controller) };
    if (!body || typeof body.task_id !== "string" || body.task_id.length !== 36 ||
        !UUID.test(body.task_id)) throw new Error("Invalid task");
    const prior = tasks.get(body.task_id);
    if (operation === "start") {
      if (typeof body.cwd !== "string" || !isAbsolute(body.cwd) || typeof body.goal !== "string" ||
          !body.goal.trim() || Buffer.byteLength(body.goal) > 16000) throw new Error("Invalid prompt");
      if (body.edit !== undefined && body.cua !== undefined) throw new Error("Conflicting transports");
      for (const transport of [body.edit, body.cua]) {
        if (transport !== undefined && (!transport || Object.keys(transport).length !== 2 ||
            !Number.isInteger(transport.port) || transport.port < 1024 || transport.port > 65535 ||
            typeof transport.token !== "string" || transport.token.length !== 43 ||
            !/^[A-Za-z0-9_-]{43}$/.test(transport.token))) throw new Error("Invalid Worker transport");
      }
      const digest = createHash("sha256").update(JSON.stringify(
        [body.cwd, body.goal, body.edit?.port ?? null, body.edit?.token ?? null,
          body.cua?.port ?? null, body.cua?.token ?? null, body.session_id ?? null, body.model ?? null, body.effort ?? null],
      )).digest("hex");
      if (body.session_id !== undefined && (typeof body.session_id !== "string" || body.session_id.length !== 45 ||
          !body.session_id.startsWith("ffa-work-") || !UUID.test(body.session_id.slice(9)))) throw new Error("Invalid session");
      if ((body.model !== undefined || body.effort !== undefined) &&
          (typeof body.model !== "string" || !MODEL_NAME.test(body.model) ||
           typeof body.effort !== "string" || !MODEL_NAME.test(body.effort))) throw new Error("Invalid model");
      if (prior) {
        if (prior.digest !== digest) throw new Error("Task conflict");
        return publicTask(prior);
      }
      const path = await realpath(body.cwd);
      const allowed = await policy.get(path.toLowerCase());
      if (!allowed || (body.edit && allowed.allowEdit !== true) || (body.cua && allowed.allowCua !== true)) throw new Error("Unregistered workspace");
      const expected = body.session_id ?? ("ffa-work-" + body.task_id);
      if ([...tasks.values()].some((item) => item.expected === expected && !terminal.has(item.state))) {
        return { state: "failed", code: "native_session_busy" };
      }
      const task = { state: "starting", digest, stop: false, expected };
      if (body.cua) task.cua = new AbortController();
      if (tasks.size >= 64) {
        for (const [id, item] of tasks) {
          if (terminal.has(item.state)) tasks.delete(id);
          if (tasks.size < 64) break;
        }
      }
      if (tasks.size >= 64) throw new Error("Task capacity");
      if (tasks.has(body.task_id)) throw new Error("Concurrent retry");
      tasks.set(body.task_id, task);
      void observe(task, body, allowed);
      return publicTask(task);
    }
    if (!prior) throw new Error("Unknown task");
    if (operation === "respond") {
      const pending = prior.pending;
      if (!pending || pending.id !== body.request_id) return publicTask(prior);
      const answer = pending.rows
        ? (typeof body.answer === "string" && body.answer.length <= 4096 && body.answer.trim() ?
          inputAnswer(pending.rows, body.answer) : undefined)
        : (typeof body.approved === "boolean" ? (body.approved ? "allowed-once" : "rejected") : undefined);
      pending.settle(answer);
      return publicTask(prior);
    }
    if (operation === "cancel" && !terminal.has(prior.state)) {
      prior.stop = true;
      prior.cua?.abort();
      if (prior.state === "waiting_input") {
        prior.state = "cancelling";
        try {
          await controller.cancel({ sessionId: prior.session_id });
          const result = await controller.wait({ sessionId: prior.session_id, timeoutMs: 4000 }, AbortSignal.timeout(5000));
          prior.state = result.reason === "idle" ? "cancelled" : "outcome_unknown";
        } catch {
          prior.state = "outcome_unknown";
        }
      } else if (prior.state === "running") {
        prior.state = "cancelling";
        await controller.cancel({ sessionId: prior.session_id });
      }
    }
    return publicTask(prior);
  };
  handle.interact = async (kind, request, next) => {
    const session = request.agent?.session?.id;
    const task = [...tasks.values()].find((item) => item.expected === session && !terminal.has(item.state));
    if (!task) return next();
    if (task.pending || task.stop) return kind === "question" ? { answers: [] } : "rejected";
    const rows = kind === "question" ? questions(request) : null;
    if (kind === "question" && !rows) return next();
    if (kind === "approval" && request.toolName !== "ffa_work_write_file") return "rejected";
    const prompt = rows ? ("DeepSeek Harness 需要补充信息。\n" + rows.map((row, idx) => {
      const choices = row.options.map(([, label], option) => `${option + 1}.${label}`).join(" ");
      return `${idx + 1}. ${row.title}${choices ? "\n" + choices : ""}`;
    }).join("\n") + (rows.length > 1 ? "\n请逐行回答。" : "")).slice(0, 1200) :
      ("允许 DeepSeek Harness 更改本次隔离副本中的文件吗？ " + visible(request.displayReason ?? request.reason, 360)).trim();
    const { promise, resolve } = Promise.withResolvers();
    let pending;
    const settle = (value) => {
      if (task.pending !== pending) return;
      delete task.pending;
      task.lastRequestSettled = Date.now();
      resolve(value);
    };
    pending = { id: randomUUID(), prompt, rows, settle };
    task.pending = pending;
    const abort = () => settle(undefined);
    const originalSignal = request.signal;
    originalSignal?.addEventListener("abort", abort, { once: true });
    const forwarding = new AbortController();
    const signal = originalSignal ? AbortSignal.any([originalSignal, forwarding.signal]) : forwarding.signal;
    const timer = setTimeout(abort, rows ? 300_000 : 90_000);
    try {
      if (originalSignal?.aborted) abort();
      // The native App and Work race the same event. Cancel the native offer after
      // settlement so queued turn state cannot remain blocked on a stale UI card.
      if (Reflect.set(request, "signal", signal)) {
        void Promise.resolve().then(next).then((value) => {
          if (rows ? value?.answers?.length : ["allowed-once", "rejected", "cancelled"].includes(value)) settle(value);
        }).catch(() => {});
      }
      const result = await promise;
      return result ?? (rows ? { answers: [] } : "rejected");
    } finally {
      forwarding.abort();
      if (request.signal === signal) Reflect.set(request, "signal", originalSignal);
      clearTimeout(timer);
      originalSignal?.removeEventListener("abort", abort);
    }
  };
  return handle;
}

function publicTask(task) {
  return { state: task.state, session_id: task.session_id, summary: task.summary,
    ...(task.pending ? { pending: { id: task.pending.id, prompt: task.pending.prompt,
      kind: task.pending.rows ? "waiting_input" : "waiting_approval" } } : {}),
    ...(task.code ? { code: task.code } : {}) };
}

export function apply(ctx, config = {}) {
  const token = config.tokenFile === undefined ? process.env.FFA_WORK_DSH_DESKTOP_TOKEN ?? "" :
    readManagedToken(config.tokenFile) ?? "";
  if (token.length < 32 || !Number.isInteger(config.port) || config.port < 1024 || config.port > 65535 ||
      !Array.isArray(config.workspaces)) return;
  const trusted = Buffer.from("Bearer " + token);
  const policy = {
    async get(path) {
      for (const row of config.workspaces) {
        if (!row || row.restrictedPresetVerified !== true || typeof row.path !== "string" || !isAbsolute(row.path) ||
            typeof row.workspaceId !== "string" || !row.workspaceId || typeof row.preset !== "string" || !row.preset ||
            !/^[0-9a-f]{64}$/.test(row.presetSha256 ?? "")) continue;
        const workspace = ctx.workspaceRegistry.get(row.workspaceId);
        if (!workspace?.path) continue;
        const wanted = (await realpath(row.path)).toLowerCase();
        if (wanted !== path || wanted !== (await realpath(workspace.path)).toLowerCase()) continue;
        const document = await ctx.agentPresets.readDocument(row.preset);
        if (typeof document.content === "string" &&
            createHash("sha256").update(document.content).digest("hex") === row.presetSha256) return row;
      }
    },
  };
  const port = config.port;
  const handle = makeBridge(ctx.sessionController, policy);
  ctx.on("user-questions/request", (request, next) => handle.interact("question", request, next), { prepend: true });
  ctx.on("approval/request", (request, next) => handle.interact("approval", request, next), { prepend: true });
  const server = createServer(async (request, response) => {
    const observed = Buffer.from(request.headers.authorization ?? "");
    const route = /^\/v1\/(start|status|cancel|models|respond)$/.exec(request.url ?? "");
    if (request.method !== "POST" || request.headers.host !== "127.0.0.1:" + port || request.headers.origin ||
        !route || observed.length !== trusted.length || !timingSafeEqual(observed, trusted)) {
      response.writeHead(403).end();
      return;
    }
    try {
      const chunks = [];
      let size = 0;
      for await (const part of request) {
        size += part.length;
        if (size > 24000) throw new Error("Oversized request");
        chunks.push(part);
      }
      const responseBody = await handle(route[1], JSON.parse(Buffer.concat(chunks).toString("utf-8")));
      response.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(responseBody));
    } catch {
      response.writeHead(409).end();
    }
  });
  server.on("error", () => ctx.logger("ffa-work-desktop").warn("Worker bridge could not bind its loopback port"));
  server.listen(port, "127.0.0.1");
  ctx.effect(() => () => server.close());
}

export default { name, inject, apply };
