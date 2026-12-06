// Project the raw, anonymous detail response from the pinned inspection tool.
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [, , tools, id] = process.argv
if (!path.isAbsolute(tools) || !/^[1-9][0-9]{0,23}$/.test(id ?? '')) process.exit(2)
const inspect = path.join(tools, 'verify', 'dynamic-inspect.mjs')
const realFetch = globalThis.fetch
let detail = null
globalThis.fetch = async (url, options) => {
  const request = new URL(url)
  const allowed = request.pathname === '/x/web-interface/nav' ||
    (request.pathname === '/x/polymer/web-dynamic/v1/detail' && request.searchParams.get('id') === id)
  if (request.origin !== 'https://api.bilibili.com' || !allowed ||
      (options?.method ?? 'GET').toUpperCase() !== 'GET') throw new Error('Unexpected read')
  const headers = new Headers(options?.headers)
  if (headers.has('cookie') || headers.has('authorization')) throw new Error('Authenticated read rejected')
  const response = await realFetch(url, { ...options, redirect: 'error' })
  if (request.pathname.endsWith('/detail')) detail = await response.clone().json()
  return response
}
process.argv = [process.execPath, inspect, id]
console.log = () => {}
console.error = () => {}
await import(pathToFileURL(inspect).href)
if (!detail || typeof detail !== 'object' || Array.isArray(detail)) process.exit(3)
process.stdout.write(JSON.stringify(detail))
