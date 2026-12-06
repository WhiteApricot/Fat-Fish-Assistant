// Retrieve one exact subtitle track using the pinned API and traffic helpers.
import path from 'node:path'
import fs from 'node:fs/promises'
import { pathToFileURL } from 'node:url'

const [, , tools, bvid, cid, language, uid] = process.argv
if (!path.isAbsolute(tools) || !/^BV[A-Za-z0-9]{10}$/.test(bvid) || !/^\d{1,24}$/.test(cid) ||
    !/^[A-Za-z0-9-]{1,24}$/.test(language) || !/^[1-9][0-9]{0,23}$/.test(uid)) process.exit(2)
const lib = name => pathToFileURL(path.join(tools, 'lib', name)).href
const { apiGet, signWbi } = await import(lib('bili-api.mjs'))
const { guardedFetch } = await import(lib('traffic.mjs'))
const cred = JSON.parse(await fs.readFile(path.join(process.env.USERPROFILE, '.bili-ai', 'credentials.json'), 'utf8'))
const headers = { cookie: `SESSDATA=${cred.sessdata}; bili_jct=${cred.bili_jct}; buvid3=${cred.buvid3}` }
const base = 'https://api.bilibili.com'
const nav = await apiGet(base + '/x/web-interface/nav', headers, { noCache: true })
if (nav.code !== 0 || nav.data?.isLogin !== true || String(nav.data?.mid) !== uid) process.exit(3)
const query = signWbi({ bvid, cid }, nav.data.wbi_img)
const player = await apiGet(base + '/x/player/wbi/v2?' + query, headers)
const tracks = player.data?.subtitle?.subtitles
if (player.code !== 0 || !Array.isArray(tracks)) process.exit(3)
const selected = tracks.find(track => track.lan === language)
if (!selected) {
  process.stdout.write(JSON.stringify({ status: 'track_unavailable', cid, language }))
  process.exit(0)
}
const url = new URL(selected.subtitle_url, 'https://www.bilibili.com/')
if (url.protocol !== 'https:' || url.username || url.password || url.port ||
    !['.hdslb.com', '.bilibili.com'].some(suffix => url.hostname.endsWith(suffix))) process.exit(3)
const response = await guardedFetch(url.href, { redirect: 'error', headers: {
  referer: 'https://www.bilibili.com/video/' + bvid + '/',
} })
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
process.stdout.write(JSON.stringify({ status: 'sampled', cid, language, body: data.body }))
