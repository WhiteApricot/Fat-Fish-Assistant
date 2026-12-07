// Verify the independently authorized profile without loading the QR/UI plugin.
import path from 'node:path'
import { pathToFileURL } from 'node:url'

export async function boundAccount(tools, expected) {
  const load = relative => import(pathToFileURL(path.join(tools, relative)).href)
  const [{ loadCred, looksLikeJct }, { makeHeaders }, { guardedFetch }, { exactJson }] = await Promise.all([
    load('lib/cred.mjs'), load('lib/msgfeed.mjs'), load('lib/traffic.mjs'), load('lib/json-exact.mjs'),
  ])
  const credentials = loadCred()
  if (credentials.sessdata.length < 20 || !looksLikeJct(credentials.bili_jct) ||
      Object.values(credentials).some(value => value.length > 8192 || /[;\x00-\x1f\x7f]/u.test(value)))
    throw new Error('Invalid independent profile')
  const headers = makeHeaders(credentials)
  const reply = await guardedFetch('https://api.bilibili.com/x/web-interface/nav', { headers, redirect: 'error' })
  if (!reply.ok) throw new Error('Profile unavailable')
  const nav = await exactJson(reply)
  if (nav.code !== 0 || nav.data?.isLogin !== true || String(nav.data?.mid) !== expected)
    throw new Error('Bot account mismatch')
  return { credentials, headers, guardedFetch, exactJson, wbi: nav.data.wbi_img }
}
