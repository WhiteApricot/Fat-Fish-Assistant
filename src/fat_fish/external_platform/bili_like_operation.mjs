// Shared guarded one-write RPC for provider like endpoints.
import readline from 'node:readline'

export async function runLikeOperation(mode, scope, receiptKeys, operation) {
  const rpc = frame => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', ...frame }) + '\n')
  const input = mode === 'add' ? readline.createInterface({ input: process.stdin, crlfDelay: Infinity }) : null
  const lines = input?.[Symbol.asyncIterator]()
  let request
  let authorized = false
  try {
    if (lines) {
      request = JSON.parse((await lines.next()).value)
      if (request?.jsonrpc !== '2.0' || request.method !== 'like/add' || !Number.isSafeInteger(request.id)) {
        request = undefined
        throw new Error('Invalid like request')
      }
    }
    const { present, writable } = await operation.read()
    if (!request) {
      console.log(JSON.stringify({ ...scope, ...receiptKeys, present }))
    } else if (present) {
      rpc({ id: request.id, result: { status: 'already_present' } })
    } else {
      if (!writable) throw new Error('Like capability unavailable')
      rpc({ id: 'authorize', method: 'like/authorize', params: scope })
      const decision = JSON.parse((await lines.next()).value)
      if (decision.jsonrpc !== '2.0' || decision.id !== 'authorize' || decision.result !== true)
        throw new Error('Like permission revoked')
      authorized = true
      const accepted = await operation.add()
      rpc({ id: request.id, result: { status: accepted ? 'accepted' : 'unknown' } })
    }
  } catch {
    if (request) rpc({ id: request.id, result: { status: authorized ? 'unknown' : 'not_submitted' } })
    else process.exitCode = 1
  } finally {
    input?.close()
  }
}
