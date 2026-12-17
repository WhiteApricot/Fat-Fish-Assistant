// One bounded page using the pinned BiliWhale traffic guard and thread endpoint.
import path from 'node:path'
import { videoAccess } from './bili_video_access.mjs'
import { pathToFileURL } from 'node:url'

const [, , tools, oid, native, root, page, type] = process.argv
const id = /^[1-9][0-9]{0,23}$/
const source = type === '1' && /^BV[A-Za-z0-9]{10}$/.test(native) ? 'video/' :
  /^(11|17)$/.test(type) && id.test(native) ? 'opus/' : null
if (!path.isAbsolute(tools) || !id.test(oid) || !id.test(root) ||
    source === null || !/^[1-3]$/.test(page)) process.exit(2)
const { guardedFetch } = await import(pathToFileURL(path.join(tools, 'lib', 'traffic.mjs')).href)
const { exactJson } = await import(pathToFileURL(path.join(tools, 'lib', 'json-exact.mjs')).href)
const query = new URLSearchParams({ type, oid, root, pn: page, ps: '10' })
const url = 'https://api.bilibili.com/x/v2/reply/reply?' + query
const options = {
  headers: { referer: 'https://www.bilibili.com/' + source + native }, redirect: 'error',
}
const session = await videoAccess(tools)
const response = await guardedFetch(url, session ? session.request(url, options) : options)
if (!response.ok) process.exit(3)
process.stdout.write(JSON.stringify({ ...await exactJson(response), ...session?.proof }))
