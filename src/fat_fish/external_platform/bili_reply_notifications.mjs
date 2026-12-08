// Discover coordinates only. Public thread receipts supply the evidence.
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { boundAccount } from './bili_headless_account.mjs'

const [, , tools, uid, oid, business] = process.argv
const id = /^[1-9][0-9]{0,23}$/
const accountFeed = oid === 'account' && business === '0'
if (!path.isAbsolute(tools) || !id.test(uid) || (!accountFeed && (!id.test(oid) || !/^(1|11|17)$/.test(business)))) process.exit(2)
const load = relative => import(pathToFileURL(path.join(tools, relative)).href)

try {
  const { pullFeed } = await load('lib/msgfeed.mjs')
  const { headers } = await boundAccount(tools, uid)
  const fetch = globalThis.fetch
  globalThis.fetch = (address, options = {}) => {
    const url = new URL(address)
    if (url.origin !== 'https://api.bilibili.com' || !/^\/x\/msgfeed\/(reply|at)$/.test(url.pathname) ||
        (options.method ?? 'GET').toUpperCase() !== 'GET' || new Headers(options.headers).get('cookie') !== headers.cookie)
      throw new Error('Unexpected notification request')
    return fetch(address, { ...options, redirect: 'error' })
  }
  const rows = new Map()
  for (const kind of ['reply', 'at']) {
    const feed = await pullFeed(kind, { headers, pages: 1 })
    for (const item of feed.items) {
      if ((!accountFeed && (item.oid !== oid || String(item.business) !== business)) || item.mid === uid ||
          (accountFeed && (!id.test(item.oid) || ![1, 11, 17].includes(item.business))) ||
          ![item.id, item.mid, item.parent].every(value => id.test(value)) ||
          (item.root !== '0' && !id.test(item.root)) || !Number.isSafeInteger(item.t) || item.t <= 0) continue
      const previous = rows.get(item.parent)
      const coordinates = { reply: item.parent, root: item.root, author: item.mid, time: item.t }
      if (!previous) {
        if (!rows.has(item.parent)) rows.set(item.parent, accountFeed ?
          { ...coordinates, oid: item.oid, type: item.business, uri: item.uri.slice(0, 420) } : coordinates)
      } else if (previous.root !== coordinates.root || previous.author !== coordinates.author || (accountFeed && previous.oid !== item.oid)) {
        rows.set(item.parent, null)
      }
    }
  }
  const candidates = [...rows.values()].filter(Boolean).sort((a, b) => b.time - a.time)
  console.log(JSON.stringify({ bot: uid, oid, type: Number(business), rows: candidates.slice(0, accountFeed ? 8 : 2) }))
} catch {
  console.error('Bilibili notification coordinates unavailable')
  process.exitCode = 1
}
