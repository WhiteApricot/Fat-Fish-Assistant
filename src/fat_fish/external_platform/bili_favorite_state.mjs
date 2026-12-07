// Read one exact video membership in one independently verified private Bot folder.
import path from 'node:path'
import { boundAccount } from './bili_headless_account.mjs'

const [, , tools, bot, folder, bvid, aid] = process.argv
const id = /^[1-9][0-9]{0,23}$/
if (!path.isAbsolute(tools) || ![bot, folder, aid].every(v => typeof v === 'string' && id.test(v)) ||
    !/^BV[A-Za-z0-9]{10}$/.test(bvid)) process.exit(2)

try {
  const { headers, guardedFetch, exactJson } = await boundAccount(tools, bot)
  async function get(endpoint, parameters) {
    const url = 'https://api.bilibili.com' + endpoint + '?' + new URLSearchParams(parameters)
    const reply = await guardedFetch(url, { headers, redirect: 'error' })
    if (!reply.ok) throw new Error('Favorite scope unavailable')
    const raw = await exactJson(reply)
    if (raw.code !== 0 || !raw.data) throw new Error('Favorite scope unavailable')
    return raw.data
  }

  const media = await get('/x/web-interface/view', { bvid })
  if (media.bvid !== bvid || String(media.aid) !== aid) throw new Error('Video identity mismatch')
  const info = await get('/x/v3/fav/folder/info', { media_id: folder })
  const privateFolder = item => Number.isSafeInteger(item?.attr) && item.attr >= 0 && item.attr % 2 === 1
  if (String(info.id) !== folder || String(info.mid) !== bot || info.state !== 0 || !privateFolder(info) ||
      (info.upper?.mid != null && String(info.upper.mid) !== bot)) throw new Error('Private Bot folder unavailable')
  const collection = await get('/x/v3/fav/folder/created/list-all', { up_mid: bot, rid: aid, type: '2' })
  if (!Array.isArray(collection.list)) throw new Error('Favorite membership unavailable')
  const matching = collection.list.filter(item => String(item?.id) === folder)
  if (matching.length !== 1) throw new Error('Favorite folder ambiguous')
  const entry = matching[0]
  if (String(entry.mid) !== bot || !privateFolder(entry) || ![0, 1].includes(entry.fav_state))
    throw new Error('Unverified private favorite membership')
  console.log(JSON.stringify({ bot, folder, bvid, aid, present: entry.fav_state === 1 }))
} catch {
  console.error('Private favorite receipt unavailable')
  process.exitCode = 1
}
