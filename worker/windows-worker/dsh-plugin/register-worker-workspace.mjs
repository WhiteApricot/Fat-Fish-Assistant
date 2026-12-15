import { createHash, randomUUID } from "node:crypto";
import { readFile, realpath, rename, stat, unlink, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { isAbsolute } from "node:path";
import { setTimeout as delay } from "node:timers/promises";

export const name = "ffa-work-desktop-workspace";
export const inject = ["workspaceRegistry", "sessionController", "agentPresets"];

async function receipt(path, value) {
  const suffix = "." + randomUUID() + ".part";
  const draft = typeof path === "string" ? path + suffix : new URL(path.href + suffix);
  try {
    await writeFile(draft, JSON.stringify(value), { flag: "wx" });
    await rename(draft, path);
  } finally {
    await unlink(draft).catch(() => {});
  }
}

function comparablePath(path) {
  return process.platform === "win32" ? path.toLowerCase() : path;
}

async function register(ctx, config, path, presetSha256, allowEdit) {
  if (typeof path !== "string" || !isAbsolute(path) ||
      (process.platform === "win32" && !/^[A-Za-z]:[\\/]/.test(path))) {
    throw new Error("Invalid registered workspace path");
  }
  const resolved = await realpath(path);
  const workspace = await ctx.workspaceRegistry.resolveByPath(resolved) ??
    await ctx.workspaceRegistry.create(resolved);
  if (typeof workspace?.id !== "string" || !workspace.id || !workspace.path ||
      comparablePath(await realpath(workspace.path)) !== comparablePath(resolved)) {
    throw new Error("Workspace registration did not resolve to the intended path");
  }
  return { path: resolved, workspaceId: workspace.id, preset: config.preset, presetSha256,
    restrictedPresetVerified: true, allowEdit };
}

async function presetDigest(ctx, name) {
  const deadline = Date.now() + 10_000;
  do {
    try {
      const document = await ctx.agentPresets.readDocument(name);
      if (typeof document?.content === "string") return createHash("sha256").update(document.content).digest("hex");
    } catch {}
    await delay(200);
  } while (Date.now() < deadline);
  throw new Error("Worker desktop preset is unavailable");
}

async function authenticatedBridge(port, token, signal) {
  for (let attempt = 0; attempt < 12; attempt++) {
    try {
      const response = await fetch(`http://127.0.0.1:${port}/v1/status`, {
        method: "POST", redirect: "error", signal: AbortSignal.any([signal, AbortSignal.timeout(1000)]),
        headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" },
        body: JSON.stringify({ task_id: randomUUID() }),
      });
      if (response.status === 409) return;
    } catch {}
    await delay(200, undefined, { signal });
  }
  throw new Error("Worker desktop bridge authentication check did not pass");
}

async function addEditing(ctx, config, rows, digest, startedAt) {
  const settings = new URL("./app-edit-workspace.json", import.meta.url);
  const ready = new URL("./app-edit-ready.json", import.meta.url);
  const error = new URL("./app-edit-ready.json.error", import.meta.url);
  let added;
  try {
    const metadata = await stat(settings).catch((error) => {
      if (error.code !== "ENOENT") throw error;
      return null;
    });
    if (!metadata) return;
    if (!metadata.isFile() || metadata.size > 4096) throw new Error("Invalid edit registration file");
    const { path } = JSON.parse(await readFile(settings, "utf8"));
    const row = await register(ctx, config, path, digest, true);
    if (row.workspaceId === rows[0].workspaceId || comparablePath(row.path) === comparablePath(rows[0].path)) {
      throw new Error("An independent editing workspace is required");
    }
    rows.push(row);
    added = row;
    await receipt(ready, { startedAt, port: config.port, readOnly: rows[0].workspaceId, edit: row.workspaceId });
  } catch {
    if (added) rows.splice(rows.indexOf(added), 1);
    await receipt(error, { startedAt, code: "edit_workspace_registration_failed" }).catch(() => {});
  }
}

async function start(ctx, config) {
  const startedAt = new Date().toISOString();
  const presetSha256 = await presetDigest(ctx, config.preset);
  const readOnly = await register(ctx, config, config.path, presetSha256, false);
  const rows = [readOnly];
  const { apply: startBridge, readManagedToken } = await import(config.bridge);
  const token = config.tokenFile === undefined ? process.env.FFA_WORK_DSH_DESKTOP_TOKEN : readManagedToken(config.tokenFile);
  if (typeof token !== "string" || token.length < 32) throw new Error("Worker desktop bridge token is unavailable");
  startBridge(ctx, { port: config.port, tokenFile: config.tokenFile, workspaces: rows });
  await authenticatedBridge(config.port, token, AbortSignal.timeout(15000));
  await receipt(config.ready, { workspaceId: readOnly.workspaceId, presetSha256 });
  await addEditing(ctx, config, rows, presetSha256, startedAt);
  const path = fileURLToPath(new URL("../state/Computer%20Use", import.meta.url));
  const ready = new URL("./cua-ready.json", import.meta.url);
  try {
    const row = await register(ctx, config, path, presetSha256, false);
    if (comparablePath(row.path) !== comparablePath(path) ||
        rows.some(other => other.workspaceId === row.workspaceId)) throw new Error("Invalid CUA path");
    rows.push({ ...row, allowCua: true });
    await receipt(ready, { startedAt, workspaceId: row.workspaceId });
  } catch {
    await receipt(new URL("./cua-ready.json.error", import.meta.url),
                  { startedAt, code: "cua_registration_failed" }).catch(() => {});
  }
}

export function apply(ctx, config) {
  void start(ctx, config).catch(async () => {
    await receipt(config.ready + ".error", { code: "read_only_bridge_start_failed" }).catch(() => {});
  });
}

export default { name, inject, apply };
