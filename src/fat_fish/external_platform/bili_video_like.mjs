// An exact add-only video like and authenticated recent-like receipt.
import path from 'node:path'
import { boundAccount } from './bili_headless_account.mjs'
import { runLikeOperation } from './bili_like_operation.mjs'
import { readObject, verifyVideo } from './bili_video_scope.mjs'

const [, , tools, bot, bvid, aid, mode] = process.argv
const id = /^[1-9][0-9]{0,23}$/
if (!path.isAbsolute(tools) || !id.test(bot ?? '') || !id.test(aid ?? '') ||
    !/^BV[A-Za-z0-9]{10}$/.test(bvid ?? '') || !['read', 'add'].includes(mode)) process.exit(2)

let account
await runLikeOperation(mode, { bot, aid }, { bvid }, {
  async read() {
    account = await boundAccount(tools, bot)
    await verifyVideo(account, tools, bvid, aid)
    const flag = await readObject(account, '/x/web-interface/archive/has/like', { aid })
    if (flag !== 0 && flag !== 1) throw new Error('Unknown account like state')
    return { present: flag === 1, writable: Boolean(account.credentials.buvid3) }
  },
  async add() {
    const body = new URLSearchParams({ aid, like: '1', csrf: account.credentials.bili_jct })
    const response = await account.guardedFetch('https://api.bilibili.com/x/web-interface/archive/like', {
      method: 'POST', headers: { ...account.headers, 'content-type': 'application/x-www-form-urlencoded' },
      body: body.toString(), redirect: 'error',
    })
    const receipt = await account.exactJson(response)
    return response.ok && receipt.code === 0
  },
})
