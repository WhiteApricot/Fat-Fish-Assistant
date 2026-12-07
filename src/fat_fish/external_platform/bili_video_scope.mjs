// Shared authenticated reads and strict BV/aid verification.
import path from 'node:path'
import { pathToFileURL } from 'node:url'

export async function readObject(account, endpoint, parameters) {
  const url = 'https://api.bilibili.com' + endpoint + '?' + new URLSearchParams(parameters)
  const reply = await account.guardedFetch(url, { headers: account.headers, redirect: 'error' })
  if (!reply.ok) throw new Error('Bilibili scope unavailable')
  const raw = await account.exactJson(reply)
  if (raw.code !== 0 || raw.data == null) throw new Error('Bilibili scope unavailable')
  return raw.data
}

export async function verifyVideo(account, tools, bvid, aid) {
  const { signWbi } = await import(pathToFileURL(path.join(tools, 'lib', 'bili-api.mjs')).href)
  const media = await readObject(account, '/x/web-interface/wbi/view', signWbi({ bvid }, account.wbi))
  if (media.bvid !== bvid || String(media.aid) !== aid) throw new Error('Video identity mismatch')
  return media
}
