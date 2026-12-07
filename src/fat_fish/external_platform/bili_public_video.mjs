// Acquire only an anonymously playable, bounded progressive video for bounded media extraction.
import { createWriteStream } from 'node:fs'
import path from 'node:path'
import { Readable } from 'node:stream'
import { pipeline } from 'node:stream/promises'
import { pathToFileURL } from 'node:url'
import { safeMediaURL, mediaStream } from './bili_media_download.mjs'

const [, , tools, bvid, cid, seconds, directory] = process.argv
const duration = Number(seconds)
const maxBytes = 12 * 1024 * 1024
const ref = 'https://www.bilibili.com/video/' + bvid
if (!path.isAbsolute(tools) || !path.isAbsolute(directory) || !/^BV[A-Za-z0-9]{10}$/.test(bvid ?? '') ||
    !/^[1-9][0-9]{0,23}$/.test(cid ?? '') || !Number.isSafeInteger(duration) || duration < 1 || duration > 90)
  process.exit(2)

try {
  const load = relative => import(pathToFileURL(path.join(tools, relative)).href)
  const [{ apiGet }, { guardedFetch }] = await Promise.all([load('lib/bili-api.mjs'), load('lib/traffic.mjs')])
  const fetch = globalThis.fetch
  globalThis.fetch = (address, options = {}) => {
    const url = new URL(address)
    const headers = new Headers(options.headers)
    if (url.origin !== 'https://api.bilibili.com' ||
        (options.method ?? 'GET').toUpperCase() !== 'GET' || headers.has('cookie') || headers.has('authorization'))
      throw new Error('Public media request scope changed')
    return fetch(address, { ...options, redirect: 'error' })
  }
  const api = 'https://api.bilibili.com'
  const headers = { referer: ref, 'user-agent': 'Mozilla/5.0 FFA media' }
  const view = await apiGet(api + '/x/web-interface/view?bvid=' + bvid, headers, { noCache: true })
  const source = view.data
  if (view.code !== 0 || source?.bvid !== bvid || String(source.cid) !== cid ||
      source.duration !== duration || !Array.isArray(source.pages) || source.pages.length !== 1 ||
      String(source.pages[0]?.cid) !== cid) throw new Error('Public media target changed')

  const query = new URLSearchParams({ bvid, cid, qn: '32', fnval: '1', platform: 'html5' })
  const play = await apiGet(api + '/x/player/playurl?' + query, headers, { noCache: true })
  const entries = play.data?.durl
  const item = Array.isArray(entries) && entries.length === 1 ? entries[0] : null
  const endpoint = item && safeMediaURL(item.url)
  if (play.code !== 0 || play.data?.is_preview || !item || !endpoint ||
      !Number.isSafeInteger(item.size) || item.size < 8 || item.size > maxBytes)
    throw new Error('Exact progressive public media unavailable')

  globalThis.fetch = (address, options = {}) => {
    const candidate = new URL(address)
    const supplied = new Headers(options.headers)
    if (candidate.href !== endpoint || (options.method ?? 'GET').toUpperCase() !== 'GET' ||
        supplied.has('cookie') || supplied.has('authorization')) throw new Error('Public CDN scope changed')
    return fetch(address, { ...options, redirect: 'error' })
  }
  const response = await guardedFetch(endpoint, { headers: { ...headers, range: 'bytes=0-' } })
  const bounded = mediaStream(response, item.size, maxBytes)
  await pipeline(Readable.fromWeb(bounded.body), createWriteStream(path.join(directory, 'public.mp4'), {
    flags: 'wx', mode: 0o600,
  }))
  console.log(JSON.stringify({ bvid, cid, duration, bytes: item.size }))
} catch {
  process.exitCode = 3
}
