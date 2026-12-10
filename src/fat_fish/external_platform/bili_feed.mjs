// Run the pinned BiliWhale selector with FFA-owned preferences and a read-only HTTP boundary.
import fs from 'node:fs'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, profile, uid, topic] = process.argv
const scratch = process.env.USERPROFILE
if (![tools, profile, scratch].every(value => value && path.isAbsolute(value)) || profile === scratch ||
    !/^[1-9][0-9]{0,23}$/.test(uid ?? '') || !topic?.trim() || Buffer.byteLength(topic) > 240) process.exit(2)

const { createTrafficGuard } = await import(pathToFileURL(path.join(tools, 'lib', 'traffic.mjs')).href)
const platform = 'https://api.bilibili.com'
const send = globalThis.fetch.bind(globalThis)
const guarded = createTrafficGuard({ directory: path.join(profile, '.bili-ai'), transport: send })
const virtualCredentials = path.join(scratch, '.bili-ai', 'credentials.json')
const readFile = fs.readFileSync.bind(fs)
fs.readFileSync = (name, ...options) => readFile(name === virtualCredentials
  ? path.join(profile, '.bili-ai', 'credentials.json') : name, ...options)

const rows = new Map()
let verified = false
let searches = 0
let returned = false
const clean = value => String(value ?? '').replace(/[\u0000-\u001f\u007f]/g, ' ').slice(0, 500)
globalThis.fetch = async (target, options = {}) => {
  const url = new URL(target)
  if (url.origin !== platform || url.username || url.password || url.hash ||
      String(options.method ?? 'GET').toUpperCase() !== 'GET') throw new Error('Feed endpoint denied')
  const navigation = url.pathname === '/x/web-interface/nav' && !url.search
  const search = url.pathname === '/x/web-interface/wbi/search/type' &&
    url.searchParams.get('search_type') === 'video' && url.searchParams.get('page') === '1'
  if (!(navigation && !verified) && !(search && verified && searches++ === 0)) throw new Error('Feed request denied')
  const response = await guarded.fetch(url.href, { ...options, redirect: 'error' })
  if (!response.ok) throw new Error('Feed endpoint unavailable')
  const data = await response.clone().json()
  if (data.code !== 0) throw new Error('Feed endpoint refused the request')
  if (navigation) {
    if (data.data?.isLogin !== true || String(data.data.mid) !== uid) throw new Error('Bot authentication failed')
    verified = true
    return response
  }
  if (!Array.isArray(data.data?.result) && data.data?.numResults !== 0) throw new Error('Invalid candidate response')
  data.data.result = (data.data.result ?? []).slice(0, 30)
    .filter(row => row?.type === 'video' && String(row.mid) !== uid && /^BV[0-9A-Za-z]{10}$/.test(row.bvid ?? ''))
    .map(row => {
      const metadata = { type: 'video', bvid: row.bvid, title: clean(row.title),
        author: clean(row.author), duration: clean(row.duration),
        views: Number.isSafeInteger(row.play) && row.play >= 0 ? row.play : null }
      rows.set(row.bvid, metadata)
      return { ...metadata, play: Number(row.play) || 0, danmaku: Number(row.danmaku) || 0 }
    })
  returned = true
  return new Response(JSON.stringify(data), { status: response.status })
}

const chosen = new Map()
console.log = value => {
  const match = /^\s+\d{1,2}\. (BV[0-9A-Za-z]{10})\s+\d+s\s+弹幕/.exec(String(value))
  if (match && rows.has(match[1])) chosen.set(match[1], rows.get(match[1]))
}
console.error = () => {}
const feed = path.join(tools, 'commands', 'feed.mjs')
process.argv = [process.execPath, feed, '--source', 'search', '--n', '6', '--per', '3', '--pool', '20']
await import(pathToFileURL(feed).href)
if (!verified || !returned) process.exit(3)
process.stdout.write(JSON.stringify({ page: 1, rows: [...chosen.values()].slice(0, 6) }))
