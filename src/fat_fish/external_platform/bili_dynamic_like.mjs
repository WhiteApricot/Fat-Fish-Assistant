// Like only the exact Opus dynamic. The count is never used as a receipt.
import path from 'node:path'
import { boundAccount } from './bili_headless_account.mjs'
import { runLikeOperation } from './bili_like_operation.mjs'
import { readObject } from './bili_video_scope.mjs'

const [, , tools, bot, dynamicId, mode] = process.argv
const id = /^[1-9][0-9]{0,23}$/
if (!path.isAbsolute(tools) || !id.test(bot ?? '') || !id.test(dynamicId ?? '') ||
    !['read', 'add'].includes(mode)) process.exit(2)

let account
await runLikeOperation(mode, { bot, dynamic_id: dynamicId }, {}, {
  async read() {
    account = await boundAccount(tools, bot)
    const { item } = await readObject(account, '/x/polymer/web-dynamic/v1/detail',
                                      { id: dynamicId, platform: 'web', features: 'itemOpusStyle' })
    const like = item?.modules?.module_stat?.like
    if (item?.id_str !== dynamicId || typeof like?.status !== 'boolean' || typeof like?.forbidden !== 'boolean')
      throw new Error('Unknown dynamic like state')
    return { present: like.status, writable: !like.forbidden && Boolean(account.credentials.buvid3) }
  },
  async add() {
    const url = 'https://api.bilibili.com/x/dynamic/feed/dyn/thumb?' + new URLSearchParams({ csrf: account.credentials.bili_jct })
    const response = await account.guardedFetch(url, {
      method: 'POST',
      headers: { ...account.headers, 'content-type': 'application/json', referer: 'https://www.bilibili.com/opus/' + dynamicId },
      body: JSON.stringify({ dyn_id_str: dynamicId, up: 1 }), redirect: 'error',
    })
    const receipt = await account.exactJson(response)
    return response.ok && receipt.code === 0
  },
})
