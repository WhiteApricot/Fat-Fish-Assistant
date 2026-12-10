// Run the pinned detail inspector with either a clean profile or a verified Bot.
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, id, uid] = process.argv
if (!path.isAbsolute(tools) || !/^[1-9][0-9]{0,23}$/.test(id ?? '') ||
    (uid !== undefined && !/^[1-9][0-9]{0,23}$/.test(uid))) process.exit(2)
let cookie = null
if (uid !== undefined) {
  const { loadCred } = await import(pathToFileURL(path.join(tools, 'lib', 'cred.mjs')).href)
  const { sessdata, buvid3 } = loadCred()
  if (!sessdata || /[;\r\n]/.test(sessdata) || /[;\r\n]/.test(buvid3)) process.exit(3)
  cookie = `SESSDATA=${sessdata}` + (buvid3 ? `; buvid3=${buvid3}` : '')
}
const inspect = path.join(tools, 'verify', 'dynamic-inspect.mjs')
const realFetch = globalThis.fetch
let detail = null
let gone = false
let verified = false
globalThis.fetch = async (url, options) => {
  const request = new URL(url)
  const allowed = request.pathname === '/x/web-interface/nav' ||
    (request.pathname === '/x/polymer/web-dynamic/v1/detail' && request.searchParams.get('id') === id)
  if (request.origin !== 'https://api.bilibili.com' || !allowed ||
      (options?.method ?? 'GET').toUpperCase() !== 'GET') throw new Error('Unexpected read')
  const headers = new Headers(options?.headers)
  if (headers.has('cookie') || headers.has('authorization')) throw new Error('Authenticated read rejected')
  const isDetail = request.pathname.endsWith('/detail')
  if (cookie !== null) {
    if (isDetail && !verified) throw new Error('Bot authentication unavailable')
    headers.set('cookie', cookie)
  }
  const response = await realFetch(url, { ...options, headers, redirect: 'error' })
  if (isDetail && cookie === null && response.status === 410) {
    gone = true
    throw new Error('Requested public dynamic is explicitly gone')
  }
  if (isDetail) detail = await response.clone().json()
  else if (cookie !== null) {
    const nav = await response.clone().json()
    verified = nav.code === 0 && nav.data?.isLogin === true &&
      Number.isSafeInteger(nav.data.mid) && String(nav.data.mid) === uid
    if (!verified) throw new Error('Bot authentication mismatch')
  }
  return response
}
process.argv = [process.execPath, inspect, id]
console.log = () => {}
console.error = () => {}
try {
  await import(pathToFileURL(inspect).href)
} catch (error) {
  if (!gone) throw error
  detail = { http_status: 410, dynamic_id: id, authentication: 'anonymous' }
}
if (!detail || typeof detail !== 'object' || Array.isArray(detail)) process.exit(3)
process.stdout.write(JSON.stringify(detail))
