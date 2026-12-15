// Fetch the platform's public candidate list for one canonical video.
import path from 'node:path'
import { discoveryAccess } from './bili_discovery_access.mjs'
import { pathToFileURL } from 'node:url'

const [, , tools, bvid] = process.argv
if (!path.isAbsolute(tools) || !/^BV[A-Za-z0-9]{10}$/.test(bvid ?? '')) process.exit(2)

const cookie = await discoveryAccess(tools)
const endpoint = new URL('https://api.bilibili.com/x/web-interface/archive/related')
endpoint.searchParams.set('bvid', bvid)
const fetch = globalThis.fetch
globalThis.fetch = async (address, options = {}) => {
  const headers = new Headers(options.headers)
  if (new URL(address).href !== endpoint.href || (options.method ?? 'GET').toUpperCase() !== 'GET' ||
      headers.has('cookie') || headers.has('authorization') || headers.has('proxy-authorization')) throw new Error('Related video scope changed')
  if (cookie) headers.set('cookie', cookie)
  const response = await fetch(endpoint.href, { ...options, headers, redirect: 'error', credentials: 'omit' })
  if (!response.ok || !response.body) return response
  let bytes = 0
  const body = response.body.pipeThrough(new TransformStream({
    transform(chunk, controller) {
      bytes += chunk.byteLength
      if (bytes > 1024 * 1024) throw new Error('Related video response too large')
      controller.enqueue(chunk)
    },
  }))
  return new Response(body, { status: response.status, headers: response.headers })
}

try {
  const { guardedFetch } = await import(pathToFileURL(path.join(tools, 'lib', 'traffic.mjs')).href)
  const response = await guardedFetch(endpoint, { headers: { referer: 'https://www.bilibili.com/video/' + bvid } })
  if (!response.ok || !response.body) process.exit(3)
  const document = await response.json()
  if (document.code !== 0 || !Array.isArray(document.data)) process.exit(3)
  const rows = document.data.filter(row => row && row.bvid !== bvid && /^BV[A-Za-z0-9]{10}$/.test(row.bvid ?? ''))
    .slice(0, 30).map(row => {
      const seconds = row.duration
      const duration = Number.isSafeInteger(seconds) && seconds >= 0
        ? Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0') : ''
      return { type: 'video', bvid: row.bvid, title: String(row.title ?? '').slice(0, 400),
        author: String(row.owner?.name ?? '').slice(0, 160), duration }
    })
  process.stdout.write(JSON.stringify({ anchor: bvid, page: 1, rows }))
} catch {
  process.exitCode = 3
}
