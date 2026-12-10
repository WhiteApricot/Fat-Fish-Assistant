// Run the pinned comment command. Only the elected, exact POST may leave this process.
import readline from 'node:readline'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, uid] = process.argv
const id = /^[1-9][0-9]{0,23}$/
const isId = value => typeof value === 'string' && id.test(value)
if (!path.isAbsolute(tools) || !isId(uid)) process.exit(2)
const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity })
const lines = input[Symbol.asyncIterator]()
const send = frame => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', ...frame }) + '\n')
const call = JSON.parse((await lines.next()).value)
const intent = call.params
if (call.jsonrpc !== '2.0' || call.method !== 'comment/submit' || !Number.isSafeInteger(call.id) ||
    !intent || !isId(intent.oid) || !Number.isInteger(intent.type) || typeof intent.body !== 'string' ||
    !intent.body.trim() || intent.body.startsWith('--') || Buffer.byteLength(intent.body) > 1000 ||
    (intent.root === null ? intent.parent !== null : !isId(intent.root) || !isId(intent.parent))) process.exit(2)
const video = typeof intent.target === 'string' && intent.target.match(/^https:\/\/www\.bilibili\.com\/video\/(BV[A-Za-z0-9]{10})$/)
const dynamic = typeof intent.target === 'string' && intent.target.match(/^https:\/\/www\.bilibili\.com\/opus\/([1-9][0-9]{0,23})$/)
if (!(video && intent.type === 1) && !(dynamic && [11, 17].includes(intent.type))) process.exit(2)

const script = path.join(tools, 'commands', 'comment.mjs')
const { exactJson } = await import(pathToFileURL(path.join(tools, 'lib', 'json-exact.mjs')).href)
if (intent.parent !== null) {
  // Core has already reserved and rate-checked this reply. Use its reply policy
  // in this worker while keeping the pinned tool's traffic and quota checks.
  const { config } = await import(pathToFileURL(path.join(tools, 'lib', 'config.mjs')).href)
  config().listen.oncePerPerson = false
}
const realFetch = globalThis.fetch
let loginCookie
let attempted = false
let submitted = false
let reply
globalThis.fetch = async (address, options = {}) => {
  const url = new URL(address)
  const method = (options.method ?? 'GET').toUpperCase()
  const cookie = new Headers(options.headers).get('cookie')
  if (url.origin !== 'https://api.bilibili.com') throw new Error('Unexpected comment origin')
  if (method === 'GET' && url.pathname === '/x/web-interface/nav') {
    const response = await realFetch(address, { ...options, redirect: 'error' })
    const nav = await exactJson(response.clone())
    if (!response.ok || !cookie || nav.code !== 0 || nav.data?.isLogin !== true || String(nav.data.mid) !== uid ||
        (loginCookie && loginCookie !== cookie)) throw new Error('Comment account mismatch')
    loginCookie = cookie
    return response
  }
  if (method === 'GET' && url.searchParams.get('type') === String(intent.type) &&
      url.searchParams.get('oid') === intent.oid &&
      (url.pathname === '/x/v2/reply/main' ||
       (url.pathname === '/x/v2/reply/reply' && url.searchParams.get('root') === intent.root))) {
    if (cookie && cookie !== loginCookie) throw new Error('Comment preflight account mismatch')
    return await realFetch(address, { ...options, redirect: 'error' })
  }
  if (method !== 'POST' || url.pathname !== '/x/v2/reply/add' || !loginCookie ||
      cookie !== loginCookie || attempted || typeof options.body !== 'string') throw new Error('Unexpected comment request')
  const form = new URLSearchParams(options.body)
  const csrf = cookie.match(/(?:^|;\s*)bili_jct=([0-9a-f]{32})(?:;|$)/i)?.[1]
  const expected = { type: String(intent.type), oid: intent.oid, message: intent.body, plat: '1', csrf }
  if (intent.root !== null) Object.assign(expected, { root: intent.root, parent: intent.parent })
  if (!csrf || form.size !== Object.keys(expected).length ||
      Object.entries(expected).some(([name, value]) => form.get(name) !== value))
    throw new Error('Comment payload mismatch')
  attempted = true
  send({ id: 'authorize', method: 'comment/authorize', params: { uid } })
  const allowed = JSON.parse((await lines.next()).value)
  if (allowed.jsonrpc !== '2.0' || allowed.id !== 'authorize' || allowed.result !== true)
    throw new Error('Comment authorization revoked')
  submitted = true
  const response = await realFetch(address, { ...options, redirect: 'error' })
  const result = await exactJson(response.clone())
  const native = String(result.data?.rpid_str ?? result.data?.rpid ?? '')
  if (response.ok && result.code === 0 && isId(native)) reply = native
  return response
}

const args = ['--oid', intent.oid, '--type', String(intent.type), '--message', intent.body, '--go']
if (video) args.push('--bvid', video[1])
else args.push('--referer', intent.target)
if (intent.root !== null) args.push('--root', intent.root, '--parent', intent.parent)
process.argv = [process.execPath, script, ...args]
const exit = process.exit
const finish = code => {
  if (submitted && !reply) return exit(3)
  input.close()
  const result = submitted ? { id: reply } : { status: 'not_submitted', reason: code === 3 ? 'profile_of_tool' : 'preflight' }
  process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: call.id, result }) + '\n', () => exit(0))
}
class ToolExit extends Error {
  constructor(code) {
    super('Fixed comment command exited')
    this.code = code
  }
}
process.exit = code => { throw new ToolExit(code) }
console.log = () => {}
console.error = () => {}
try {
  await import(pathToFileURL(script).href)
  finish(0)
} catch (error) {
  finish(error instanceof ToolExit ? error.code : 1)
}
