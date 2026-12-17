import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { tmpdir } from "node:os";
import { mkdtemp, realpath, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { join } from "node:path";
import { setImmediate } from "node:timers/promises";
import test from "node:test";
import { makeBridge, readManagedToken } from "./server.mjs";
import { apply as registerRestrictedTools } from "./restricted.mjs";

test("managed token accepts only one bounded line from the exact registered file", async () => {
  const folder = await mkdtemp(join(tmpdir(), "worker-token-test-"));
  try {
    const file = join(await realpath(folder), "worker.token");
    const token = "t".repeat(43);
    assert.equal(readManagedToken(file), null);
    await writeFile(file, token + "\r\n");
    assert.equal(readManagedToken(file), token);
    assert.equal(readManagedToken("worker.token"), null);
    for (const invalid of [token + "\n\n", "x".repeat(42), "x".repeat(131), token + " "]) {
      await writeFile(file, invalid);
      assert.equal(readManagedToken(file), null);
    }
  } finally {
    await rm(folder, { recursive: true, force: true });
  }
});

test("native first turn is idempotent, pinned to an approved workspace", async () => {
  const folder = await mkdtemp(join(tmpdir(), "worker-desktop-test-"));
  try {
    const taskId = "19a56417-0c49-4bbf-973e-5d781aff074a";
    let prompts = 0;
    const controller = {
      async create(request) {
        assert.equal(request.workspaceId, "tests");
        return { sessionId: request.sessionId, agentPreset: request.agentPreset };
      },
      async prompt(request, signal) {
        signal.throwIfAborted();
        assert.equal(request.requestId, taskId);
        prompts++;
      },
      async wait(_request, signal) {
        signal.throwIfAborted();
        return { reason: "idle" };
      },
      async events(_request, signal) {
        signal.throwIfAborted();
        return { records: [
          { type: "turn/start", data: { turn: 1 } },
          { type: "user/message", data: { source: { rpcId: taskId } } },
          { type: "assistant/message", data: { turn: 1, message: { content: [{ type: "text", text: "report" }] } } },
          { type: "turn/end", data: { turn: 1, reason: { kind: "completed" } } },
        ].map((event) => ({ event })) };
      },
    };
    const options = new Map([[(await realpath(folder)).toLowerCase(), { workspaceId: "tests", preset: "work" }]]);
    const invoke = makeBridge(controller, options);
    const request = { task_id: taskId, cwd: folder, goal: "Make a report" };
    await invoke("start", request);
    await invoke("start", request);
    await setImmediate();
    const result = await invoke("status", { task_id: taskId });
    assert.equal(result.state, "succeeded");
    assert.equal(result.summary, "report");
    assert.equal(prompts, 1);
    await assert.rejects(invoke("start", { ...request, goal: "conflict" }));
  } finally {
    await rm(folder, { recursive: true, force: true });
  }
});

test("only an owned committed credential error receives the stable failure code", async () => {
  const folder = await mkdtemp(join(tmpdir(), "worker-desktop-credential-test-"));
  try {
    const taskId = "28db68e3-0d8a-45e2-877a-304885b030aa";
    const controller = {
      async create(request) {
        return { sessionId: request.sessionId, agentPreset: request.agentPreset };
      },
      async prompt() {},
      async wait() { return { reason: "idle" }; },
      async events() {
        return { records: [
          { type: "turn/start", data: { turn: 1 } },
          { type: "user/message", data: { source: { rpcId: taskId } } },
          { type: "turn/end", data: { turn: 1, reason: { kind: "error", error: {
            code: "MISSING_CREDENTIAL", message: "synthetic private provider diagnostic",
          } } } },
        ].map((event) => ({ event })) };
      },
    };
    const options = new Map([[(await realpath(folder)).toLowerCase(), { workspaceId: "tests", preset: "work" }]]);
    const invoke = makeBridge(controller, options);
    await invoke("start", { task_id: taskId, cwd: folder, goal: "Synthetic credentials case" });
    await setImmediate();
    const result = await invoke("status", { task_id: taskId });
    assert.equal(result.state, "failed");
    assert.equal(result.code, "engine_credentials_missing");
    assert.equal(result.summary, "");
    assert.equal(JSON.stringify(result).includes("private provider diagnostic"), false);
  } finally {
    await rm(folder, { recursive: true, force: true });
  }
});

test("native edit tools require the authorized preset and exact running first turn", async () => {
  const folder = await mkdtemp(join(tmpdir(), "worker-desktop-edit-test-"));
  const taskId = "af5aefb9-9750-4bb0-8bfb-f0139d8de720";
  const token = "t".repeat(43);
  const calls = [];
  const local = createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const rpc = JSON.parse(Buffer.concat(chunks));
    calls.push({ auth: request.headers.authorization, name: rpc.params.name, args: rpc.params.arguments });
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify({ jsonrpc: "2.0", id: 1,
      result: { content: [{ type: "text", text: "verified file receipt" }] } }));
  });
  await new Promise((resolve) => local.listen(0, "127.0.0.1", resolve));
  try {
    const path = (await realpath(folder)).toLowerCase();
    const tools = new Map();
    let onCreated;
    registerRestrictedTools({ tools: {
      restrict(mask) { assert.deepEqual(mask, { allow: [] }); },
    }, on(name, listener) {
      assert.equal(name, "agent/created");
      onCreated = listener;
    } });
    const rows = [{ type: "turn/start", data: { turn: 1 } }];
    const agent = { session: { id: "ffa-work-" + taskId, snapshotEvents: () => rows }, ctx: { tools: {
      register(definition, options) {
        tools.set(definition.name, { definition, ...options });
        return () => tools.delete(definition.name);
      },
    } } };
    const args = { file: "sample.txt", expected_sha256: null, content: "isolated\n" };
    let started;
    const finished = new Promise((resolve) => { started = resolve; });
    const ownedUserMessage = { type: "user/message", data: { source: { rpcId: taskId } } };
    const controller = {
      async create(request) {
        onCreated({ agent });
        return { sessionId: request.sessionId, agentPreset: request.agentPreset };
      },
      async prompt() {
        try {
          const write = tools.get("ffa_work_write_file");
          const call = (agent, args) => write.definition.execute(args, { agent, signal: AbortSignal.timeout(1500) });
          assert.equal(write.when({ agent }), true);
          await assert.rejects(call(agent, args));
          rows.push(ownedUserMessage);
          await assert.rejects(call({ session: { ...agent.session, id: "other-session" } }, args));
          assert.equal(await call(agent, args), "verified file receipt");
          rows.push({ type: "user/message", data: { source: { rpcId: "app-request" } } });
          await assert.rejects(call(agent, args));
          rows.pop();
          rows.push(
            { type: "assistant/message", data: { turn: 1, message: { content: [{ type: "text", text: "staged" }] } } },
            { type: "turn/end", data: { turn: 1, reason: { kind: "completed" } } },
          );
          assert.equal(write.when({ agent }), false);
          await assert.rejects(call(agent, args));
          started();
        } catch (error) {
          started(error);
          throw error;
        }
      },
      async wait() { return { reason: "idle" }; },
      async events() { return { records: rows.map((event) => ({ event })) }; },
    };
    const request = { task_id: taskId, cwd: folder, goal: "Stage the requested file",
      edit: { port: local.address().port, token } };
    const registration = { workspaceId: "fixture", preset: "worker" };
    const deny = makeBridge(controller, new Map([[path, registration]]));
    await assert.rejects(deny("start", request));
    const invoke = makeBridge(controller, new Map([[path, { ...registration, allowEdit: true }]]));
    await assert.rejects(invoke("start", { ...request, edit: { ...request.edit, url: "https://example.org" } }));
    await invoke("start", request);
    const failure = await finished;
    if (failure) throw failure;
    await setImmediate();
    const result = await invoke("status", { task_id: taskId });
    assert.equal(result.state, "succeeded");
    assert.equal(result.summary, "staged");
    assert.equal(tools.has("ffa_work_write_file"), false);
    assert.equal(tools.get("ffa_work_read_file").when({ agent }), false);
    assert.equal(JSON.stringify(result).includes(token), false);
    assert.deepEqual(calls, [{ auth: "Bearer " + token, name: "write_file", args }]);
  } finally {
    await new Promise((resolve) => local.close(resolve));
    await rm(folder, { recursive: true, force: true });
  }
});

test("restored native edit chats can read only verified first-turn snapshots", async () => {
  const taskId = "9276bdf2-9c2d-4f11-9d09-c42d00c9f804";
  const content = "UPDATED\n";
  const sha256 = createHash("sha256").update(content).digest("hex");
  const events = [
    { type: "turn/start", data: { turn: 1 } },
    { type: "user/message", data: { source: { kind: "user", rpcId: taskId } } },
    { type: "tool/call", data: { turn: 1, step: 1, callId: "write", name: "ffa_work_write_file",
      arguments: JSON.stringify({ file: "answer.txt", content }) } },
    { type: "tool/result", data: { turn: 1, step: 1, message: { role: "tool",
      source: { kind: "tool", callId: "write" }, toolCallId: "write", isError: false,
      content: [{ type: "text", text: JSON.stringify({ sha256, bytes: Buffer.byteLength(content) }) }] } } },
    { type: "tool/call", data: { turn: 1, step: 2, callId: "bad", name: "ffa_work_read_file",
      arguments: JSON.stringify({ file: "private.txt" }) } },
    { type: "tool/result", data: { turn: 1, step: 2, message: { role: "tool",
      source: { kind: "tool", callId: "bad" }, toolCallId: "bad", isError: false,
      content: [{ type: "text", text: JSON.stringify({ sha256, content: "unverified" }) }] } } },
    { type: "turn/end", data: { turn: 1, reason: { kind: "completed" } } },
    { type: "turn/start", data: { turn: 2 } },
  ];
  const tools = new Map();
  const session = { id: "ffa-work-" + taskId, snapshotEvents: () => events };
  const agent = { session, ctx: { tools: { register(definition, options) {
    tools.set(definition.name, { definition, ...options });
    return () => tools.delete(definition.name);
  } } } };
  let create;
  registerRestrictedTools({ tools: { restrict() {} }, on(_event, listener) { create = listener; } });
  create({ agent: { ...agent, session: { ...session, id: "ffa-work-d62c9b37-9deb-4bb4-96fa-cb972d230f49" } } });
  assert.equal(tools.size, 0);
  create({ agent });
  assert.deepEqual([...tools.keys()], ["ffa_work_list_files", "ffa_work_read_file"]);
  const exec = { agent };
  const list = tools.get("ffa_work_list_files").definition;
  const read = tools.get("ffa_work_read_file");
  assert.equal(read.when({ agent }), true);
  assert.equal(read.when({ agent: { ...agent, session: { ...session } } }), false);
  assert.deepEqual(JSON.parse(await list.execute({}, exec)), { read_file: ["answer.txt"] });
  assert.deepEqual(JSON.parse(await read.definition.execute({ file: "answer.txt" }, exec)), { content });
  await assert.rejects(read.definition.execute({ file: "private.txt" }, exec));
});

test("the first native or Work decision closes the other offer", async () => {
  const folder = await mkdtemp(join(tmpdir(), "worker-native-question-test-"));
  const taskId = "19a56417-0c49-4bbf-973e-5d781aff074a";
  const session = "ffa-work-" + taskId;
  const policy = new Map([[(await realpath(folder)).toLowerCase(), { workspaceId: "one", preset: "work" }]]);
  let received;
  let forwarded;
  let handle;
  const controller = {
    async create(request) { return { sessionId: request.sessionId, agentPreset: request.agentPreset }; },
    async prompt() {
      const original = new AbortController();
      const ask = { agent: { session: { id: session } }, signal: original.signal,
        questions: [{ id: "q", question: "Choose format", options: [{ label: "CSV" }] }] };
      received = await handle.interact("question", ask, () => {
        forwarded = ask.signal;
        return new Promise((_resolve, reject) => forwarded.addEventListener("abort", () => reject(new Error("closed"))));
      });
      assert.equal(original.signal.aborted, false);
    },
    async wait() { return { reason: "timeout" }; },
  };
  handle = makeBridge(controller, policy);
  try {
    await handle("start", { task_id: taskId, cwd: folder, goal: "Use native question fixture" });
    await setImmediate();
    const { pending } = await handle("status", { task_id: taskId });
    assert.equal(pending.kind, "waiting_input");
    assert.equal((await handle("respond", { task_id: taskId, request_id: "wrong", answer: "1" })).pending.id, pending.id);
    assert.equal((await handle("respond", { task_id: taskId, request_id: pending.id, answer: "1" })).pending, undefined);
    await setImmediate();
    assert.deepEqual(received, { answers: [{ id: "q", selected: ["CSV"] }] });
    assert.equal(forwarded.aborted, true);
  } finally {
    await rm(folder, { recursive: true, force: true });
  }
});

test("CUA catalog and calls are scoped to the approved native turn", { timeout: 15000 }, async () => {
  const task_id = "af5aefb9-9750-4bb0-8bfb-f0139d8de721";
  const folder = await realpath(process.cwd());
  const token = "c".repeat(43);
  const catalog = ["cua_get_api_reference", "cua_run_code", "cua_reset"].map(name => ({
    name, description: name + "文".repeat(4000),
    inputSchema: { type: "object", properties: name === "cua_run_code" ? { code: { type: "string" } } : {} },
  }));
  const long = "长".repeat(160000);
  const requests = [];
  let catalogOverride;
  const local = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const rpc = JSON.parse(Buffer.concat(chunks));
    requests.push({ auth: req.headers.authorization, rpc });
    const result = rpc.method === "tools/list" ? { tools: catalogOverride ?? catalog } :
      { content: [{ type: "text", text: long }, { type: "text", text: "end" }] };
    res.setHeader("Content-Type", "application/json");
    res.end(JSON.stringify({ jsonrpc: "2.0", id: rpc.id, result }));
  });
  await new Promise(resolve => local.listen(0, "127.0.0.1", resolve));
  try {
    const tools = new Map();
    const events = [];
    const agent = { session: { id: "ffa-work-" + task_id, snapshotEvents: () => events },
      ctx: { tools: { register(definition, options) {
        tools.set(definition.name, { definition, ...options });
        return () => tools.delete(definition.name);
      } } } };
    let finish;
    const gate = new Promise(resolve => { finish = resolve; });
    const controller = {
      async create(request) { return request; },
      async resolveAgent() { return { agent }; },
      async prompt() { events.push({ type: "turn/start", data: { turn: 1 } }); },
      async wait() { await gate; return { reason: "idle" }; },
      async cancel() { finish(); },
    };
    const body = { task_id, cwd: folder, goal: "observe", cua: { port: local.address().port, token } };
    const policy = { workspaceId: "fixture", preset: "restricted", allowEdit: true };
    const bridge = makeBridge(controller, new Map([[folder.toLowerCase(), policy]]));
    await assert.rejects(bridge("start", body));
    policy.allowCua = true;
    await assert.rejects(bridge("start", { ...body, edit: body.cua }));
    await assert.rejects(bridge("start", { ...body, cua: { ...body.cua, token: "" } }));
    await bridge("start", body);
    for (let i = 0; i < 1000 && !events.length; i++) await new Promise(resolve => setTimeout(resolve, 3));
    assert.deepEqual([...tools.keys()], catalog.map(row => row.name));
    const exec = { agent, signal: AbortSignal.timeout(10000) };
    const run = tools.get("cua_run_code");
    await assert.rejects(run.definition.execute({}, exec));
    events.push({ type: "user/message", data: { source: { rpcId: task_id } } });
    await assert.rejects(run.definition.execute({}, { ...exec, agent: { ...agent } }));
    for (const row of catalog) {
      const tool = tools.get(row.name);
      assert.deepEqual(tool.definition.parameters, row.inputSchema);
      assert.equal(tool.definition.description, row.description);
      assert.equal(tool.when({ agent }), true);
      const args = row.name === "cua_run_code" ? { code: "sample" } : {};
      assert.equal(await tool.definition.execute(args, exec), long + "\nend");
      assert.deepEqual(requests.at(-1).rpc.params, { name: row.name, arguments: args });
    }
    assert.equal(requests.every(req => req.auth === "Bearer " + token), true);
    assert.equal(requests[0].rpc.method, "tools/list");
    await assert.rejects(bridge("start", { ...body, cua: { ...body.cua, token: "x".repeat(43) } }));
    const status = await bridge("status", { task_id });
    assert.equal(status.state, "running");
    assert.ok(!JSON.stringify(status).includes(token));
    await bridge("cancel", { task_id });
    await setImmediate();
    assert.equal(run.when({ agent }), false);
    await assert.rejects(run.definition.execute({}, exec));
    assert.equal(tools.size, 0);
    assert.equal((await bridge("status", { task_id })).state, "cancelled");
    catalogOverride = [...catalog, { ...catalog[0], name: "read_file" }];
    const other = "af5aefb9-9750-4bb0-8bfb-f0139d8de722";
    await bridge("start", { ...body, task_id: other });
    for (let i = 0; i < 1000 && (await bridge("status", { task_id: other })).state === "starting"; i++) {
      await new Promise(resolve => setTimeout(resolve, 3));
    }
    assert.equal((await bridge("status", { task_id: other })).state, "failed");
    assert.equal(tools.size, 0);
  } finally {
    local.closeAllConnections();
    await new Promise(resolve => local.close(resolve));
  }
});

test("native CUA commits a long turn even when its task prompt precedes the last history page", async () => {
  const task_id = "af5aefb9-9750-4bb0-8bfb-f0139d8de723";
  const folder = await realpath(process.cwd());
  const toolNames = ["cua_get_api_reference", "cua_run_code", "cua_reset"];
  const local = createServer((_request, response) => {
    response.end(JSON.stringify({ jsonrpc: "2.0", id: 1, result: { tools: toolNames.map(name => ({
      name, description: name, inputSchema: { type: "object", properties: {} },
    })) } }));
  });
  await new Promise(resolve => local.listen(0, "127.0.0.1", resolve));
  try {
    const session = { id: "ffa-work-" + task_id, snapshotEvents: () => [] };
    const agent = { session, ctx: { tools: { register: () => () => {} } } };
    let calls = 0;
    const bridge = makeBridge({
      async create(request) { return request; },
      async resolveAgent() { return { agent }; },
      async prompt() {},
      async wait() { return { reason: "idle" }; },
      async events({ beforeSeq, throughSeq }) {
        calls++;
        if (beforeSeq === undefined) return { cursor: 104, hasMore: true, records: [
          { event: { type: "assistant/message", seq: 103, data: { turn: 1, message: {
            content: [{ type: "text", text: "confirmed" }],
          } } } },
          { event: { type: "turn/end", seq: 104, data: { turn: 1, reason: { kind: "completed" } } } },
        ] };
        assert.equal(beforeSeq, 103);
        assert.equal(throughSeq, 104);
        return { hasMore: false, records: [
          { event: { type: "turn/start", seq: 1, data: { turn: 1 } } },
          { event: { type: "user/message", seq: 2, data: { source: { rpcId: task_id } } } },
        ] };
      },
    }, new Map([[folder.toLowerCase(), { workspaceId: "w", preset: "restricted", allowCua: true }]]));
    await bridge("start", { task_id, cwd: folder, goal: "observe", cua: { port: local.address().port, token: "x".repeat(43) } });
    for (let i = 0; i < 500 && calls < 2; i++) await new Promise(resolve => setTimeout(resolve, 4));
    assert.equal((await bridge("status", { task_id })).summary, "confirmed");
    assert.equal(calls, 2);
  } finally {
    local.closeAllConnections();
    await new Promise(resolve => local.close(resolve));
  }
});
