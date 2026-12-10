// Resolve one already-bound recipient with the pinned profile diagnostic.
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, account, recipient] = process.argv
const id = /^[1-9][0-9]{0,23}$/
if (!path.isAbsolute(tools) || !id.test(account) || !id.test(recipient) || account === recipient) process.exit(2)
const script = path.join(tools, 'diagnostics', 'whois.mjs')
const { exactJson } = await import(pathToFileURL(path.join(tools, 'lib', 'json-exact.mjs')).href)
const realFetch = globalThis.fetch
let verifiedCookie
let name
globalThis.fetch = async (address, opts = {}) => {
  const url = new URL(address)
  const cookie = new Headers(opts.headers).get('cookie')
  const nav = url.pathname === '/x/web-interface/nav'
  if (url.origin !== 'https://api.bilibili.com' || (opts.method ?? 'GET').toUpperCase() !== 'GET' ||
      !cookie || (!nav && (url.pathname !== '/x/space/wbi/acc/info' ||
      url.searchParams.get('mid') !== recipient || cookie !== verifiedCookie))) throw new Error('Unexpected profile request')
  const reply = await realFetch(address, { ...opts, redirect: 'error' })
  const parsed = await exactJson(reply.clone())
  if (!reply.ok || parsed.code !== 0) throw new Error('Profile unavailable')
  if (nav) {
    if (parsed.data?.isLogin !== true || String(parsed.data.mid) !== account) throw new Error('Profile account mismatch')
    verifiedCookie = cookie
  } else if (String(parsed.data?.mid) === recipient) name = parsed.data.name
  return reply
}
process.argv = [process.execPath, script, recipient]
console.log = () => {}
console.error = () => {}
try {
  await import(pathToFileURL(script).href)
  if (typeof name !== 'string' || !name.trim() || Array.from(name).length > 32 ||
      /[\u0000-\u001f\u007f-\u009f@\s]/u.test(name)) process.exit(3)
  process.stdout.write(JSON.stringify({ mid: recipient, name }))
} catch {
  process.exit(3)
}
