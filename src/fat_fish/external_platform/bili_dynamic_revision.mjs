// Validate the original object and the exact approved request around pinned BiliWhale tools.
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
const deleting = call.method === 'publication/delete'
if (call.jsonrpc !== '2.0' || (!deleting && call.method !== 'publication/edit') ||
    !Number.isSafeInteger(call.id)) process.exit(2)
const { target, body, previous, published } = call.params ?? {}
const validBody = deleting ? body === null : typeof body === 'string' && body.trim() &&
  !body.includes('\r') && Buffer.byteLength(body) <= 1500 && previous !== body
if (!id.test(target ?? '') || !validBody || typeof previous !== 'string' ||
    !Number.isSafeInteger(published) || published < 1) process.exit(2)

const origin = 'https://api.bilibili.com'
const mediaOrigin = 'https://api.vc.bilibili.com'
const detailPath = '/x/polymer/web-dynamic/v1/detail'
const deletePath = '/dynamic_svr/v1/dynamic_svr/rm_dynamic'
const { loadCred } = await import(pathToFileURL(path.join(tools, 'lib', 'cred.mjs')).href)
const { guardedFetch } = await import(pathToFileURL(path.join(tools, 'lib', 'traffic.mjs')).href)
const exit = process.exit
const finish = result => {
  input.close()
  process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: call.id, result }) + '\n', () => exit(0))
}

function profile() {
  try {
    const cred = loadCred()
    if (['sessdata', 'bili_jct', 'buvid3'].every(key => typeof cred[key] === 'string' &&
        cred[key].trim() && !/[;\r\n]/.test(cred[key]))) return cred
  } catch {}
  return null
}

const cred = profile()
if (cred === null) finish({ status: 'not_submitted', reason: 'profile_of_tool' })
else await run()

function allowedWrite(url, options, csrf) {
  if (deleting) {
    const expected = { dynamic_id: target, csrf, csrf_token: csrf }
    return url.origin === mediaOrigin && url.pathname === deletePath && !url.search &&
      options.body instanceof FormData && [...options.body.keys()].length === 3 &&
      Object.entries(expected).every(([key, value]) => options.body.get(key) === value)
  }
  if (url.origin !== origin || url.pathname !== '/x/dynamic/feed/edit/dyn' ||
      url.searchParams.get('platform') !== 'web') return false
  const proposed = JSON.parse(options.body)
  const request = proposed.dyn_req
  const contents = request?.content?.contents
  return proposed.dyn_id_str === target && proposed.csrf === csrf &&
    Object.keys(proposed).sort().join(',') === 'csrf,dyn_id_str,dyn_req' &&
    Object.keys(request ?? {}).sort().join(',') === 'content,meta,scene' &&
    request?.scene === 1 && Array.isArray(contents) && contents.length === 1 &&
    contents[0].type === 1 && contents[0].raw_text === body && contents[0].biz_id === ''
}

function approvedOriginal(detail) {
  const item = detail.data?.item
  const author = item?.modules?.module_author
  const dynamic = item?.modules?.module_dynamic
  return detail.code === 0 && item?.id_str === target && item.type === 'DYNAMIC_TYPE_WORD' &&
    String(author?.mid) === uid && String(author?.pub_ts) === String(published) &&
    dynamic?.desc?.text === previous && dynamic?.major == null && dynamic?.additional == null && !item.orig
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
  process.exit = () => { throw new Error('Fixed revision command exited') }

  try {
    const navResponse = await guardedFetch(origin + '/x/web-interface/nav', { headers, redirect: 'error' })
    const nav = await navResponse.clone().json()
    if (!navResponse.ok || nav.code !== 0 || nav.data?.isLogin !== true || String(nav.data.mid) !== uid) {
      throw new Error('Dynamic revision account mismatch')
    }
    globalThis.fetch = async (address, options = {}) => {
      const url = new URL(address)
      const method = (options.method ?? 'GET').toUpperCase()
      if (new Headers(options.headers).get('cookie') !== cookie) throw new Error('Unexpected revision session')
      if (deleting && method === 'GET' && url.origin === origin &&
          url.pathname === '/x/web-interface/nav' && !url.search && !attempt) return navResponse.clone()
      if (method === 'GET' && url.origin === origin && url.pathname === detailPath &&
          url.searchParams.get('id') === target && url.searchParams.get('features') === 'itemOpusStyle' &&
          !detailVerified && !attempt) {
        const response = await fetch(address, { ...options, redirect: 'error' })
        if (!response.ok || !approvedOriginal(await response.clone().json())) throw new Error('Approved source changed')
        detailVerified = true
        return response
      }
      if (method !== 'POST' || !detailVerified || attempt || !allowedWrite(url, options, cred.bili_jct)) {
        throw new Error('Unexpected revision request')
      }
      attempt = true
      send({ id: 'authorize', method: 'publication/authorize', params: { uid } })
      const allowed = JSON.parse((await lines.next()).value)
      if (allowed.jsonrpc !== '2.0' || allowed.id !== 'authorize' || allowed.result !== true) {
        throw new Error('Revision authorization revoked')
      }
      submitted = true
      const response = await fetch(address, { ...options, redirect: 'error' })
      const receipt = await response.clone().json()
      resultOk = response.ok && receipt.code === 0
      return response
    }

    if (deleting) {
      await guardedFetch(origin + detailPath + '?id=' + target + '&features=itemOpusStyle', { headers })
      const script = path.join(tools, 'commands', 'dynamic.mjs')
      process.argv = [process.execPath, script, 'rm', '--id', target, '--go']
      await import(pathToFileURL(script).href)
    } else {
      const inputFile = path.join(directory, 'edit-body.txt')
      await writeFile(inputFile, body, { mode: 0o600, flag: 'wx' })
      const script = path.join(tools, 'commands', 'edit-dynamic.mjs')
      process.argv = [process.execPath, script, target, inputFile, '--go']
      await import(pathToFileURL(script).href)
    }
  } catch {
    // The tool can exit after either a preflight rejection or an attempted request.
  }
  if (submitted) finish({ status: resultOk ? 'accepted' : 'unknown' })
  else finish({ status: 'not_submitted', reason: 'preflight' })
}
