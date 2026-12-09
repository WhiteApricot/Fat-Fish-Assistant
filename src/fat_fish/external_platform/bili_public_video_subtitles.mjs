// Read one track an anonymous viewer can obtain from the fixed BiliWhale client.
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, bvid, cid, mode] = process.argv
if (!path.isAbsolute(tools) || !/^BV[A-Za-z0-9]{10}$/.test(bvid) ||
    !/^[1-9][0-9]{0,23}$/.test(cid) || (mode !== undefined && mode !== '--catalog')) process.exit(2)
const catalog = mode === '--catalog'
const showCatalog = status => {
  process.stdout.write(JSON.stringify({ status }))
}
const blockedCode = code => [-412, -352, -799, -509, -10403, -403, -105, 12015].includes(code)

const base = 'https://api.bilibili.com'
const navUrl = base + '/x/web-interface/nav'
let playerUrl, trackUrl, restricted = false
const fetch = globalThis.fetch
globalThis.fetch = async (address, options = {}) => {
  const url = new URL(address)
  const headers = new Headers(options.headers)
  if (![navUrl, playerUrl, trackUrl].includes(url.href) ||
      (options.method ?? 'GET').toUpperCase() !== 'GET' ||
      headers.has('cookie') || headers.has('authorization') || headers.has('proxy-authorization')) {
    throw new Error('Anonymous subtitle scope changed')
  }
  const response = await fetch(url.href, { ...options, redirect: 'error', credentials: 'omit' })
  if ([401, 403, 412, 429].includes(response.status)) restricted = true
  return response
}

try {
  const lib = name => pathToFileURL(path.join(tools, 'lib', name)).href
  const { apiGet, signWbi } = await import(lib('bili-api.mjs'))
  const { guardedFetch } = await import(lib('traffic.mjs'))
  const nav = await apiGet(navUrl, {}, { noCache: true })
  if (restricted || blockedCode(nav?.code) || nav?.data?.isLogin === true) process.exit(4)
  if (![0, -101].includes(nav.code) || nav.data?.isLogin !== false || !nav.data.wbi_img) process.exit(3)
  playerUrl = base + '/x/player/wbi/v2?' + signWbi({ bvid, cid }, nav.data.wbi_img)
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
  const usable = tracks.filter(row => typeof row?.subtitle_url === 'string' &&
    /^[A-Za-z0-9-]{1,24}$/.test(row.lan ?? ''))
  const track = languages.map(lang => usable.find(row => row.lan === lang)).find(Boolean) ?? usable[0]
  if (!track) process.exit(3)

  const url = new URL(track.subtitle_url, 'https://www.bilibili.com')
  if (url.protocol !== 'https:' || url.username || url.password || url.port || url.hash ||
      !url.hostname.endsWith('.hdslb.com')) process.exit(3)
  if (catalog) {
    showCatalog('listed')
    return
  }
  trackUrl = url.href
  const response = await guardedFetch(trackUrl, { redirect: 'error', headers: {
    referer: 'https://www.bilibili.com/video/' + bvid + '/',
  } })
  if (restricted || [401, 403, 412, 429].includes(response.status)) process.exit(4)
  if (!response.ok || !response.body) process.exit(3)
  const reader = response.body.getReader()
  const chunks = []
  let size = 0
  while (true) {
    const { value, done } = await reader.read()
    if (done) break
    size += value.byteLength
    if (size > 128_000) {
      await reader.cancel()
      process.exit(3)
    }
    chunks.push(Buffer.from(value))
  }
  const data = JSON.parse(Buffer.concat(chunks, size).toString('utf8'))
  if (!Array.isArray(data.body) || data.body.length > 400) process.exit(3)
  process.stdout.write(JSON.stringify({ bvid, cid, language: track.lan,
    body: data.body.map(row => ({ from: row?.from, to: row?.to, content: row?.content })) }))
}
