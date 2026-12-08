import fs from 'node:fs';
import path from 'node:path';
import { randomBytes } from 'node:crypto';

const route = '/ffa-bilibili/api/settings';
const instanceFile = new URL('./local-instance.json', import.meta.url);

function localDirectory() {
  const value = process.env.FFA_DSH_BILI_SETTINGS_DIR
    ?? JSON.parse(fs.readFileSync(instanceFile, 'utf8')).directory;
  if (typeof value !== 'string' || !path.isAbsolute(value)
      || path.basename(value) !== 'ffa-dsh-bili-settings' || path.basename(path.dirname(value)) !== 'private') {
    throw new Error('Unconfigured FFA settings directory');
  }
  const stat = fs.lstatSync(value);
  if (!stat.isDirectory() || stat.isSymbolicLink() || fs.realpathSync(value) !== path.normalize(value)) {
    throw new Error('FFA settings directory is not a local directory');
  }
  return value;
}

export function browserRequestAllowed(req, connection) {
  if (!['127.0.0.1', '::1', '::ffff:127.0.0.1'].includes(req.socket?.remoteAddress)) return false;
  if (typeof connection?.requestRejection !== 'function' || connection.requestRejection(req)) return false;
  const host = req.headers?.host ?? '';
  if (!/^(localhost|127\.0\.0\.1|\[::1\])(?::[0-9]+)?$/i.test(host)) return false;
  if (req.headers['sec-fetch-site'] === 'cross-site') return false;
  return req.method === 'GET' ||
    (req.method === 'POST' && req.headers.origin === 'http://' + host
      && req.headers['content-type']?.split(';')[0] === 'application/json');
}

function readSafe(directory, name, maxAgeMs = Infinity) {
  const target = path.join(directory, name);
  try {
    const stat = fs.lstatSync(target);
    if (!stat.isFile() || stat.nlink !== 1 || stat.size > (name === 'state.json' ? 49152 : 16384) || Date.now() - stat.mtimeMs > maxAgeMs) return null;
    return JSON.parse(fs.readFileSync(target, 'utf8'));
  } catch {
    return null;
  }
}

function respond(res, code, payload) {
  res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(JSON.stringify(payload));
}

function enqueue(dir, request) {
  const target = path.join(dir, 'request.json');
  if (fs.existsSync(target) || fs.existsSync(path.join(dir, 'processing.json'))) {
    return null;
  }
  const id = randomBytes(16).toString('hex');
  const temporary = path.join(dir, '.' + id);
  try {
    fs.writeFileSync(temporary, JSON.stringify({ ...request, id, created_at: Date.now() / 1000 }), { flag: 'wx', mode: 0o600 });
    fs.renameSync(temporary, target);
  } finally {
    if (fs.existsSync(temporary)) fs.unlinkSync(temporary);
  }
  return id;
}

export default {
  name: 'ffa-bilibili-settings',
  inject: ['webServer', 'connection'],
  apply(ctx) {
    const dispose = ctx.webServer.register({
      kind: 'exact',
      path: route,
      handler: async (req, res) => {
        try {
          if (!browserRequestAllowed(req, ctx.get('connection') || ctx.connection)) {
            return respond(res, 403, { ok: false, error: '请通过本机 DSH 设置页访问。' });
          }
          const dir = localDirectory();
          const state = readSafe(dir, 'state.json', 25000);
          if (req.method === 'GET') {
            return respond(res, 200, { ok: true, state, result: readSafe(dir, 'result.json') });
          }
          if (!state?.status || state.status.owner) {
            return respond(res, 409, { ok: false, error: '未能核验肥鱼助手的主人私聊，请稍后刷新。' });
          }
          const chunks = [];
          let total = 0;
          for await (const chunk of req) {
            total += chunk.length;
            if (total > 4096) return respond(res, 413, { ok: false, error: '设置请求过大。' });
            chunks.push(chunk);
          }
          const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
          if (!body || Object.keys(body).length !== 3 || typeof body.section !== 'string'
              || typeof body.action !== 'string' || !Array.isArray(body.values)) {
            return respond(res, 400, { ok: false, error: '设置请求无效。' });
          }
          const id = enqueue(dir, { section: body.section, action: body.action, values: body.values });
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
