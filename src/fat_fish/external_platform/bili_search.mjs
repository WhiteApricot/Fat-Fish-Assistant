// Use the pinned BiliWhale API helpers for one page of public video discovery.
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, uid, page, query] = process.argv
const loginOnly = page === 'login-status' && process.argv.length === 5
const anonymous = !loginOnly && uid === 'anonymous'
if (!path.isAbsolute(tools) || (!anonymous && !/^[1-9][0-9]{0,23}$/.test(uid ?? '')) ||
    (!loginOnly && (!/^[1-3]$/.test(page ?? '') || !query?.trim() || Buffer.byteLength(query) > 240))) process.exit(2)
const api = 'https://api.bilibili.com'
const fetch = globalThis.fetch
let destination = api + '/x/web-interface/nav'
globalThis.fetch = async (address, options = {}) => {
  const headers = new Headers(options.headers)
  if (new URL(address).href !== destination || String(options.method ?? 'GET').toUpperCase() !== 'GET' ||
      headers.has('authorization') || headers.has('proxy-authorization') || (anonymous && headers.has('cookie'))) {
    throw Error('Search endpoint unavailable')
  }
  return fetch(destination, { ...options, redirect: 'error', credentials: 'omit' })
}
const { apiGet, signWbi } = await import(pathToFileURL(path.join(tools, 'lib', 'bili-api.mjs')).href)
const send = result => process.stdout.write(JSON.stringify({ page: Number(page), ...result }))
const cooldownCodes = new Set([-412, -352, -799, -509, -10403])

function classify(reply) {
  const code = reply?.code
  const message = typeof reply?.message === 'string' ? reply.message : ''
  if (cooldownCodes.has(code) || (code === -1 &&
      /^(?:HTTP (?:412|429)\b|请求已暂停[，,]|已有接口风控等待尚未结束|已达到本地读取预算)/u.test(message))) {
    return 'rate_limited'
  }
  if (code === -1 && message.startsWith('账号需要人工处理登录或验证码')) return 'action_required'
  if (code === -101) return 'bot_auth'
  if ((Number.isSafeInteger(code) && ![0, -1].includes(code)) ||
      (code === -1 && /^HTTP (?:400|401|403|404)\b/u.test(message))) return 'platform_rejected'
  return 'tool_unavailable'
}

async function search() {
  const headers = { referer: 'https://search.bilibili.com/' }
  try {
    if (!anonymous) {
      const { loadCred } = await import(pathToFileURL(path.join(tools, 'lib', 'cred.mjs')).href)
      const credentials = loadCred()
      if (typeof credentials.sessdata !== 'string' || !credentials.sessdata ||
          Object.values(credentials).some(value => /[;\x00-\x1f\x7f]/.test(value))) {
        return { error: 'tool_unavailable' }
      }
      headers.cookie = `SESSDATA=${credentials.sessdata}; bili_jct=${credentials.bili_jct}; buvid3=${credentials.buvid3}`
    }
    const nav = await apiGet(destination, headers, { noCache: true })
    if (nav?.code !== 0 && !(anonymous && nav?.code === -101)) return { error: classify(nav) }
    if (anonymous) {
      if (nav.data?.isLogin === true || !nav.data?.wbi_img) return { error: 'bot_auth' }
    } else {
      if (nav.data?.isLogin === false) return { error: 'bot_auth' }
      if (nav.data?.isLogin !== true || !((typeof nav.data.mid === 'string' && /^[1-9][0-9]{0,23}$/.test(nav.data.mid))
          || (Number.isSafeInteger(nav.data.mid) && nav.data.mid > 0))) return { error: 'tool_unavailable' }
      if (String(nav.data.mid) !== uid) return { error: 'bot_mismatch' }
      if (loginOnly) return { status: 'verified' }
    }
    const signed = signWbi({ search_type: 'video', keyword: query, page }, nav.data.wbi_img)
    destination = new URL(api + '/x/web-interface/wbi/search/type?' + signed).href
    const reply = await apiGet(destination, headers, { noCache: true })
    if (reply?.code !== 0) return { error: classify(reply) }
    const rows = reply.data?.result ?? reply.data?.results
    if (rows == null && reply.data?.numResults === 0) return { rows: [] }
    if (!Array.isArray(rows)) return { error: 'tool_unavailable' }
    return { rows: rows.slice(0, 30).filter(row => row?.type === 'video').map(row => ({
      type: row.type, bvid: row.bvid, title: String(row.title ?? '').slice(0, 500),
      author: String(row.author ?? '').slice(0, 160), duration: row.duration,
      views: Number.isSafeInteger(row.play) && row.play >= 0 ? row.play : null,
    })) }
  } catch {
    return { error: 'tool_unavailable' }
  }
}

const result = await search()
if (loginOnly) process.stdout.write(result.status ?? result.error ?? 'tool_unavailable')
else send(result)
