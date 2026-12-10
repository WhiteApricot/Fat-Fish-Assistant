// Reply to one verified private conversation with the pinned BiliWhale tool primitives.
import { randomUUID } from 'node:crypto'
import { readFile, writeFile } from 'node:fs/promises'
import path from 'node:path'
import readline from 'node:readline'
import { boundAccount } from './bili_headless_account.mjs'

const [, , tools, bot, peer] = process.argv
const uid = /^[1-9][0-9]{0,23}$/
if (!path.isAbsolute(tools) || !uid.test(bot) || !uid.test(peer) || bot === peer) process.exit(2)
const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity })
const lines = input[Symbol.asyncIterator]()
const send = frame => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', ...frame }) + '\n')
const call = JSON.parse((await lines.next()).value)
const text = call.params?.body
if (call.jsonrpc !== '2.0' || call.method !== 'dm/reply' || !Number.isSafeInteger(call.id) ||
    typeof text !== 'string' || !text.trim() || text.length > 300 || Buffer.byteLength(text) > 1200) process.exit(2)

async function device() {
  const file = path.join(process.env.USERPROFILE, '.bili-ai', 'dev_id')
  const candidate = 'WEB-' + randomUUID().toUpperCase()
  try {
    await writeFile(file, candidate + '\n', { mode: 0o600, flag: 'wx' })
    return candidate
  } catch (error) {
    if (error.code !== 'EEXIST') throw error
    const existing = (await readFile(file, 'utf8')).trim()
    if (!/^WEB-[0-9A-F-]{20,}$/i.test(existing)) throw new Error('Invalid device record')
    return existing
  }
}

let submitted = false
let httpStatus = null
let remoteCode = null
try {
  const { credentials, headers, guardedFetch, exactJson } = await boundAccount(tools, bot)
  const relation = await guardedFetch('https://api.bilibili.com/x/relation?fid=' + peer, { headers, redirect: 'error' })
  const connection = await exactJson(relation)
  if (!relation.ok || connection.code !== 0 || String(connection.data?.mid) !== peer ||
      connection.data.attribute !== 6) throw new Error('DM availability unverified')
  const devId = await device()
  const timestamp = Math.floor(Date.now() / 1000)
  const body = new URLSearchParams({
    'msg[sender_uid]': bot, 'msg[receiver_id]': peer, 'msg[receiver_type]': '1',
    'msg[msg_type]': '1', 'msg[msg_status]': '0', 'msg[timestamp]': String(timestamp),
    'msg[dev_id]': devId, 'msg[content]': JSON.stringify({ content: text }), csrf: credentials.bili_jct,
  })
  send({ id: 'authorize', method: 'dm/authorize', params: { bot, peer } })
  const allowed = JSON.parse((await lines.next()).value)
  if (allowed.jsonrpc !== '2.0' || allowed.id !== 'authorize' || allowed.result !== true)
    throw new Error('DM permission revoked')
  submitted = true
  const response = await guardedFetch('https://api.vc.bilibili.com/web_im/v1/web_im/send_msg', {
    method: 'POST', headers: { ...headers, 'content-type': 'application/x-www-form-urlencoded' },
    body: body.toString(), redirect: 'error',
  })
  httpStatus = response.status
  const result = await exactJson(response)
  remoteCode = Number.isSafeInteger(result.code) ? result.code : null
  const id = String(result.data?.msg_key_str ?? result.data?.msg_key ?? '')
  if (!response.ok || result.code !== 0 || !uid.test(id)) throw new Error('DM receipt unavailable')
  send({ id: call.id, result: { id, timestamp } })
} catch {
  send({ id: call.id, result: { status: submitted ? 'unknown' : 'not_submitted',
    http_status: httpStatus, remote_code: remoteCode } })
} finally {
  input.close()
}
