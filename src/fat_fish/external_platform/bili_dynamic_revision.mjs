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
const { target, body, previous, published, original_image, original_images } = call.params ?? {}
const images = original_images ?? (original_image == null ? [] : [original_image])
const validImage = image => Object.keys(image ?? {}).sort().join(',') === 'height,url,width' &&
  typeof image.url === 'string' &&
  /^https:\/\/i[012]\.hdslb\.com\/bfs\/new_dyn\/[a-zA-Z0-9/_-]+\.(?:png|jpg|jpeg|webp)$/.test(image.url) &&
  [image.width, image.height].every(x => Number.isInteger(x) && x > 0 && x <= 1600)
const validImages = Array.isArray(images) && images.length <= 3 && images.every(validImage)
const validBody = deleting ? body === null : typeof body === 'string' && body.trim() &&
  !body.includes('\r') && Buffer.byteLength(body) <= 1500 && previous !== body
if (!id.test(target ?? '') || !validBody || !validImages || typeof previous !== 'string' ||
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
    Object.keys(request ?? {}).sort().join(',') === (images.length ? 'content,meta,pics,scene' : 'content,meta,scene') &&
    request?.scene === (images.length ? 2 : 1) && Array.isArray(contents) && contents.length === 1 &&
    contents[0].type === 1 && contents[0].raw_text === body && contents[0].biz_id === '' &&
    (!images.length || (Array.isArray(request.pics) && request.pics.length === images.length &&
      request.pics.every((picture, index) => {
        const image = images[index]
        return Object.keys(picture ?? {}).sort().join(',') === 'img_height,img_src,img_width' &&
          picture.img_src === image.url && picture.img_width === image.width && picture.img_height === image.height
      })))
}

function approvedOriginal(detail) {
  const item = detail.data?.item
  const author = item?.modules?.module_author
  const dynamic = item?.modules?.module_dynamic
  if (detail.code !== 0 || item?.id_str !== target || String(author?.mid) !== uid ||
      String(author?.pub_ts) !== String(published) || !dynamic || dynamic.additional != null || item.orig)
    return false
  if (!images.length) {
    if (item.type === 'DYNAMIC_TYPE_WORD' && dynamic.major == null) return dynamic.desc?.text === previous
    const opus = dynamic.major?.type === 'MAJOR_TYPE_OPUS' ? dynamic.major.opus : null
    return item.type === 'DYNAMIC_TYPE_DRAW' && Boolean(opus) && !opus.title &&
      Array.isArray(opus.pics) && opus.pics.length === 0 && opus.summary?.text === previous &&
      (dynamic.desc == null || dynamic.desc.text === previous)
  }
  if (item.type !== 'DYNAMIC_TYPE_DRAW') return false
  const major = dynamic.major
  const draw = major?.type === 'MAJOR_TYPE_DRAW' ? major.draw : null
  const opus = major?.type === 'MAJOR_TYPE_OPUS' ? major.opus : null
  if (opus?.title || (dynamic.desc?.text ?? opus?.summary?.text) !== previous ||
      (typeof opus?.summary?.text === 'string' && opus.summary.text !== previous)) return false
  const entries = draw ? draw.items : opus?.pics
  return Array.isArray(entries) && entries.length === images.length && entries.every((picture, index) => {
    if (!picture || (picture.src && picture.url && picture.src !== picture.url)) return false
    const image = images[index]
    return (picture.src ?? picture.url) === image.url &&
      picture.width === image.width && picture.height === image.height
  })
}

async function run() {
  const cookie = `SESSDATA=${cred.sessdata}; bili_jct=${cred.bili_jct}; buvid3=${cred.buvid3}`
  const headers = { cookie, referer: 'https://www.bilibili.com/' }
  const fetch = globalThis.fetch
  let attempt = false
  let submitted = false
  let detailVerified = false
  let platform = null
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
        const detail = await response.clone().json()
        if (!response.ok || !approvedOriginal(detail)) throw new Error('Approved source changed')
        detailVerified = true
        // The pinned edit tool consumes pics/url even when Bilibili returns draw/items/src.
        if (images.length && !deleting) {
          const major = detail.data.item.modules.module_dynamic.major
          const media = major.type === 'MAJOR_TYPE_DRAW' ? major.draw : major.opus
          media.pics = images
          return Response.json(detail)
        }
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
      platform = { http: response.status }
      const receipt = await response.clone().json()
      if (Number.isInteger(receipt?.code) && Math.abs(receipt.code) <= 2 ** 31) {
        platform.code = receipt.code
      }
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
  if (submitted) {
    const accepted = platform?.http >= 200 && platform.http < 300 && platform.code === 0
    finish({ status: accepted ? 'accepted' : 'unknown', platform })
  } else finish({ status: 'not_submitted', reason: 'preflight' })
}
