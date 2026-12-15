// Only attach a verified bot session to a bridge's exact canonical API request.
import { boundAccount } from './bili_headless_account.mjs'

export async function discoveryAccess(tools) {
  const uid = process.env.FFA_DISCOVERY_READER_UID
  if (uid === undefined) return null
  if (!/^[1-9][0-9]{0,23}$/.test(uid)) throw Error('Invalid discovery identity')
  const { headers } = await boundAccount(tools, uid)
  const cookie = new Headers(headers).get('cookie')
  if (!cookie) throw Error('Missing discovery session')
  return cookie
}
