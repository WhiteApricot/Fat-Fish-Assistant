// Public receipt lookup using BiliWhale's fixed traffic limiter and exact IDs.
import path from 'node:path'
import { videoAccess } from './bili_video_access.mjs'
import { pathToFileURL } from 'node:url'

const [, , tools, target, oid, type, reply, root] = process.argv
const id = /^[1-9][0-9]{0,23}$/
const isTarget = type === '1'
  ? /^https:\/\/www\.bilibili\.com\/video\/BV[A-Za-z0-9]{10}$/.test(target)
  : /^(11|17)$/.test(type) && /^https:\/\/www\.bilibili\.com\/opus\/[1-9][0-9]{0,23}$/.test(target)
if (!path.isAbsolute(tools) || !isTarget || !id.test(oid) || !id.test(reply) || (root && !id.test(root))) process.exit(2)
const { guardedFetch } = await import(pathToFileURL(path.join(tools, 'lib', 'traffic.mjs')).href)
const { exactJson } = await import(pathToFileURL(path.join(tools, 'lib', 'json-exact.mjs')).href)
const session = await videoAccess(tools)
const getId = row => String(row?.rpid_str ?? row?.rpid ?? '')
async function read(endpoint, args) {
  const url = 'https://api.bilibili.com' + endpoint + '?' + args
  const options = { headers: { referer: target }, redirect: 'error' }
  const response = await guardedFetch(url, session ? session.request(url, options) : options)
  if (!response.ok) process.exit(3)
  return await exactJson(response)
}

let found = null
if (!root) {
  const lookup = new URLSearchParams({ type, oid, root: reply, pn: '1', ps: '1' })
  const direct = await read('/x/v2/reply/reply', lookup)
  if (direct.code === 0 && getId(direct.data?.root) === reply) found = direct.data.root
}
for (let pn = 1; pn <= 3 && !found; pn += 1) {
  const args = new URLSearchParams({ type, oid, pn: String(pn), ps: '10' })
  if (root) args.set('root', root)
  else args.set('sort', '0')
  const endpoint = root ? '/x/v2/reply/reply' : '/x/v2/reply'
  const raw = await read(endpoint, args)
  if (raw.code !== 0 || !raw.data || (root && (getId(raw.data.root) !== root ||
      String(raw.data.root.oid) !== oid || String(raw.data.root.type) !== type || raw.data.root.state !== 0))) process.exit(3)
  const rows = raw.data.replies
  if (!Array.isArray(rows) || rows.length === 0) break
  found = rows.find(item => getId(item) === reply)
}
if (found && session) {
  if (found.state !== 0 || found.in_audit || found.is_private || found.only_self || found.is_only_self ||
      found.visible === false || found.reply_control?.is_only_self) process.exit(4)
  // A publisher can see a hidden comment. Never settle a write without an explicit public flag.
  if (String(found.mid ?? found.member?.mid) === process.env.FFA_VIDEO_READER_UID &&
      found.is_public !== true && found.visibility !== 'public') process.exit(4)
}
const members = found?.content?.members
const mentionIds = Array.isArray(members) && members.length <= 10
  ? members.map(member => String(member?.mid ?? member?.uid ?? '')) : []
const nativeNames = new Map()
function recordName(uid, name) {
  if (!id.test(uid) || !mentionIds.includes(uid) || typeof name !== 'string' ||
      !name.length || name.length > 64 || /[\u0000-\u001f@＠]/u.test(name)) return
  const previous = nativeNames.get(uid)
  if (previous === undefined || previous === name) nativeNames.set(uid, name)
  else nativeNames.set(uid, null)
}
if (mentionIds.length > 0) {
  members.forEach((member, index) => recordName(mentionIds[index], member?.uname))
  const mapping = found.content?.at_name_to_mid
  if (mapping && typeof mapping === 'object' && !Array.isArray(mapping)) {
    Object.entries(mapping).slice(0, 10).forEach(([name, uid]) => recordName(String(uid), name))
  }
}
const receipt = found ? {
  ...session?.proof,
  oid: String(found.oid), type: found.type, reply: getId(found),
  root: String(found.root_str ?? found.root), parent: String(found.parent_str ?? found.parent),
  author: String(found.mid ?? found.member?.mid), body: found.content?.message,
  ...(typeof found.member?.uname === 'string' && found.member.uname.length <= 64 &&
     !/[\u0000-\u001f@＠]/u.test(found.member.uname) ? { author_name: found.member.uname } : {}),
  created: found.ctime, visibility: found.state,
  mentions: mentionIds,
  ...(nativeNames.size ? { mention_names: Object.fromEntries([...nativeNames].filter(([, name]) => name)) } : {}),
} : null
process.stdout.write(JSON.stringify(receipt))
