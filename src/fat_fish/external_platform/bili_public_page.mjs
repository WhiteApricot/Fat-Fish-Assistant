// Fetch a single verified public article or dynamic page without following redirects.
import path from 'node:path'
import { boundAccount } from './bili_headless_account.mjs'

const [, , tools, kind, id, uid] = process.argv
if (!path.isAbsolute(tools) || !/^[1-9][0-9]{0,23}$/.test(uid)) process.exit(2)
const route = kind === 'article' && /^cv[1-9][0-9]{0,17}$/.test(id) ? 'read' :
  kind === 'dynamic' && /^[1-9][0-9]{0,23}$/.test(id) ? 'opus' : null
if (!route) process.exit(2)
const { headers, guardedFetch, exactJson } = await boundAccount(tools, uid)
const opts = { headers, redirect: 'error' }
if (kind === 'article') {
  const url = 'https://api.bilibili.com/x/article/viewinfo?id=' + id.slice(2)
  const reply = await guardedFetch(url, opts)
  if (!reply.ok) process.exit(3)
  const { code, data } = await exactJson(reply)
  if (code !== 0 || !data || data.is_private || data.is_preview || data.need_pay ||
      data.is_only_fans || data.is_upower_exclusive || data.is_vip || data.is_paid ||
      (data.id && String(data.id) !== id.slice(2))) process.exit(4)
}
const page = await guardedFetch('https://www.bilibili.com/' + route + '/' + id, opts)
if (!page.ok) process.exit(3)
const parts = []
let count = 0
for await (const chunk of page.body) {
  count += chunk.length
  if (count > 1500000) process.exit(4)
  parts.push(chunk)
}
process.stdout.write(Buffer.concat(parts))
