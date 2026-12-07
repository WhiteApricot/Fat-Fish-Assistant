// Read one exact video membership in one independently verified private Bot folder.
import path from 'node:path'
import { boundAccount } from './bili_headless_account.mjs'
import { favoriteScope } from './bili_favorite_scope.mjs'

const [, , tools, bot, folder, bvid, aid] = process.argv
const id = /^[1-9][0-9]{0,23}$/
if (!path.isAbsolute(tools) || ![bot, folder, aid].every(v => typeof v === 'string' && id.test(v)) ||
    !/^BV[A-Za-z0-9]{10}$/.test(bvid)) process.exit(2)

try {
  const account = await boundAccount(tools, bot)
  const { present } = await favoriteScope(account, tools, bot, folder, bvid, aid)
  console.log(JSON.stringify({ bot, folder, bvid, aid, present }))
} catch {
  console.error('Private favorite receipt unavailable')
  process.exitCode = 1
}
