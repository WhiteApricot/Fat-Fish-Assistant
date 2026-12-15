// Read one track a public viewer can obtain from the fixed BiliWhale client.
import path from 'node:path'
import { videoAccess, checkedView, verifyPublicPart } from './bili_video_access.mjs'
import { pathToFileURL } from 'node:url'

const [, , tools, bvid, cid, mode, durationValue] = process.argv
const extended = mode === '--extended'
const duration = Number(durationValue)
if (!path.isAbsolute(tools) || !/^BV[A-Za-z0-9]{10}$/.test(bvid) ||
    !/^[1-9][0-9]{0,23}$/.test(cid) || (mode !== undefined && mode !== '--catalog' && !extended) ||
    (extended && (!Number.isFinite(duration) || duration <= 0 || duration > 1_000_000))) process.exit(2)
const catalog = mode === '--catalog'
const showCatalog = status => {
  process.stdout.write(JSON.stringify({ status }))
}
const blockedCode = code => [-412, -352, -799, -509, -10403, -403, -105, 12015].includes(code)

const base = 'https://api.bilibili.com'
const navUrl = base + '/x/web-interface/nav'
let playerUrl, trackUrl, restricted = false
let access
try { access = await videoAccess(tools) } catch { process.exit(4) }
const fetch = globalThis.fetch
globalThis.fetch = async (address, options = {}) => {
  const url = new URL(address)
  const headers = new Headers(options.headers)
  if ((![navUrl, playerUrl, trackUrl].includes(url.href) && !(access && checkedView(url, bvid))) ||
      (options.method ?? 'GET').toUpperCase() !== 'GET' ||
      headers.has('cookie') || headers.has('authorization') || headers.has('proxy-authorization')) {
    throw new Error('Anonymous subtitle scope changed')
  }
  if (access) options = access.request(url, options)
  const response = await fetch(url.href, { ...options, redirect: 'error', credentials: 'omit' })
  if ([401, 403, 412, 429].includes(response.status)) restricted = true
  return response
}

try {
  const lib = name => pathToFileURL(path.join(tools, 'lib', name)).href
  const { apiGet, signWbi } = await import(lib('bili-api.mjs'))
  const { guardedFetch } = await import(lib('traffic.mjs'))
  let keys = access?.wbi
  if (access) {
    await verifyPublicPart(apiGet, bvid, cid)
  } else {
    const nav = await apiGet(navUrl, {}, { noCache: true })
    if (restricted || blockedCode(nav?.code) || nav?.data?.isLogin === true) process.exit(4)
    if (![0, -101].includes(nav.code) || nav.data?.isLogin !== false) process.exit(3)
    keys = nav.data.wbi_img
  }
  if (!keys) process.exit(3)
  playerUrl = base + '/x/player/wbi/v2?' + signWbi({ bvid, cid }, keys)
  const player = await apiGet(playerUrl, {}, { noCache: true })
  const tracks = player.data?.subtitle?.subtitles
  if (restricted || blockedCode(player?.code) || player?.code === -101) process.exit(4)
  if (player.code !== 0 || !Array.isArray(tracks)) process.exit(3)
  if (catalog && tracks.length === 0) showCatalog('empty')
  else await readTrack(tracks, guardedFetch)
} catch {
  process.exitCode = restricted ? 4 : 3
}

async function readTrack(tracks, guardedFetch) {
  const languages = ['zh-CN', 'zh-Hans', 'zh', 'ai-zh', 'en', 'en-US', 'ai-en']
  const usable = []
  for (const row of tracks.slice(0, 128)) {
    if (typeof row?.subtitle_url !== 'string' || !/^[A-Za-z0-9-]{1,24}$/.test(row.lan ?? '')) continue
    let url
    try { url = new URL(row.subtitle_url, 'https://www.bilibili.com') } catch { continue }
    if (url.protocol !== 'https:' || url.username || url.password || url.port || url.hash ||
        !url.hostname.endsWith('.hdslb.com')) continue
    const priority = languages.indexOf(row.lan)
    usable.push({ language: row.lan, url, priority: priority < 0 ? languages.length : priority })
  }
  usable.sort((left, right) => left.priority - right.priority)
  if (!usable.length) process.exit(extended && !tracks.length ? 5 : 3)
  if (catalog) {
    showCatalog('listed')
    return
  }
  let best, overBudget = false
  for (const track of usable.slice(0, extended ? 3 : 1)) {
    let body
    try { body = await download(track.url, guardedFetch) } catch (error) {
      if (restricted || error?.code === 'BILI_TRAFFIC_PAUSED') process.exit(4)
      continue
    }
    if (body === 'over_budget') {
      overBudget = true
      continue
    }
    if (!body?.length) continue
    const span = body.at(-1).to - body[0].from
    if (!best || span > best.span) best = { language: track.language, body, span }
    if (!extended || (span >= duration * .7 && body[0].from <= duration * .2)) break
  }
  if (!best) process.exit(extended ? (overBudget ? 7 : 6) : 3)
  process.stdout.write(JSON.stringify({ ...access?.proof, bvid, cid, language: best.language,
    body: best.body.map(row => ({ from: row.from, to: row.to, content: row.content })) }))
}

async function download(url, guardedFetch) {
  trackUrl = url.href
  const response = await guardedFetch(trackUrl, { redirect: 'error', headers: {
    referer: 'https://www.bilibili.com/video/' + bvid + '/',
  } })
  if (restricted || [401, 403, 412, 429].includes(response.status)) process.exit(4)
  if (!response.ok || !response.body) return null
  const reader = response.body.getReader()
  const chunks = []
  let size = 0
  while (true) {
    const { value, done } = await reader.read()
    if (done) break
    size += value.byteLength
    if (size > (extended ? 2_000_000 : 128_000)) {
      await reader.cancel()
      return 'over_budget'
    }
    chunks.push(Buffer.from(value))
  }
  const data = JSON.parse(Buffer.concat(chunks, size).toString('utf8'))
  if (!Array.isArray(data.body)) return null
  if (data.body.length > (extended ? 6000 : 400)) return 'over_budget'
  let previous = -1
  for (const row of data.body) {
    if (!row || !Number.isFinite(row.from) || !Number.isFinite(row.to) || row.from < previous ||
        row.from < 0 || row.to < row.from || row.to > 1_000_000 || typeof row.content !== 'string') return null
    previous = row.from
  }
  return data.body
}
