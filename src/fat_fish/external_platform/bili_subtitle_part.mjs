// Retrieve one exact subtitle track using the pinned API and traffic helpers.
import { writeSync } from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, bvid, cid, language, uid, ...bounds] = process.argv
const languageCode = /^[A-Za-z0-9-]{1,24}$/
if (!path.isAbsolute(tools) || !/^BV[A-Za-z0-9]{10}$/.test(bvid) || !/^[1-9][0-9]{0,23}$/.test(cid) ||
    !languageCode.test(language ?? '') || !/^[1-9][0-9]{0,23}$/.test(uid)) process.exit(2)
const [start, end] = bounds.map(Number)
if (bounds.length && (bounds.length !== 2 || language === 'list' ||
    !bounds.every(value => /^\d{1,7}$/.test(value)) || end > 1_000_000 || end <= start || end - start > 300)) {
  process.exit(2)
}
const window = bounds.length ? { start_seconds: start, end_seconds: end } : null
const lib = name => pathToFileURL(path.join(tools, 'lib', name)).href
const { apiGet, signWbi } = await import(lib('bili-api.mjs'))
const { guardedFetch } = await import(lib('traffic.mjs'))
const { loadCred } = await import(lib('cred.mjs'))
let cred
try {
  cred = loadCred()
} catch {
  fail('bot_auth')
}
if (!cred.sessdata || Object.values(cred).some(value => /[;\r\n]/.test(value))) fail('bot_auth')
const headers = { cookie: `SESSDATA=${cred.sessdata}; bili_jct=${cred.bili_jct}; buvid3=${cred.buvid3}` }
const base = 'https://api.bilibili.com'
const nav = await apiGet(base + '/x/web-interface/nav', headers, { noCache: true })
checkReply(nav)
if (nav.data?.isLogin === false) fail('bot_auth')
if (nav.data?.isLogin !== true || nav.data.mid == null) process.exit(3)
if (String(nav.data.mid) !== uid) fail('bot_mismatch')
const query = signWbi({ bvid, cid }, nav.data.wbi_img)
const player = await apiGet(base + '/x/player/wbi/v2?' + query, headers)
checkReply(player)
const tracks = player.data?.subtitle?.subtitles
if (!Array.isArray(tracks) ||
    (player.data.cid != null && String(player.data.cid) !== cid) ||
    (player.data.bvid != null && player.data.bvid !== bvid)) process.exit(3)

function fail(error) {
  writeSync(1, JSON.stringify({ error }))
  process.exit(0)
}

function checkReply(reply) {
  if (reply?.code === -101) fail('bot_auth')
  if ([-412, -352, -799, -509, -10403].includes(reply?.code)) fail('rate_limited')
  if (reply?.code !== 0) process.exit(3)
}
function trackUrl(value) {
  if (typeof value !== 'string' || !value.trim()) return null
  try {
    const url = new URL(value, 'https://www.bilibili.com/')
    if (url.protocol === 'https:' && !url.username && !url.password && !url.port && !url.hash &&
        ['.hdslb.com', '.bilibili.com'].some(suffix => url.hostname.endsWith(suffix))) return url
  } catch {}
  return null
}
const usable = tracks.slice(0, 128).filter(track => typeof track?.lan === 'string' && languageCode.test(track.lan))
  .map(track => ({ lan: track.lan, url: trackUrl(track.subtitle_url) })).filter(track => track.url)
const languages = [...new Set(usable.map(track => track.lan))]
const preferences = ['zh-CN', 'zh-Hans', 'zh', 'ai-zh', 'en', 'en-US', 'ai-en']
const selected = language === 'auto'
  ? preferences.map(code => usable.find(track => track.lan === code)).find(Boolean) ?? usable[0]
  : usable.find(track => track.lan === language)
const available = languages.slice(0, 24)
if (selected && !available.includes(selected.lan)) available[23] = selected.lan
const identity = { bvid, cid, language, window, available_languages: available,
  selected_language: selected?.lan ?? null, track_list_truncated: tracks.length > 128 || languages.length > 24 }
function send(result) {
  process.stdout.write(JSON.stringify({ ...identity, ...result }))
}
if (language === 'list' || !selected) {
  send({ status: language === 'list' ? 'tracks_listed' : 'track_unavailable' })
} else {
  await readTrack(selected.url)
}

async function readTrack(url) {
  const response = await guardedFetch(url.href, { redirect: 'error', headers: {
    referer: 'https://www.bilibili.com/video/' + bvid + '/',
  } }).catch(error => {
    if (error?.code === 'BILI_TRAFFIC_PAUSED') fail('rate_limited')
    throw error
  })
  if ([412, 429].includes(response.status)) fail('rate_limited')
  if (!response.ok || !response.body) process.exit(3)
  const reader = response.body.getReader()
  let size = 0
  const chunks = []
  while (true) {
    const { value, done } = await reader.read()
    if (done) break
    size += value.byteLength
    if (size > 2000000) {
      await reader.cancel()
      process.exit(3)
    }
    chunks.push(Buffer.from(value))
  }
  const data = JSON.parse(Buffer.concat(chunks, size).toString('utf8'))
  if (!Array.isArray(data.body)) process.exit(3)
  const valid = row => row && typeof row.from === 'number' && typeof row.to === 'number' &&
    0 <= row.from && row.from <= row.to && row.to <= 1_000_000 && typeof row.content === 'string'
  if (!data.body.every(valid)) process.exit(3)
  const matching = window ? data.body.filter(row => start <= row.from && row.to <= end) : data.body
  const body = matching.map(row => ({ from: row.from, to: row.to, content: row.content }))
  send({ status: window && !body.length ? 'empty_window' : 'sampled', body })
}
