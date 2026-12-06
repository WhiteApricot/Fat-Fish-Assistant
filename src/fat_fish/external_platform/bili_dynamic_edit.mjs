// Enforce ownership, original snapshot and exact approved payload around the fixed editor.
import readline from 'node:readline'
import path from 'node:path'
import { writeFile } from 'node:fs/promises'
import { pathToFileURL } from 'node:url'

const [, , tools, uid, directory] = process.argv
const id = /^[1-9][0-9]{0,23}$/
if (!path.isAbsolute(tools) || !path.isAbsolute(directory) || !id.test(uid ?? '')) process.exit(2)
const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity })
const lines = input[Symbol.asyncIterator]()
const send = frame => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', ...frame }) + '\n')
const call = JSON.parse((await lines.next()).value)
if (call.jsonrpc !== '2.0' || call.method !== 'publication/edit' || !Number.isSafeInteger(call.id)) process.exit(2)
const { target, body, previous, published } = call.params ?? {}
if (!id.test(target ?? '') || typeof body !== 'string' || !body.trim() || body.includes('\r') ||
    Buffer.byteLength(body) > 1500 || typeof previous !== 'string' || previous === body ||
    !Number.isSafeInteger(published) || published < 1) process.exit(2)

const origin = 'https://api.bilibili.com'
const { loadCred } = await import(pathToFileURL(path.join(tools, 'lib', 'cred.mjs')).href)
const { guardedFetch } = await import(pathToFileURL(path.join(tools, 'lib', 'traffic.mjs')).href)
const cred = loadCred()
const exit = process.exit
const finish = result => {
  input.close()
  process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: call.id, result }) + '\n', () => exit(0))
}
if (['sessdata', 'bili_jct', 'buvid3'].some(key => typeof cred[key] !== 'string' ||
    !cred[key].trim() || /[;\r\n]/.test(cred[key]))) {
  finish({ status: 'not_submitted', reason: 'profile_of_tool' })
} else {
  await run()
}

async function run() {
  const cookie = `SESSDATA=${cred.sessdata}; bili_jct=${cred.bili_jct}; buvid3=${cred.buvid3}`
  const headers = { cookie, referer: 'https://www.bilibili.com/' }
  const fetch = globalThis.fetch
  let attempt = false
  let submitted = false
  let detailVerified = false
  let resultOk = false

  console.log = () => {}
  console.error = () => {}
  process.exit = () => { throw new Error('Fixed edit command exited') }

  try {
    const navResponse = await guardedFetch(origin + '/x/web-interface/nav', { headers, redirect: 'error' })
    const nav = await navResponse.json()
    if (!navResponse.ok || nav.code !== 0 || nav.data?.isLogin !== true || String(nav.data.mid) !== uid) {
      throw new Error('Dynamic editor account mismatch')
    }
    globalThis.fetch = async (address, options = {}) => {
      const url = new URL(address)
      const method = (options.method ?? 'GET').toUpperCase()
      if (url.origin !== origin || new Headers(options.headers).get('cookie') !== cookie) {
        throw new Error('Unexpected edit endpoint or session')
      }
      if (method === 'GET' && url.pathname === '/x/polymer/web-dynamic/v1/detail' &&
          url.searchParams.get('id') === target && url.searchParams.get('features') === 'itemOpusStyle' &&
          !detailVerified && !attempt) {
        const response = await fetch(address, { ...options, redirect: 'error' })
        const detail = await response.clone().json()
        const item = detail.data?.item
        const author = item?.modules?.module_author
        const dynamic = item?.modules?.module_dynamic
        if (!response.ok || detail.code !== 0 || item?.id_str !== target || item.type !== 'DYNAMIC_TYPE_WORD' ||
            String(author?.mid) !== uid || String(author?.pub_ts) !== String(published) ||
            dynamic?.desc?.text !== previous || dynamic?.major != null || dynamic?.additional != null || item.orig) {
          throw new Error('Approved edit snapshot changed')
        }
        detailVerified = true
        return response
      }
      if (method !== 'POST' || url.pathname !== '/x/dynamic/feed/edit/dyn' ||
          url.searchParams.get('platform') !== 'web' || !detailVerified || attempt) {
        throw new Error('Unexpected edit request')
      }
      const proposed = JSON.parse(options.body)
      const request = proposed.dyn_req
      const contents = request?.content?.contents
      if (proposed.dyn_id_str !== target || proposed.csrf !== cred.bili_jct ||
          Object.keys(proposed).sort().join(',') !== 'csrf,dyn_id_str,dyn_req' ||
          Object.keys(request ?? {}).sort().join(',') !== 'content,meta,scene' ||
          request?.scene !== 1 || !Array.isArray(contents) || contents.length !== 1 ||
          contents[0].type !== 1 || contents[0].raw_text !== body || contents[0].biz_id !== '') {
        throw new Error('Approved edit body mismatch')
      }
      attempt = true
      send({ id: 'authorize', method: 'publication/authorize', params: { uid } })
      const allowed = JSON.parse((await lines.next()).value)
      if (allowed.jsonrpc !== '2.0' || allowed.id !== 'authorize' || allowed.result !== true) {
        throw new Error('Edit authorization revoked')
      }
      submitted = true
      const response = await fetch(address, { ...options, redirect: 'error' })
      const receipt = await response.clone().json()
      resultOk = response.ok && receipt.code === 0
      return response
    }

    const inputFile = path.join(directory, 'edit-body.txt')
    await writeFile(inputFile, body, { mode: 0o600, flag: 'wx' })
    const script = path.join(tools, 'commands', 'edit-dynamic.mjs')
    process.argv = [process.execPath, script, target, inputFile, '--go']
    await import(pathToFileURL(script).href)
    if (submitted) finish({ status: resultOk ? 'accepted' : 'unknown' })
    else finish({ status: 'not_submitted', reason: 'preflight' })
  } catch {
    if (submitted) finish({ status: 'unknown' })
    else finish({ status: 'not_submitted', reason: 'preflight' })
  }
}
