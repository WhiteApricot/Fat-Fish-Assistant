// An exact add-only video like and authenticated recent-like receipt.
import path from 'node:path'
import readline from 'node:readline'
import { boundAccount } from './bili_headless_account.mjs'
import { readObject, verifyVideo } from './bili_video_scope.mjs'

const [, , tools, bot, bvid, aid, mode] = process.argv
const id = /^[1-9][0-9]{0,23}$/
if (!path.isAbsolute(tools) || !id.test(bot ?? '') || !id.test(aid ?? '') ||
    !/^BV[A-Za-z0-9]{10}$/.test(bvid ?? '') || !['read', 'add'].includes(mode)) process.exit(2)
const rpc = frame => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', ...frame }) + '\n')
const input = mode === 'add' ? readline.createInterface({ input: process.stdin, crlfDelay: Infinity }) : null
const lines = input?.[Symbol.asyncIterator]()
const request = lines ? JSON.parse((await lines.next()).value) : null
if (mode === 'add' && (request?.jsonrpc !== '2.0' || request.method !== 'like/add' ||
    !Number.isSafeInteger(request.id))) process.exit(2)

let authorized = false
try {
  const account = await boundAccount(tools, bot)
  await verifyVideo(account, tools, bvid, aid)
  const flag = await readObject(account, '/x/web-interface/archive/has/like', { aid })
  if (flag !== 0 && flag !== 1) throw new Error('Unknown account like state')
  if (mode === 'read') {
    console.log(JSON.stringify({ bot, bvid, aid, present: flag === 1 }))
  } else if (flag === 1) {
    rpc({ id: request.id, result: { status: 'already_present' } })
  } else {
    if (!account.credentials.buvid3) throw new Error('Independent device credential unavailable')
    rpc({ id: 'authorize', method: 'like/authorize', params: { bot, aid } })
    const decision = JSON.parse((await lines.next()).value)
    if (decision.jsonrpc !== '2.0' || decision.id !== 'authorize' || decision.result !== true)
      throw new Error('Like permission revoked')
    authorized = true
    const body = new URLSearchParams({ aid, like: '1', csrf: account.credentials.bili_jct })
    const response = await account.guardedFetch('https://api.bilibili.com/x/web-interface/archive/like', {
      method: 'POST', headers: { ...account.headers, 'content-type': 'application/x-www-form-urlencoded' },
      body: body.toString(), redirect: 'error',
    })
    const receipt = await account.exactJson(response)
    rpc({ id: request.id, result: { status: response.ok && receipt.code === 0 ? 'accepted' : 'unknown' } })
  }
} catch {
  if (request) rpc({ id: request.id, result: { status: authorized ? 'unknown' : 'not_submitted' } })
  else process.exitCode = 1
} finally {
  input?.close()
}
