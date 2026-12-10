// Let the pinned favorite command apply its own quota and emit one admitted add operation.
import path from 'node:path'
import readline from 'node:readline'
import { pathToFileURL } from 'node:url'
import { boundAccount } from './bili_headless_account.mjs'
import { favoriteScope } from './bili_favorite_scope.mjs'

const [, , tools, bot, folder, bvid, aid] = process.argv
const id = /^[1-9][0-9]{0,23}$/
if (!path.isAbsolute(tools) || ![bot, folder, aid].every(v => typeof v === 'string' && id.test(v)) ||
    !/^BV[A-Za-z0-9]{10}$/.test(bvid)) process.exit(2)
const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity })
const lines = input[Symbol.asyncIterator]()
const reply = frame => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', ...frame }) + '\n')
const request = JSON.parse((await lines.next()).value)
const reason = request.params?.reason
if (request.jsonrpc !== '2.0' || request.method !== 'favorite/add' || !Number.isSafeInteger(request.id) ||
    typeof reason !== 'string' || reason.length < 6 || reason.length > 120 || reason.startsWith('--') ||
    /[\x00-\x1f\x7f]/u.test(reason)) process.exit(2)

let authorized = false
let accepted = false
let alreadyPresent = false
const exit = process.exit
class UpstreamExit extends Error {}
try {
  const account = await boundAccount(tools, bot)
  const { media, entry, present } = await favoriteScope(account, tools, bot, folder, bvid, aid)
  if (present) {
    alreadyPresent = true
  } else {
    const nativeFetch = globalThis.fetch
    globalThis.fetch = async (address, options = {}) => {
      const url = new URL(address)
      const method = (options.method ?? 'GET').toUpperCase()
      if (url.origin !== 'https://api.bilibili.com' ||
          new Headers(options.headers).get('cookie') !== account.headers.cookie)
        throw new Error('Unexpected favorite request')

      if (method === 'GET' && url.pathname === '/x/web-interface/nav' && !url.search)
        return Response.json({ code: 0, data: { isLogin: true, mid: bot, wbi_img: account.wbi } })
      if (method === 'GET' && url.pathname === '/x/web-interface/wbi/view' && url.searchParams.get('bvid') === bvid)
        return Response.json({ code: 0, data: media })
      if (method === 'GET' && url.pathname === '/x/v3/fav/folder/created/list-all' &&
          ['', bot].includes(url.searchParams.get('up_mid')))
        return Response.json({ code: 0, data: { list: [entry] } })
      if (method !== 'POST' || url.pathname !== '/x/v3/fav/resource/deal' || url.search || authorized ||
          typeof options.body !== 'string') throw new Error('Unexpected favorite request')
      const form = new URLSearchParams(options.body)
      const expected = { rid: aid, type: '2', add_media_ids: folder, del_media_ids: '', csrf: account.credentials.bili_jct }
      if (form.size !== Object.keys(expected).length ||
          Object.entries(expected).some(([key, value]) => form.get(key) !== value))
        throw new Error('Favorite request scope mismatch')

      reply({ id: 'authorize', method: 'favorite/authorize', params: { bot, folder, aid } })
      const decision = JSON.parse((await lines.next()).value)
      if (decision.jsonrpc !== '2.0' || decision.id !== 'authorize' || decision.result !== true)
        throw new Error('Favorite permission revoked')
      authorized = true
      const response = await nativeFetch(address, { ...options, redirect: 'error' })
      const receipt = await account.exactJson(response.clone())
      accepted = response.ok && receipt.code === 0
      return response
    }

    const script = path.join(tools, 'commands', 'fav.mjs')
    process.argv = [process.execPath, script, bvid, '--reason', reason, '--go']
    console.log = () => {}
    console.error = () => {}
    process.exit = () => { throw new UpstreamExit() }
    await import(pathToFileURL(script).href)
  }
} catch {
  // Once parent authorization has been granted, any failure is ambiguous.
} finally {
  input.close()
  const status = authorized ? (accepted ? 'accepted' : 'unknown') : (alreadyPresent ? 'already_present' : 'not_submitted')
  process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: request.id, result: { status } }) + '\n', () => exit(0))
}
