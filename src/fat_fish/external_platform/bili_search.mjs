// Use the pinned BiliWhale API helpers for one page of public video discovery.
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, uid, page, query] = process.argv
if (!path.isAbsolute(tools) || !/^[1-9][0-9]{0,23}$/.test(uid ?? '') || !/^[1-3]$/.test(page ?? '') ||
    !query?.trim() || Buffer.byteLength(query) > 240) process.exit(2)
const { apiGet, signWbi } = await import(pathToFileURL(path.join(tools, 'lib', 'bili-api.mjs')).href)
const credentials = JSON.parse(await fs.readFile(path.join(process.env.USERPROFILE, '.bili-ai', 'credentials.json'), 'utf8'))
const headers = { cookie: `SESSDATA=${credentials.sessdata}; bili_jct=${credentials.bili_jct}; buvid3=${credentials.buvid3}`,
  referer: 'https://search.bilibili.com/' }
const api = 'https://api.bilibili.com'
const nav = await apiGet(api + '/x/web-interface/nav', headers, { noCache: true })
if (nav.code !== 0 || nav.data?.isLogin !== true || String(nav.data.mid) !== uid) process.exit(3)
const signed = signWbi({ search_type: 'video', keyword: query, page }, nav.data.wbi_img)
const reply = await apiGet(api + '/x/web-interface/wbi/search/type?' + signed, headers)
if (reply.code !== 0) process.exit(4)
const rows = reply.data?.result ?? reply.data?.results
if (!Array.isArray(rows) && reply.data?.numResults !== 0) process.exit(4)
const compact = (rows ?? []).slice(0, 30).map(row => ({
  type: row.type, bvid: row.bvid, title: String(row.title ?? '').slice(0, 500),
  author: String(row.author ?? '').slice(0, 160), duration: row.duration,
}))
process.stdout.write(JSON.stringify({ page: Number(page), rows: compact }))
