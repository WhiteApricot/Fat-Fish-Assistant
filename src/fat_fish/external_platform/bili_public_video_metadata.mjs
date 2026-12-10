// Fetch canonical public video metadata through the fixed traffic policy.
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, bvid] = process.argv
if (!path.isAbsolute(tools) || !/^BV[A-Za-z0-9]{10}$/.test(bvid ?? '')) process.exit(2)

const route = new URL('https://api.bilibili.com/x/web-interface/view')
route.searchParams.set('bvid', bvid)
const fetch = globalThis.fetch
let restricted = false
globalThis.fetch = async (address, options = {}) => {
  const request = new URL(address)
  const headers = new Headers(options.headers)
  const query = request.searchParams
  const nav = request.pathname === '/x/web-interface/nav' && !request.search
  const exactVideo = request.pathname === '/x/web-interface/wbi/view' && query.size === 3 &&
    query.get('bvid') === bvid && /^\d{1,14}$/.test(query.get('wts') ?? '') &&
    /^[a-f0-9]{32}$/.test(query.get('w_rid') ?? '')
  if (request.origin !== route.origin || request.username || request.password || request.hash ||
      (!nav && !exactVideo) || (options.method ?? 'GET').toUpperCase() !== 'GET' ||
      headers.has('cookie') || headers.has('authorization')) throw new Error('Public video scope changed')
  const response = await fetch(address, { ...options, redirect: 'error' })
  if ([401, 403, 412, 429].includes(response.status)) restricted = true
  return response
}

try {
  const lib = pathToFileURL(path.join(tools, 'lib', 'bili-api.mjs'))
  const { apiGet } = await import(lib.href)
  const response = await apiGet(route.href, {}, { noCache: true })
  if (restricted || [-412, -352, -799, -509, -10403, -101, -403, -105, 12015].includes(response?.code))
    process.exit(4)
  const video = response?.data
  if (response?.code !== 0 || video?.bvid !== bvid || !Array.isArray(video.pages)) process.exit(3)
  // Keep the platform response inside this process and omit media links entirely.
  const { title, owner, pubdate, aid, duration, pages, desc, stat } = video
  process.stdout.write(JSON.stringify({ code: 0, data: {
    bvid, title: typeof title === 'string' ? title.slice(0, 400) : null,
    owner: { name: typeof owner?.name === 'string' ? owner.name.slice(0, 400) : null, mid: owner?.mid },
    pubdate, aid, duration, part_count: pages.length,
    views: Number.isSafeInteger(stat?.view) && stat.view >= 0 ? stat.view : null,
    pages: pages.slice(0, 100).map(row => ({
      page: row?.page, cid: row?.cid, duration: row?.duration,
      part: typeof row?.part === 'string' ? row.part.slice(0, 240) : null,
    })),
    desc: typeof desc === 'string' ? desc.slice(0, 5000) : '',
  } }))
} catch {
  process.exitCode = 3
}
