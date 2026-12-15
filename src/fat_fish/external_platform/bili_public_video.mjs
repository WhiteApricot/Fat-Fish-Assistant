// Acquire only a publicly playable, bounded progressive video for bounded media extraction.
import { createWriteStream } from 'node:fs'
import path from 'node:path'
import { videoAccess, publicVideo } from './bili_video_access.mjs'
import { Readable } from 'node:stream'
import { pipeline } from 'node:stream/promises'
import { pathToFileURL } from 'node:url'
import { safeMediaURL, mediaStream } from './bili_media_download.mjs'

const [, , tools, bvid, cid, seconds, directory] = process.argv
const duration = Number(seconds)
const maxBytes = 12 * 1024 * 1024
const ref = 'https://www.bilibili.com/video/' + bvid
if (!path.isAbsolute(tools ?? '') || !path.isAbsolute(directory ?? '') || !/^BV[A-Za-z0-9]{10}$/.test(bvid ?? '') ||
    !/^[1-9][0-9]{0,23}$/.test(cid ?? '') || !Number.isSafeInteger(duration) || duration < 1 || duration > 90)
  process.exit(2)

class PublicMediaError extends Error {}
const stop = reason => { throw new PublicMediaError(reason) }
const restricted = code => [-412, -352, -799, -509, -10403, -101, -403, 401, 403, 412, 429].includes(code)
const redirected = status => [301, 302, 303, 307, 308].includes(status)
const safeBackup = value => {
  try { return safeMediaURL(value) } catch { return null }
}

function signedObject(value) {
  if (typeof value !== 'string' || value.length > 8192) return null
  // Accept only absolute URLs with an unambiguous, concrete MP4 path and no port,
  // user information or fragment. Do not normalize a different signature into a match.
  const match = /^https:\/\/[a-z0-9.-]+(\/(?:[a-z0-9_-]+\/)*[a-z0-9_-]+(?:\.[a-z0-9_-]+)*\.mp4)(\?[\x21-\x22\x24-\x7e]+)$/i.exec(value)
  const href = match?.[0] === value && safeBackup(value)
  if (!href) return null
  const url = new URL(href)
  return url.pathname === match[1] && url.search === match[2] ? url : null
}

function signedMirror(primary, location) {
  const source = signedObject(primary)
  const mirror = signedObject(location)
  if (!source || !mirror || source.hostname === mirror.hostname ||
      source.pathname !== mirror.pathname || source.search !== mirror.search) return null
  return mirror.href
}

function redirectDiagnostic(response, requestedURL, location, backup, officialBackup, followed) {
  let target
  try { if (location) target = new URL(location) } catch { /* relative or invalid */ }
  const requested = new URL(requestedURL)
  const shape = location === null ? 'missing' : target ? 'absolute'
    : location.startsWith('//') ? 'network_relative'
      : location && !/^[a-z][a-z0-9+.-]*:/i.test(location) ? 'relative' : 'invalid'
  return {
    status: response.status,
    location: shape,
    https: target?.protocol === 'https:',
    safe_cdn: Boolean(backup),
    official_backup: officialBackup,
    same_path: target?.pathname === requested.pathname,
    same_query: target?.search === requested.search,
    exact_response: response.url === requestedURL && !response.redirected,
    followed,
  }
}

let access
try { access = await videoAccess(tools) } catch { process.exit(4) }
let phase = 'tool_unavailable'
const redirects = []

try {
  const load = relative => import(pathToFileURL(path.join(tools, relative)).href)
  const [{ apiGet }, { createTrafficGuard }] = await Promise.all([load('lib/bili-api.mjs'), load('lib/traffic.mjs')])
  const fetch = globalThis.fetch
  let platformBlocked = false
  globalThis.fetch = async (address, options = {}) => {
    const url = new URL(address)
    const headers = new Headers(options.headers)
    if (url.origin !== 'https://api.bilibili.com' ||
        (options.method ?? 'GET').toUpperCase() !== 'GET' || headers.has('cookie') || headers.has('authorization'))
      stop('unsafe_source')
    if (access) {
      if (!['/x/web-interface/nav', '/x/web-interface/wbi/view', '/x/player/playurl', '/x/player/wbi/playurl'].includes(url.pathname))
        stop('unsafe_source')
      options = access.request(url, options)
    }
    const response = await fetch(address, { ...options, redirect: 'error' })
    if (restricted(response.status)) platformBlocked = true
    return response
  }
  const api = 'https://api.bilibili.com'
  const headers = { referer: ref, 'user-agent': 'Mozilla/5.0 FFA media' }
  phase = 'metadata_unavailable'
  const view = await apiGet(api + '/x/web-interface/view?bvid=' + bvid, headers, { noCache: true })
  if (platformBlocked || restricted(view.code)) stop('platform_restricted')
  if (view.code !== 0) stop(phase)
  const source = view.data
  if (access && !publicVideo(source)) stop('platform_restricted')
  if (source?.bvid !== bvid || String(source.cid) !== cid ||
      source.duration !== duration || !Array.isArray(source.pages) || source.pages.length !== 1 ||
      String(source.pages[0]?.cid) !== cid) stop('source_changed')

  phase = 'playback_unavailable'
  const query = new URLSearchParams({ bvid, cid, qn: '32', fnval: '1', platform: 'html5' })
  const play = await apiGet(api + '/x/player/playurl?' + query, headers, { noCache: true })
  if (platformBlocked || restricted(play.code)) stop('platform_restricted')
  if (play.code !== 0) stop(phase)
  if (play.data?.is_preview) stop('preview_only')
  const entries = play.data?.durl
  const item = Array.isArray(entries) && entries.length === 1 ? entries[0] : null
  if (!item || !Number.isSafeInteger(item.size) || item.size < 8) stop('progressive_unavailable')
  if (item.size > maxBytes) stop('over_budget')
  phase = 'unsafe_source'
  const endpoint = safeMediaURL(item.url)
  if (!endpoint) stop(phase)

  const backups = new Set((Array.isArray(item.backup_url) ? item.backup_url.slice(0, 8) : [])
    .map(safeBackup).filter(url => url && url !== endpoint))
  let requestedCDN = endpoint
  // BiliWhale only charges bilibili.com routes. The canonical video route is
  // the ledger key; the transport can contact only the exact selected CDN.
  const guard = createTrafficGuard({
    directory: path.join(process.env.USERPROFILE || process.env.HOME || '', '.bili-ai'),
    transport: (address, options = {}) => {
      const supplied = new Headers(options.headers)
      if (address !== ref || (options.method ?? 'GET').toUpperCase() !== 'GET' ||
          supplied.has('cookie') || supplied.has('authorization')) stop('unsafe_source')
      return fetch(requestedCDN, { ...options, redirect: 'manual' })
    },
  })
  // A download owns its response body. The signal also keeps the shared guard
  // from cloning streaming GETs, so cancelling a redirect body cannot wait on a tee.
  const signal = AbortSignal.timeout(20_000)
  const download = () => guard.fetch(ref, { headers: { ...headers, range: 'bytes=0-' }, signal })
  phase = 'download_unavailable'
  let response = await download()
  if (redirected(response.status)) {
    const location = response.headers.get('location')
    const backup = safeBackup(location)
    const mirror = response.url === endpoint && !response.redirected ? signedMirror(item.url, location) : null
    await response.body?.cancel()
    const officialBackup = backups.has(backup)
    const followed = officialBackup || Boolean(mirror)
    redirects.push(redirectDiagnostic(response, requestedCDN, location, backup, officialBackup, followed))
    if (!followed) stop('media_redirect')
    requestedCDN = officialBackup ? backup : mirror
    response = await download()
  }
  if (restricted(response.status)) stop('platform_restricted')
  if (response.status >= 300 && response.status < 400) {
    const location = response.headers.get('location')
    const backup = safeBackup(location)
    redirects.push(redirectDiagnostic(response, requestedCDN, location, backup, backups.has(backup), false))
    stop('media_redirect')
  }
  if (response.status !== 200 && response.status !== 206) stop(phase)
  phase = 'invalid_media'
  const bounded = mediaStream(response, item.size, maxBytes)
  await pipeline(Readable.fromWeb(bounded.body), createWriteStream(path.join(directory, 'public.mp4'), {
    flags: 'wx', mode: 0o600,
  }))
  console.log(JSON.stringify({ bvid, cid, duration, bytes: item.size }))
} catch (error) {
  const reason = error instanceof PublicMediaError ? error.message
    : error?.code === 'BILI_TRAFFIC_PAUSED' ? 'platform_restricted'
      : error?.name === 'TimeoutError' ? 'download_timeout' : phase
  console.log(JSON.stringify(reason === 'media_redirect' ? { error: reason, redirects } : { error: reason }))
  process.exitCode = 3
}
