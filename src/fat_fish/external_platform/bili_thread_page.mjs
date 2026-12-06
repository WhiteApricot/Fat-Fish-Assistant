// One bounded page using the pinned BiliWhale traffic guard and thread endpoint.
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, aid, bvid, root, page] = process.argv
const id = /^[1-9][0-9]{0,23}$/
if (!path.isAbsolute(tools) || !id.test(aid) || !id.test(root) ||
    !/^BV[A-Za-z0-9]{10}$/.test(bvid) || !/^[1-3]$/.test(page)) process.exit(2)
const { guardedFetch } = await import(pathToFileURL(path.join(tools, 'lib', 'traffic.mjs')).href)
const query = new URLSearchParams({ type: '1', oid: aid, root, pn: page, ps: '10' })
const response = await guardedFetch('https://api.bilibili.com/x/v2/reply/reply?' + query, {
  headers: { referer: 'https://www.bilibili.com/video/' + bvid }, redirect: 'error',
})
if (!response.ok) process.exit(3)
process.stdout.write(JSON.stringify(await response.json()))
