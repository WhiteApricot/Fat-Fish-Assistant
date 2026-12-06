// Admit one bounded video and reuse the fixed sample-sheet extractor.
import { readdir, stat } from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, bvid, cid, seconds, directory] = process.argv
const duration = Number(seconds)
if (!path.isAbsolute(tools) || !path.isAbsolute(directory) || !/^BV[A-Za-z0-9]{10}$/.test(bvid ?? '') ||
    !/^[1-9][0-9]{0,23}$/.test(cid ?? '') || !Number.isSafeInteger(duration) || duration < 1 || duration > 90) {
  process.exit(2)
}

const apiOrigin = 'https://api.bilibili.com'
const maxBytes = 12 * 1024 * 1024
const load = module => import(pathToFileURL(path.join(tools, module)).href)
const { loadCred } = await load('lib/cred.mjs')
const { guardedFetch } = await load('lib/traffic.mjs')
const { apiGet } = await load('lib/bili-api.mjs')
const cred = loadCred()
const uid = process.env.FFA_BILI_MEDIA_BOT
const ffmpeg = process.env.FFMPEG
if (!/^[1-9][0-9]{0,23}$/.test(uid ?? '') || !path.isAbsolute(ffmpeg ?? '') ||
    ['sessdata', 'bili_jct', 'buvid3'].some(k => typeof cred[k] !== 'string' || !cred[k] || /[;\r\n]/.test(cred[k]))) {
  process.exit(3)
}
const cookie = `SESSDATA=${cred.sessdata}; bili_jct=${cred.bili_jct}; buvid3=${cred.buvid3}`
const headers = { cookie, referer: 'https://www.bilibili.com/' }
const realFetch = globalThis.fetch
let verified = false
let media = null
let bytes = 0
let downloadStarted = false

function safeMediaURL(value) {
  if (typeof value !== 'string') return null
  const url = new URL(value)
  if (url.protocol !== 'https:' || url.username || url.password || url.port || url.hash ||
      !['.bilivideo.com', '.bilivideo.cn'].some(domain => url.hostname.endsWith(domain))) return null
  return url.href
}

function mediaStream(response) {
  const mediaType = response.headers.get('content-type')?.split(';')[0]
  const length = response.headers.get('content-length')
  if (!response.ok || mediaType !== 'video/mp4' || !response.body ||
      (length && (!/^\d+$/.test(length) || Number(length) !== media.size))) {
    throw new Error('Media response is not a bounded MP4')
  }
  if (response.status === 206 && response.headers.get('content-range') !== `bytes 0-${media.size - 1}/${media.size}`) {
    throw new Error('Unexpected partial media response')
  }
  let prefix = Buffer.alloc(0)
  return new Response(response.body.pipeThrough(new TransformStream({
    transform(chunk, sink) {
      bytes += chunk.length
      if (bytes > media.size || bytes > maxBytes) throw new Error('Media byte budget exceeded')
      if (prefix !== null) {
        const accumulated = Buffer.concat([prefix, Buffer.from(chunk)])
        if (accumulated.length < 8) {
          prefix = accumulated
          return
        }
        if (accumulated.toString('ascii', 4, 8) !== 'ftyp') throw new Error('Media container did not match MP4')
        prefix = null
        sink.enqueue(accumulated)
      } else {
        sink.enqueue(chunk)
      }
    },
    flush() {
      if (bytes !== media.size || prefix !== null) throw new Error('Media body length did not match')
    },
  })), { status: response.status, headers: response.headers })
}

async function run() {
  const nav = await (await guardedFetch(apiOrigin + '/x/web-interface/nav', { headers, redirect: 'error' })).json()
  if (nav.code !== 0 || nav.data?.isLogin !== true || String(nav.data.mid) !== uid) {
    throw new Error('Media account mismatch')
  }
  globalThis.fetch = async (address, options = {}) => {
    const url = new URL(address)
    if ((options.method ?? 'GET').toUpperCase() !== 'GET') throw new Error('Unexpected method')
    const requestHeaders = new Headers(options.headers)
    if (url.origin === apiOrigin && requestHeaders.get('cookie') === cookie) {
      if (url.pathname === '/x/web-interface/nav' ||
          (['/x/web-interface/view', '/x/web-interface/wbi/view'].includes(url.pathname) &&
           url.searchParams.get('bvid') === bvid)) return realFetch(address, { ...options, redirect: 'error' })
      if (url.pathname === '/x/player/playurl' && verified && media === null &&
          url.searchParams.get('bvid') === bvid && url.searchParams.get('cid') === cid) {
        const response = await realFetch(address, { ...options, redirect: 'error' })
        const output = await response.clone().json()
        const streams = output.data?.durl
        const candidate = Array.isArray(streams) && streams.length === 1 ? streams[0] : null
        const allowed = candidate && safeMediaURL(candidate.url)
        if (!response.ok || output.code !== 0 || !allowed || !Number.isSafeInteger(candidate.size) ||
            candidate.size < 8 || candidate.size > maxBytes) throw new Error('Unsupported play result')
        media = { address: allowed, size: candidate.size }
        return response
      }
    }
    if (!media || !verified || downloadStarted || url.href !== media.address ||
        requestHeaders.has('cookie') || requestHeaders.has('authorization')) throw new Error('Unexpected media request')
    downloadStarted = true
    return mediaStream(await realFetch(address, { ...options, redirect: 'error' }))
  }

  const native = await apiGet(apiOrigin + '/x/web-interface/view?bvid=' + bvid, headers)
  const video = native.data
  if (native.code !== 0 || video?.bvid !== bvid || String(video.cid) !== cid ||
      video.duration !== duration || !Array.isArray(video.pages) || video.pages.length !== 1 ||
      String(video.pages[0]?.cid) !== cid) throw new Error('Media source changed')
  verified = true
  const command = path.join(tools, 'commands', 'bili-watch.mjs')
  process.argv = [process.execPath, command, bvid, '2x2', directory, '--tile', '320', '--uniform']
  console.log = () => {}
  console.error = () => {}
  await import(pathToFileURL(command).href)
  const files = await readdir(directory)
  const prefix = bvid + '-'
  const sheet = files.find(name => name.startsWith(prefix) && name.endsWith('-2x2.jpg'))
  const file = sheet ? await stat(path.join(directory, sheet)) : null
  if (!file?.isFile() || file.size < 1 || file.size > 2 * 1024 * 1024 || !downloadStarted) {
    throw new Error('Bounded frame sheet unavailable')
  }
  process.stdout.write(JSON.stringify({ bvid, cid, duration, bytes, sheet_bytes: file.size,
    frame_seconds: [0.125, 0.375, 0.625, 0.875].map(ratio => Number((ratio * duration).toFixed(2))) }))
}

try {
  await run()
} catch {
  process.exit(4)
}
