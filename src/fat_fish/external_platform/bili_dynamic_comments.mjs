// Read a bounded public dynamic comment page using the fixed tool's traffic guard.
import path from 'node:path'
import { videoAccess } from './bili_video_access.mjs'
import { pathToFileURL } from 'node:url'

const [, , tools, dynamic, oid, type, limit = '10'] = process.argv
const id = /^[1-9][0-9]{0,23}$/
const video = type === '1' && /^BV[A-Za-z0-9]{10}$/.test(dynamic ?? '')
const post = /^(11|17)$/.test(type ?? '') && id.test(dynamic ?? '')
if (!path.isAbsolute(tools) || !id.test(oid ?? '') || !(video || post) || !(limit === '10' || (video && limit === '20'))) process.exit(2)
const { guardedFetch } = await import(pathToFileURL(path.join(tools, 'lib', 'traffic.mjs')).href)
const { exactJson } = await import(pathToFileURL(path.join(tools, 'lib', 'json-exact.mjs')).href)
const query = new URLSearchParams({ type, oid, pn: '1', ps: limit, sort: '2' })
const url = 'https://api.bilibili.com/x/v2/reply?' + query
const options = {
  headers: { referer: 'https://www.bilibili.com/' + (video ? 'video/' : 'opus/') + dynamic },
  redirect: 'error',
}
const session = await videoAccess(tools)
const response = await guardedFetch(url, session ? session.request(url, options) : options)
if ([401, 403, 412, 429].includes(response.status)) process.exit(5)
if (!response.ok) process.exit(3)
const raw = await exactJson(response)
if ([-101, -412, -352, -799, -509, -10403, -403, -105, 12015].includes(raw.code)) process.exit(5)
if (raw.code !== 0 || !Number.isSafeInteger(raw.data?.page?.count)) process.exit(4)
const rows = raw.data.replies === null ? [] : raw.data.replies
if (!Array.isArray(rows) || rows.length > Number(limit)) process.exit(4)
const items = rows.map(row => {
  if (String(row.oid) !== oid || String(row.type) !== type || typeof row.content?.message !== 'string') process.exit(4)
  return { rpid: String(row.rpid_str ?? row.rpid), text: row.content.message.slice(0, 240), replies: row.rcount,
    ...(Number.isSafeInteger(row.like) && row.like >= 0 ? { like_count: row.like } : {}) }
})
process.stdout.write(JSON.stringify({ ...session?.proof, ok: true, aid: oid, [video ? 'bvid' : 'dynamic_id']: dynamic, page: 1,
  sort: 'hot', total: raw.data.page.count, items }))
