// Verify the exact remote membership and visibility before or after a favorite operation.
import path from 'node:path'
import { pathToFileURL } from 'node:url'

export async function favoriteScope({ headers, guardedFetch, exactJson, wbi }, tools, bot, folder, bvid, aid) {
  const { signWbi } = await import(pathToFileURL(path.join(tools, 'lib', 'bili-api.mjs')).href)

  async function get(endpoint, parameters) {
    const url = 'https://api.bilibili.com' + endpoint + '?' + new URLSearchParams(parameters)
    const reply = await guardedFetch(url, { headers, redirect: 'error' })
    if (!reply.ok) throw new Error('Favorite scope unavailable')
    const raw = await exactJson(reply)
    if (raw.code !== 0 || !raw.data) throw new Error('Favorite scope unavailable')
    return raw.data
  }

  const media = await get('/x/web-interface/wbi/view', signWbi({ bvid }, wbi))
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
  return { media, entry, present: entry.fav_state === 1 }
}
