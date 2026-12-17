// Public creator activity through the fixed tool's request guard.
import path from 'node:path'
import { discoveryAccess } from './bili_discovery_access.mjs'
import { pathToFileURL } from 'node:url'

const [, , tools, uid, offset] = process.argv
const canonical = /^[1-9][0-9]{0,23}$/
const validOffset = value => typeof value === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(value)
if (!path.isAbsolute(tools) || !canonical.test(uid ?? '') || (offset !== undefined && !validOffset(offset))) process.exit(2)
const { guardedFetch } = await import(pathToFileURL(path.join(tools, 'lib', 'traffic.mjs')).href)
const { exactJson } = await import(pathToFileURL(path.join(tools, 'lib', 'json-exact.mjs')).href)
const cookie = await discoveryAccess(tools)
const endpoint = new URL('https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space')
endpoint.searchParams.set('host_mid', uid)
if (offset) endpoint.searchParams.set('offset', offset)
const userSpace = 'https://space.bilibili.com/' + uid
const riskCodes = new Set([-412, -352, -799, -509, -10403])
const respond = data => process.stdout.write(JSON.stringify({ creator: uid, ...data }))

const realFetch = globalThis.fetch
let requested = false
globalThis.fetch = async (address, options = {}) => {
  const url = new URL(address)
  const headers = new Headers(options.headers)
  if (requested || url.href !== endpoint.href || (options.method ?? 'GET').toUpperCase() !== 'GET' ||
      headers.has('cookie') || headers.has('authorization') || headers.has('proxy-authorization')) {
    throw new Error('Unexpected space request')
  }
  requested = true
  if (cookie) headers.set('cookie', cookie)
  const response = await realFetch(endpoint.href, { ...options, headers, redirect: 'error', credentials: 'omit' })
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
  if ([412, 429].includes(response.status)) {
    respond({ error: 'rate_limited' })
  } else if (response.status === 401) {
    respond({ error: 'login_required' })
  } else if (response.status === 403) {
    respond({ error: 'restricted' })
  } else if (!response.ok || !response.body) {
    respond({ error: 'unavailable' })
  } else {
    await projectActivity(response)
  }
} catch (error) {
  respond({ error: requestFailure(error) })
}

function requestFailure(error) {
  if (error?.code !== 'BILI_TRAFFIC_PAUSED') return 'unavailable'
  if (/^(?:请求已暂停，|已有接口风控等待尚未结束)/u.test(error.message)) return 'rate_limited'
  if (error.message?.startsWith('账号需要人工处理登录或验证码')) return 'restricted'
  return 'paused'
}

async function projectActivity(response) {
  const raw = await exactJson(response)
  if (riskCodes.has(raw.code)) return respond({ error: 'rate_limited' })
  if (raw.code === -101) return respond({ error: 'login_required' })
  if ([-105, 12015].includes(raw.code)) return respond({ error: 'restricted' })
  if (raw.code !== 0 || !Array.isArray(raw.data?.items)) return respond({ error: 'unavailable' })
  const rows = []
  const seen = new Set()
  let examined = 0
  let name
  for (const item of raw.data.items.slice(0, 30)) {
    examined += 1
    const author = item?.modules?.module_author
    if (item?.visible === false || String(author?.mid ?? '') !== uid || typeof item?.id_str !== 'string' ||
        !canonical.test(item.id_str) || seen.has(item.id_str) ||
        !Number.isSafeInteger(author.pub_ts) || author.pub_ts <= 0 ||
        !/^DYNAMIC_TYPE_[A-Z_]{1,30}$/.test(item.type ?? '')) continue
    if (!name && typeof author.name === 'string') name = author.name.slice(0, 120)
    seen.add(item.id_str)
    const bvid = item.type === 'DYNAMIC_TYPE_AV' ? item.modules?.module_dynamic?.major?.archive?.bvid : undefined
    rows.push({ id: item.id_str, published_at: author.pub_ts, type: item.type,
      bvid: /^BV[A-Za-z0-9]{10}$/.test(bvid ?? '') ? bvid : undefined })
    if (rows.length === 6) break
  }
  const next = raw.data.has_more === true && validOffset(raw.data.offset) && raw.data.offset !== offset
    ? raw.data.offset
    : undefined
  respond({
    rows, name, received: raw.data.items.length, examined,
    has_more: typeof raw.data.has_more === 'boolean' ? raw.data.has_more : undefined,
    next_offset: next,
  })
}
