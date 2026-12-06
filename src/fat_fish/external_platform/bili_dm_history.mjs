// Read-only bridge to the pinned upstream history implementation.
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const [tools, expectedBot, peer, previous, mode] = process.argv.slice(2)

function load(relative) {
  return import(pathToFileURL(join(tools, relative)).href)
}

try {
  const state = previous ? JSON.parse(previous) : {}
  if (!/^[1-9]\d{0,23}$/.test(expectedBot) || !/^[1-9]\d{0,23}$/.test(peer) || peer === expectedBot) {
    throw new Error('DM parties invalid')
  }
  const [{ verifyAccount }, { makeHeaders }, { readHistory }, { guardedFetch }] = await Promise.all([
    load('../lib/auth.js'), load('lib/msgfeed.mjs'), load('lib/dm-history.mjs'), load('lib/traffic.mjs'),
  ])
  const credentials = JSON.parse(await readFile(join(process.env.USERPROFILE, '.bili-ai', 'credentials.json'), 'utf8'))
  const account = await verifyAccount(credentials, { fetch: guardedFetch })
  if (String(account.mid) !== expectedBot) throw new Error('DM bot mismatch')
  if (mode === 'relationship') {
    const { apiGet } = await load('lib/bili-api.mjs')
    const reply = await apiGet('https://api.bilibili.com/x/relation?fid=' + peer, makeHeaders(credentials))
    const attribute = reply.data?.attribute
    const incoming = reply.data?.be_relation?.attribute
    if (reply.code !== 0 || String(reply.data?.mid) !== peer || !Number.isSafeInteger(attribute))
      throw new Error('Unverified relation')
    console.log(JSON.stringify({ bot: account.mid, peer, bot_follows: [2, 6].includes(attribute),
      peer_follows: attribute === 6 || [2, 6].includes(incoming) }))
  } else if (mode === 'receipt') {
    const { all } = await readHistory(peer, makeHeaders(credentials), {}, { baseline: true })
    const row = all.find(item => item.sender === expectedBot && item.type === 1 && item.key === state.id)
    const withdrawn = all.some(item => item.type === 5 && item.withdrawn === state.id)
    if (!row || withdrawn) throw new Error('Matching sent message unavailable')
    const { createHash } = await import('node:crypto')
    console.log(JSON.stringify({ bot: account.mid, peer, id: row.key, ts: row.ts,
      body_sha256: createHash('sha256').update(row.text, 'utf8').digest('hex') }))
  } else if (mode === 'history') {
    const { all, messages } = await readHistory(peer, makeHeaders(credentials), state, { baseline: !previous })
    const relevant = all.filter(row => row.sender === peer)
    const lastSeen = Math.max(state.lastSeen ?? 0, ...relevant.map(row => row.ts))
    const previousKeys = lastSeen === state.lastSeen ? (state.lastKeys ?? []) : []
    const lastKeys = [...new Set([...previousKeys, ...relevant.filter(row => row.ts === lastSeen).map(row => row.key)])]
    if (lastKeys.length > 300) throw new Error('DM cursor boundary exceeds cap')
    const withdrawn = relevant.filter(row => row.type === 5 && row.withdrawn).map(row => row.withdrawn)
    console.log(JSON.stringify({
      bot: account.mid, peer, cursor: JSON.stringify({ lastSeen, lastKeys }),
      messages: previous ? messages : [], withdrawn,
    }))
  } else throw new Error('Invalid DM read mode')
} catch {
  console.error('Bilibili read unavailable; cursor not advanced')
  process.exitCode = 1
}
