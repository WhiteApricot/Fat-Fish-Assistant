// Run the pinned platform publisher, guarding the exact outbound request.
import readline from 'node:readline'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, uid] = process.argv
if (!path.isAbsolute(tools) || !/^[1-9][0-9]{0,23}$/.test(uid ?? '')) process.exit(2)
const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity })
const lines = input[Symbol.asyncIterator]()
const send = frame => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', ...frame }) + '\n')
const call = JSON.parse((await lines.next()).value)
if (call.jsonrpc !== '2.0' || call.method !== 'publication/submit' || !Number.isSafeInteger(call.id)) process.exit(2)
const text = call.params?.body
if (typeof text !== 'string') process.exit(2)
if (!text.trim() || Buffer.byteLength(text) > 1500 || text.startsWith('--')) process.exit(2)
const script = path.join(tools, 'commands', 'dynamic.mjs')
const fetch = globalThis.fetch
let loginCookie
let attempt = false
let submitted = false
let resultId
globalThis.fetch = async (address, options = {}) => {
  const url = new URL(address)
  const method = (options.method ?? 'GET').toUpperCase()
  const cookie = new Headers(options.headers).get('cookie')
  if (url.origin !== 'https://api.bilibili.com') throw new Error('Unexpected publication endpoint')
  if (method === 'GET' && url.pathname === '/x/web-interface/nav') {
    const response = await fetch(address, { ...options, redirect: 'error' })
    const nav = await response.clone().json()
    if (!cookie || nav.code !== 0 || nav.data?.isLogin !== true || String(nav.data.mid) !== uid)
      throw new Error('Publication account mismatch')
    loginCookie = cookie
    return response
  }
  if (method !== 'POST' || url.pathname !== '/x/dynamic/feed/create/dyn' || attempt ||
      !loginCookie || loginCookie !== cookie) throw new Error('Unexpected publication request')
  const body = JSON.parse(options.body)
  const request = body.dyn_req
  const contents = request?.content?.contents
  if (request?.scene !== 1 || !Array.isArray(contents) || contents.length !== 1 ||
      contents[0].type !== 1 || contents[0].raw_text !== text || contents[0].biz_id !== '' ||
      Object.keys(request).sort().join(',') !== 'content,meta,scene')
    throw new Error('Publication payload mismatch')
  attempt = true
  send({ id: 'authorize', method: 'publication/authorize', params: { uid } })
  const allowed = JSON.parse((await lines.next()).value)
  if (allowed.jsonrpc !== '2.0' || allowed.id !== 'authorize' || allowed.result !== true)
    throw new Error('Publication authorization revoked')
  submitted = true
  const response = await fetch(address, { ...options, redirect: 'error' })
  const result = await response.clone().json()
  const id = result.data?.dyn_id_str
  if (response.ok && result.code === 0 && typeof id === 'string' && /^[1-9][0-9]{0,23}$/.test(id)) resultId = id
  return response
}
process.argv = [process.execPath, script, 'post', '--text', text, '--go']
const exit = process.exit
const finish = result => {
  input.close()
  process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: call.id, result }) + '\n', () => exit(0))
}
const finishTool = code => {
  if (code === 0 && resultId) return finish({ id: resultId })
  if (!submitted) return finish({ status: 'not_submitted', reason: code === 3 ? 'profile_of_tool' : 'preflight' })
  exit(code === 0 ? 3 : code)
}
class ToolExit extends Error {
  constructor(code) {
    super('Fixed publication command exited')
    this.code = code
  }
}
process.exit = code => { throw new ToolExit(code) }
console.log = () => {}
console.error = () => {}
try {
  await import(pathToFileURL(script).href)
  finishTool(0)
} catch (error) {
  finishTool(error instanceof ToolExit ? error.code : 1)
}
