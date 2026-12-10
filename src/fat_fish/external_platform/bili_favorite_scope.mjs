// Verify the exact remote membership and visibility before or after a favorite operation.
import { readObject, verifyVideo } from './bili_video_scope.mjs'

export async function favoriteScope(account, tools, bot, folder, bvid, aid) {
  const media = await verifyVideo(account, tools, bvid, aid)
  const info = await readObject(account, '/x/v3/fav/folder/info', { media_id: folder })
  const privateFolder = item => Number.isSafeInteger(item?.attr) && item.attr >= 0 && item.attr % 2 === 1
  if (String(info.id) !== folder || String(info.mid) !== bot || info.state !== 0 || !privateFolder(info) ||
      (info.upper?.mid != null && String(info.upper.mid) !== bot)) throw new Error('Private Bot folder unavailable')
  const collection = await readObject(account, '/x/v3/fav/folder/created/list-all', { up_mid: bot, rid: aid, type: '2' })
  if (!Array.isArray(collection.list)) throw new Error('Favorite membership unavailable')
  const matching = collection.list.filter(item => String(item?.id) === folder)
  if (matching.length !== 1) throw new Error('Favorite folder ambiguous')
  const entry = matching[0]
  if (String(entry.mid) !== bot || !privateFolder(entry) || ![0, 1].includes(entry.fav_state))
    throw new Error('Unverified private favorite membership')
  return { media, entry, present: entry.fav_state === 1 }
}
