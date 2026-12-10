// Run the pinned dynamic publisher, fencing every write against the approved payload.
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import readline from 'node:readline'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, uid, scratch] = process.argv
if (!path.isAbsolute(tools) || !/^[1-9][0-9]{0,23}$/.test(uid ?? '')) process.exit(2)
const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity })
const lines = input[Symbol.asyncIterator]()
const send = frame => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', ...frame }) + '\n')
const call = JSON.parse((await lines.next()).value)
const image = call.method === 'publication/submit-image'
if (call.jsonrpc !== '2.0' || (!image && call.method !== 'publication/submit') ||
    !Number.isSafeInteger(call.id)) process.exit(2)
const text = call.params?.body
if (typeof text !== 'string' || !text.trim() || Buffer.byteLength(text) > 1500 || text.startsWith('--')) process.exit(2)
const script = path.join(tools, 'commands', image ? 'dynamic-image.mjs' : 'dynamic.mjs')
const imagePath = image && path.isAbsolute(scratch ?? '') ? path.join(scratch, 'approved.png') : null
const digest = data => createHash('sha256').update(data).digest('hex')
const assets = image ? (call.params.assets ?? [{ sha256: call.params.sha256,
  width: call.params.width, height: call.params.height }]) : []
if (image && (!imagePath || !Array.isArray(assets) || assets.length < 1 || assets.length > 3 ||
    assets.some(asset => !asset || !/^[a-f0-9]{64}$/.test(asset.sha256) ||
      ![asset.width, asset.height].every(side => Number.isSafeInteger(side) && side >= 1 && side <= 1600))))
  process.exit(2)
let files
const fetch = globalThis.fetch
let loginCookie
let wbiImages
const uploads = []
let attemptedUpload = false
let attemptedPublish = false
let submitted = false
let resultId
let platformReceipt

async function authorize(stage) {
  const id = image ? 'authorize-' + stage : 'authorize'
  const params = image ? { uid, stage } : { uid }
  send({ id, method: 'publication/authorize', params })
  const allowed = JSON.parse((await lines.next()).value)
  if (allowed.jsonrpc !== '2.0' || allowed.id !== id || allowed.result !== true)
    throw new Error('Publication authorization revoked')
  submitted = true
}

function approvedImageReference(value) {
  if (typeof value !== 'string' || value !== value.trim() ||
      !/^https?:\/\/i[012]\.hdslb\.com\/bfs\/new_dyn\/[a-zA-Z0-9/_-]+\.(?:png|jpg|jpeg|webp)$/.test(value)) return null
  // Older upload responses use HTTP for the asset identifier. Never fetch that URL.
  return value.replace(/^http:/, 'https:')
}

globalThis.fetch = async (address, options = {}) => {
  const url = new URL(address)
  const method = (options.method ?? 'GET').toUpperCase()
  const cookie = new Headers(options.headers).get('cookie')
  if (url.origin !== 'https://api.bilibili.com') throw new Error('Unexpected publication endpoint')
  if (method === 'GET' && url.pathname === '/x/web-interface/nav') {
    const response = await fetch(address, { ...options, redirect: 'error' })
    const nav = await response.clone().json()
    if (!cookie || nav.code !== 0 || nav.data?.isLogin !== true || String(nav.data.mid) !== uid ||
        (loginCookie && loginCookie !== cookie))
      throw new Error('Publication account mismatch')
    loginCookie = cookie
    wbiImages = nav.data.wbi_img
    return response
  }
  if (method !== 'POST' || !loginCookie || loginCookie !== cookie)
    throw new Error('Unexpected publication request')

  if (image && url.pathname === '/x/dynamic/feed/draw/upload_bfs') {
    const form = options.body
    const file = form instanceof FormData ? form.get('file_up') : null
    if (attemptedUpload || !file || file.type !== 'image/png' || file.size < 32 || file.size > 1024 * 1024 ||
        [...form.keys()].sort().join(',') !== 'category,csrf,file_up' || form.get('category') !== 'daily' ||
        digest(Buffer.from(await file.arrayBuffer())) !== assets[0].sha256)
      throw new Error('Publication image mismatch')
    attemptedUpload = true
    let firstResponse
    for (const [index, asset] of assets.entries()) {
      const body = new FormData()
      body.append('file_up', index === 0 ? file : new Blob([files[index]], { type: 'image/png' }), 'upload.png')
      body.append('category', 'daily')
      body.append('csrf', form.get('csrf'))
      await authorize('upload')
      const response = await fetch(address, { ...options, body, redirect: 'error' })
      platformReceipt = { http: response.status, code: null, stage: 'upload', asset: index + 1 }
      const value = await response.clone().json().catch(() => null)
      if (Number.isSafeInteger(value?.code)) platformReceipt.code = value.code
      const data = value?.data
      const reference = approvedImageReference(data?.image_url)
      if (!response.ok) platformReceipt.reason = 'upload_refused'
      else if (!Number.isSafeInteger(value?.code)) platformReceipt.reason = 'upload_invalid_data'
      else if (value.code !== 0) platformReceipt.reason = 'upload_refused'
      else if (!data || typeof data !== 'object' || Array.isArray(data)) platformReceipt.reason = 'upload_invalid_data'
      else if (!reference) platformReceipt.reason = 'upload_invalid_cdn'
      else if (data.image_width !== asset.width || data.image_height !== asset.height)
        platformReceipt.reason = 'upload_dimensions_mismatch'
      else if (data.img_size === 0) platformReceipt.reason = 'upload_size_zero'
      else if (typeof data.img_size !== 'number' || !Number.isFinite(data.img_size) || data.img_size < 0)
        platformReceipt.reason = 'upload_invalid_size'
      if (platformReceipt.reason)
        throw new Error('Publication image upload unconfirmed')
      uploads.push({ img_src: reference, img_width: data.image_width, img_height: data.image_height,
        img_size: data.img_size })
      if (index === 0) firstResponse = Response.json({ code: 0, data: { image_url: reference,
        image_width: data.image_width, image_height: data.image_height, img_size: data.img_size } })
    }
    return firstResponse
  }

  if (url.pathname !== '/x/dynamic/feed/create/dyn' || attemptedPublish || (image && uploads.length !== assets.length))
    throw new Error('Unexpected dynamic creation request')
  const body = JSON.parse(options.body)
  const csrf = /(?:^|;\s*)bili_jct=([a-fA-F0-9]{32})(?:;|$)/.exec(loginCookie)?.[1]
  if (!csrf || body?.csrf !== csrf || Object.keys(body).sort().join(',') !== 'csrf,dyn_req')
    throw new Error('Publication CSRF scope mismatch')
  const request = body.dyn_req
  const contents = request?.content?.contents
  if (request?.scene !== (image ? 2 : 1) || !Array.isArray(contents) || contents.length !== 1 ||
      contents[0].type !== 1 || contents[0].raw_text !== text || contents[0].biz_id !== '' ||
      Object.keys(request).sort().join(',') !== (image ? 'content,meta,pics,scene' : 'content,meta,scene') ||
      (image && JSON.stringify(request.pics) !== JSON.stringify([uploads[0]])))
    throw new Error('Publication payload mismatch')
  if (image && (!/^\d+$/.test(url.searchParams.get('wts') ?? '') || !/^[a-f0-9]{32}$/.test(url.searchParams.get('w_rid') ?? '')))
    throw new Error('Missing signed dynamic request')
  const { signWbi } = await import(pathToFileURL(path.join(tools, 'lib', 'bili-api.mjs')).href)
  url.search = signWbi({ csrf }, wbiImages)
  if (image) request.pics = uploads
  attemptedPublish = true
  await authorize('create')
  platformReceipt = null
  const response = await fetch(url.href, { ...options, body: JSON.stringify({ dyn_req: request }), redirect: 'error' })
  platformReceipt = { http: response.status, code: null, ...(image ? { stage: 'create' } : {}) }
  const { exactJson } = await import(pathToFileURL(path.join(tools, 'lib', 'json-exact.mjs')).href)
  const result = await exactJson(response.clone())
  if (Number.isSafeInteger(result?.code)) platformReceipt.code = result.code
  const ids = [result.data?.dyn_id_str, result.data?.dyn_id]
    .filter(value => value !== undefined && value !== null)
    .map(value => typeof value === 'string' || Number.isSafeInteger(value) ? String(value) : '')
  if (response.ok && result.code === 0 && ids.length && /^[1-9][0-9]{0,23}$/.test(ids[0]) &&
      ids.every(id => id === ids[0])) resultId = ids[0]
  return response
}
process.argv = image ? [process.execPath, script, '--image', imagePath, '--text', text, '--go']
  : [process.execPath, script, 'post', '--text', text, '--go']
const exit = process.exit
const finish = result => {
  input.close()
  process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: call.id, result }) + '\n', () => exit(0))
}
const finishTool = code => {
  if (code === 0 && resultId) {
    const receipt = { id: resultId }
    if (image && uploads.length === 1) receipt.image = uploads[0].img_src
    if (image && uploads.length > 1) receipt.images = uploads.map(upload => upload.img_src)
    return finish(receipt)
  }
  if (!submitted) return finish({ status: 'not_submitted', reason: code === 3 ? 'profile_of_tool' : 'preflight' })
  if (platformReceipt) return finish({ status: 'unknown', platform: platformReceipt })
  exit(code === 0 ? 3 : code)
}
class ToolExit extends Error {
  constructor(code) {
    super('Fixed publication command exited')
    this.code = code
  }
}
process.exit = code => { throw new ToolExit(code) }
console.log = () => {}
console.error = () => {}
try {
  if (image) {
    files = assets.map((asset, index) => {
      const filename = index === 0 ? imagePath : path.join(scratch, 'approved-' + (index + 1) + '.png')
      const content = readFileSync(filename)
      if (content.length < 32 || content.length > 1024 * 1024 || digest(content) !== asset.sha256 ||
          content.readUInt32BE(16) !== asset.width || content.readUInt32BE(20) !== asset.height)
        throw Error('Unexpected image on disk')
      return content
    })
  }
  await import(pathToFileURL(script).href)
  finishTool(0)
} catch (error) {
  finishTool(error instanceof ToolExit ? error.code : 1)
}
