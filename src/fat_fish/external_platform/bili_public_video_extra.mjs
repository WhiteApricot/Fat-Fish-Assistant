// One bounded public media read through fixed BiliWhale guardedFetch.
import path from 'node:path'
import { videoAccess, publicVideo, verifyPublicPart } from './bili_video_access.mjs'
import { pathToFileURL } from 'node:url'

const [, , tools, bvid, kind, cid] = process.argv
if (!path.isAbsolute(tools) || !/^BV[A-Za-z0-9]{10}$/.test(bvid ?? '') ||
    !(['cover', 'tags'].includes(kind) ? cid === undefined : kind === 'danmaku' && /^[1-9][0-9]{0,23}$/.test(cid ?? ''))) {
  process.exit(2)
}
const moduleUrl = name => pathToFileURL(path.join(tools, 'lib', name)).href
const api = 'https://api.bilibili.com'
const navUrl = api + '/x/web-interface/nav'
let asset = kind === 'danmaku' ? 'https://comment.bilibili.com/' + cid + '.xml' : null
if (kind === 'tags') asset = api + '/x/tag/archive/tags?bvid=' + bvid
let access
try { access = await videoAccess(tools) } catch { process.exit(4) }
const transport = globalThis.fetch
globalThis.fetch = (address, options = {}) => {
  const url = new URL(address)
  const headers = new Headers(options.headers)
  const query = url.searchParams
  const view = url.origin === api && url.pathname === '/x/web-interface/wbi/view' &&
    query.size === 3 && query.get('bvid') === bvid && /^\d{1,14}$/.test(query.get('wts') ?? '') &&
    /^[a-f0-9]{32}$/.test(query.get('w_rid') ?? '')
  if ((url.href !== asset && !((access || kind === 'cover') && (url.href === navUrl || view))) ||
      url.username || url.password || url.hash || (options.method ?? 'GET').toUpperCase() !== 'GET' ||
      headers.has('cookie') || headers.has('authorization') || headers.has('proxy-authorization')) {
    throw new Error('Public video evidence scope changed')
  }
  if (access) options = access.request(url, options)
  return transport(address, { ...options, redirect: 'error', credentials: 'omit' })
}

async function bounded(response, limit) {
  if (!response.ok || !response.body) return null
  const reader = response.body.getReader()
  const chunks = []
  let size = 0
  while (true) {
    const { value, done } = await reader.read()
    if (done) return Buffer.concat(chunks, size)
    size += value.byteLength
    if (size > limit) {
      await reader.cancel()
      return null
    }
    chunks.push(Buffer.from(value))
  }
}

async function extra() {
  const { guardedFetch } = await import(moduleUrl('traffic.mjs'))
  if (access && kind !== 'cover') {
    const { apiGet } = await import(moduleUrl('bili-api.mjs'))
    await verifyPublicPart(apiGet, bvid, cid)
  }
  if (kind === 'cover') {
    const { apiGet } = await import(moduleUrl('bili-api.mjs'))
    const metadata = await apiGet(api + '/x/web-interface/view?bvid=' + bvid, {}, { noCache: true })
    if (access && !publicVideo(metadata?.data)) process.exit(5)
    if (metadata?.code !== 0 || metadata.data?.bvid !== bvid || typeof metadata.data.pic !== 'string') return null
    const url = new URL(metadata.data.pic, 'https://www.bilibili.com')
    if (!['http:', 'https:'].includes(url.protocol) || !/^i[012]\.hdslb\.com$/.test(url.hostname) ||
        url.username || url.password || url.port || url.search || url.hash ||
        !/^\/bfs\/archive\/[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)$/i.test(url.pathname)) return null
    // Older Bilibili metadata may publish an HTTP URL. Fetch only the same CDN origin over TLS.
    url.protocol = 'https:'
    asset = url.href
  }
  const response = await guardedFetch(asset, { headers: {
    referer: 'https://www.bilibili.com/video/' + bvid + '/',
  } })
  if ([401, 403, 412, 429].includes(response.status)) process.exit(5)
  if (kind === 'cover') {
    if (!/^image\/(?:jpeg|png|webp)(?:;|$)/i.test(response.headers.get('content-type') ?? '')) return null
    const data = await bounded(response, 256 * 1024)
    return data ? { base64_image: data.toString('base64') } : null
  }
  if (kind === 'tags') {
    const data = await bounded(response, 32 * 1024)
    if (!data) return null
    const value = JSON.parse(data.toString('utf8'))
    if (value.code !== 0 || !Array.isArray(value.data)) return null
    const tags = value.data.slice(0, 20).map(tag => tag?.tag_name)
      .filter(name => typeof name === 'string').map(name => name.slice(0, 80))
    return { tags }
  }
  const data = await bounded(response, 512 * 1024)
  return data ? { cid, xml: data.toString('utf8') } : null
}

try {
  const result = await extra()
  if (!result) process.exit(3)
  process.stdout.write(JSON.stringify({ bvid, kind, ...result }))
} catch {
  process.exitCode = 3
}
