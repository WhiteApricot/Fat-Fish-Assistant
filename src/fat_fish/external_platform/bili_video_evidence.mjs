// Surface metadata from the existing fixed-version video read without a second request.
import path from 'node:path'
import fs from 'node:fs/promises'
import { pathToFileURL } from 'node:url'

const [, , tools, bvid] = process.argv
if (!path.isAbsolute(tools) || !/^BV[A-Za-z0-9]{10}$/.test(bvid ?? '')) process.exit(2)
const script = path.join(tools, 'commands', 'video-content.mjs')
const realFetch = globalThis.fetch
const log = []
let characters = 0
let view = null
let tags = null
let danmaku = null
globalThis.fetch = async (url, options) => {
  const request = new URL(url)
  if ((options?.method ?? 'GET').toUpperCase() !== 'GET') throw new Error('Unexpected write')
  const response = await realFetch(url, options)
  if (request.origin === 'https://api.bilibili.com' && request.searchParams.get('bvid') === bvid) {
    if (['/x/web-interface/view', '/x/web-interface/wbi/view'].includes(request.pathname)) view = await response.clone().json()
    if (request.pathname === '/x/tag/archive/tags') tags = await response.clone().json()
  }

  const danmakuPath = request.origin === 'https://comment.bilibili.com' && request.pathname.match(/^\/([1-9][0-9]{0,23})\.xml$/)
  if (danmakuPath && response.ok && response.body) {
    const reader = response.body.getReader()
    const max = 524288
    const chunks = []
    let size = 0
    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      size += value.byteLength
      if (size > max) {
        await reader.cancel()
        danmaku = { cid: danmakuPath[1], oversize: true }
        return new Response(null, { status: 413 })
      }
      chunks.push(Buffer.from(value))
    }
    const buffer = Buffer.concat(chunks, size)
    danmaku = { cid: danmakuPath[1], xml: buffer.toString('utf8') }
    return new Response(buffer, { status: response.status })
  }
  return response
}
process.argv = [process.execPath, script, bvid]
console.log = (...values) => {
  if (characters >= 65536) return
  const line = values.join(' ').slice(0, 65536 - characters)
  log.push(line)
  characters += line.length + 1
}
await import(pathToFileURL(script).href)
if (view === null) {
  // An upstream cache hit never enters fetch. Reuse that same account-scoped cache.
  const { apiGet } = await import(pathToFileURL(path.join(tools, 'lib', 'bili-api.mjs')).href)
  const home = process.env.USERPROFILE
  const credential = JSON.parse(await fs.readFile(path.join(home, '.bili-ai', 'credentials.json'), 'utf8'))
  const cookie = `SESSDATA=${credential.sessdata}; bili_jct=${credential.bili_jct}; buvid3=${credential.buvid3}`
  view = await apiGet('https://api.bilibili.com/x/web-interface/view?bvid=' + bvid, { cookie })
}

process.stdout.write(JSON.stringify({ view, tags, danmaku, output: log.join('\n') }))
