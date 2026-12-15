// Use the pinned BiliWhale API helpers for one page of public video discovery.
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, uid, page, query] = process.argv
const loginOnly = page === 'login-status' && process.argv.length === 5
if (!path.isAbsolute(tools) || !/^[1-9][0-9]{0,23}$/.test(uid ?? '') ||
    (!loginOnly && (!/^[1-3]$/.test(page ?? '') || !query?.trim() || Buffer.byteLength(query) > 240))) process.exit(2)
const { apiGet, signWbi } = await import(pathToFileURL(path.join(tools, 'lib', 'bili-api.mjs')).href)
const { loadCred } = await import(pathToFileURL(path.join(tools, 'lib', 'cred.mjs')).href)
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
  let credentials
  try {
    credentials = loadCred()
  } catch {
    return { error: 'bot_auth' }
  }
  if (!credentials.sessdata || Object.values(credentials).some(value => /[;\r\n]/.test(value))) {
    return { error: 'bot_auth' }
  }
  const headers = { cookie: `SESSDATA=${credentials.sessdata}; bili_jct=${credentials.bili_jct}; buvid3=${credentials.buvid3}`,
    referer: 'https://search.bilibili.com/' }
  const api = 'https://api.bilibili.com'
  try {
    const nav = await apiGet(api + '/x/web-interface/nav', headers, { noCache: true })
    if (nav?.code !== 0) return { error: classify(nav) }
    if (nav.data?.isLogin === false) return { error: 'bot_auth' }
    if (nav.data?.isLogin !== true || nav.data.mid == null) return { error: 'tool_unavailable' }
    if (loginOnly && !((typeof nav.data.mid === 'string' && /^[1-9][0-9]{0,23}$/.test(nav.data.mid))
        || (Number.isSafeInteger(nav.data.mid) && nav.data.mid > 0))) return { error: 'tool_unavailable' }
    if (String(nav.data.mid) !== uid) return { error: 'bot_mismatch' }
    if (loginOnly) return { status: 'verified' }
    const signed = signWbi({ search_type: 'video', keyword: query, page }, nav.data.wbi_img)
    const reply = await apiGet(api + '/x/web-interface/wbi/search/type?' + signed, headers)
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
