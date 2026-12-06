// Public creator activity through the fixed tool's request guard.
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, uid] = process.argv
const canonical = /^[1-9][0-9]{0,23}$/
if (!path.isAbsolute(tools) || !canonical.test(uid ?? '')) process.exit(2)
const { guardedFetch } = await import(pathToFileURL(path.join(tools, 'lib', 'traffic.mjs')).href)
const { exactJson } = await import(pathToFileURL(path.join(tools, 'lib', 'json-exact.mjs')).href)
const endpoint = new URL('https://api.vc.bilibili.com/dynamic_svr/v1/dynamic_svr/space_history')
endpoint.search = new URLSearchParams({ host_uid: uid, offset_dynamic_id: '0', need_top: '0' })
const userSpace = 'https://space.bilibili.com/' + uid

const realFetch = globalThis.fetch
globalThis.fetch = async (address, options = {}) => {
  const url = new URL(address)
  const headers = new Headers(options.headers)
  if (url.href !== endpoint.href || (options.method ?? 'GET').toUpperCase() !== 'GET' ||
      headers.has('cookie') || headers.has('authorization')) throw new Error('Unexpected space request')
  const response = await realFetch(address, { ...options, redirect: 'error' })
  if (!response.ok || !response.body) return response
  const stream = response.body.getReader()
  const cap = 262144
  let size = 0
  const bytes = []
  for (;;) {
    const { value, done } = await stream.read()
    if (done) break
    size += value.byteLength
    if (size > cap) {
      await stream.cancel()
      throw new Error('Creator activity exceeds read budget')
    }
    bytes.push(value)
  }
  return new Response(Buffer.concat(bytes, size), { status: response.status, headers: response.headers })
}

try {
  const response = await guardedFetch(endpoint, { headers: { referer: userSpace }, redirect: 'error' })
  if (!response.ok || !response.body) process.exit(3)
  const raw = await exactJson(response)
  if (raw.code !== 0 || !Array.isArray(raw.data?.cards)) process.exit(3)
  const rows = []
  for (const card of raw.data.cards.slice(0, 6)) {
    const desc = card?.desc
    if (String(desc?.uid ?? '') !== uid || !canonical.test(desc?.dynamic_id_str ?? '') ||
        !Number.isSafeInteger(desc.timestamp) || desc.timestamp <= 0 || !Number.isSafeInteger(desc.type)) continue
    rows.push({ id: desc.dynamic_id_str, published_at: desc.timestamp, type: desc.type })
  }
  process.stdout.write(JSON.stringify({ creator: uid, rows }))
} catch {
  process.exit(3)
}
