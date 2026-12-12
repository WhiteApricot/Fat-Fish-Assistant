/** Worker-owned SDK transport. The pinned Harness never receives a real key. */
"use strict";

const { createInterface } = require("node:readline");
const { PassThrough } = require("node:stream");
const actualFetch = globalThis.fetch;
const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
const sdkInput = new PassThrough();
let pending = null;
let sequence = 0;
Object.defineProperty(process, "stdin", { value: sdkInput });

input.on("line", (line) => {
  const frame = JSON.parse(line);
  if (pending && frame.id === pending.id) {
    const { settle } = pending;
    pending = null;
    settle(frame.result);
  } else {
    sdkInput.write(line + "\n");
  }
});
input.on("close", () => {
  sdkInput.end();
  pending?.settle(null);
  pending = null;
});

globalThis.fetch = async (resource, options) => {
  const request = new Request(resource, options);
  const url = new URL(request.url);
  if (process.env.FFA_WORK_MCP_URL && url.href === process.env.FFA_WORK_MCP_URL) {
    return actualFetch(request, { redirect: "error" });
  }
  if (request.method !== "POST" ||
      url.origin + url.pathname !== "https://worker-model.invalid/anthropic/v1/messages" ||
      !["", "?beta=true"].includes(url.search) || pending ||
      sequence >= (process.env.FFA_WORK_MCP_URL || process.env.FFA_WORK_INTERACTIVE ? 9 : 4) ||
      !request.headers.get("content-type")?.startsWith("application/json")) {
    throw new TypeError("Model request is outside the Worker relay");
  }
  request.signal.throwIfAborted();
  const body = await request.text();
  if (Buffer.byteLength(body) > 131072) throw new TypeError("Oversized model request");
  request.signal.throwIfAborted();
  const id = "worker-model:" + ++sequence;
  return new Promise((resolve, reject) => {
    const abort = () => {
      pending = null;
      reject(request.signal.reason);
    };
    request.signal.addEventListener("abort", abort, { once: true });
    pending = { id, settle(result) {
      request.signal.removeEventListener("abort", abort);
      if (!result || !Number.isInteger(result.status) || typeof result.body !== "string") {
        reject(new Error("Worker model relay closed"));
        return;
      }
      resolve(new Response(Buffer.from(result.body, "base64"), {
        status: result.status,
        headers: { "content-type": result.status === 200 ? "text/event-stream" : "application/json" },
      }));
    } };
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, method: "worker/model", params: { body } }) + "\n");
  });
};
