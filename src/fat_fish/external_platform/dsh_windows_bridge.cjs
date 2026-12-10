/** Route the pinned SDK's model request over its inherited protocol pipes. */
"use strict";

const { createInterface } = require("node:readline");
const { PassThrough } = require("node:stream");
const fs = require("node:fs");
const path = require("node:path");

// The pinned Windows JSONL store checks the already-created profile's volume
// and every ancestor before writing. It uses extended Windows path aliases
// after the volume root. Answer only that these known ancestors are directories.
// No filesystem call is granted to the parent directories.
const workspace = path.resolve(process.env.DSH_HOME);
const ancestors = new Set();
for (let folder = path.dirname(workspace); ; folder = path.dirname(folder)) {
  ancestors.add(folder.toLowerCase());
  ancestors.add(path.toNamespacedPath(folder).toLowerCase());
  if (path.dirname(folder) === folder) break;
}
const nativeStat = fs.promises.stat;
fs.promises.stat = async function (target, options) {
  try {
    return await nativeStat(target, options);
  } catch (error) {
    if (typeof target === "string" && ancestors.has(target.toLowerCase()) &&
        (error.code === "EPERM" || error.code === "EACCES")) {
      return { isDirectory: () => true };
    }
    throw error;
  }
};

const root = "https://ffa-model.invalid/anthropic/v1/messages";
const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
const sdkInput = new PassThrough();
const pending = new Map();
let sequence = 0;
Object.defineProperty(process, "stdin", { value: sdkInput });

input.on("line", (line) => {
  const frame = JSON.parse(line);
  if (typeof frame.id === "string" && frame.id.startsWith("ffa-model:")) {
    const settle = pending.get(frame.id);
    if (settle) {
      pending.delete(frame.id);
      settle(frame.result);
    }
  } else {
    sdkInput.write(line + "\n");
  }
});
input.on("close", () => {
  sdkInput.end();
  for (const settle of pending.values()) settle(null);
  pending.clear();
});

globalThis.fetch = async (resource, options) => {
  const request = new Request(resource, options);
  const url = new URL(request.url);
  if (request.method !== "POST" || url.origin + url.pathname !== root ||
      !["", "?beta=true"].includes(url.search) ||
      !request.headers.get("content-type")?.startsWith("application/json") ||
      pending.size !== 0 || sequence >= 4) {
    throw new TypeError("The isolated SDK only accepts a bounded model request");
  }
  request.signal.throwIfAborted();
  const body = await request.text();
  if (Buffer.byteLength(body) > 131072) throw new TypeError("Model request exceeds budget");
  const id = `ffa-model:${++sequence}`;
  return await new Promise((resolve, reject) => {
    const cancel = () => {
      pending.delete(id);
      reject(request.signal.reason);
    };
    request.signal.addEventListener("abort", cancel, { once: true });
    pending.set(id, (result) => {
      request.signal.removeEventListener("abort", cancel);
      if (!result || !Number.isInteger(result.status) || typeof result.body !== "string") {
        reject(new TypeError("The local model bridge stopped"));
        return;
      }
      resolve(new Response(Buffer.from(result.body, "base64"), {
        status: result.status,
        headers: { "content-type": result.status === 200 ? "text/event-stream" : "application/json" },
      }));
    });
    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id, method: "ffa/model", params: { body } }) + "\n");
  });
};
