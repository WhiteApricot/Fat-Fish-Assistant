// Shared bounded Bilibili CDN admission and MP4 byte validation.
export function safeMediaURL(value) {
  if (typeof value !== 'string') return null
  const url = new URL(value)
  if (url.protocol !== 'https:' || url.username || url.password || url.port || url.hash ||
      !['.bilivideo.com', '.bilivideo.cn'].some(domain => url.hostname.endsWith(domain))) return null
  return url.href
}

export function mediaStream(response, expectedBytes, maxBytes) {
  let bytes = 0
  const mediaType = response.headers.get('content-type')?.split(';')[0]
  const length = response.headers.get('content-length')
  if (!response.ok || mediaType !== 'video/mp4' || !response.body ||
      (length && (!/^\d+$/.test(length) || Number(length) !== expectedBytes))) {
    throw new Error('Media response is not a bounded MP4')
  }
  if (response.status === 206 && response.headers.get('content-range') !== `bytes 0-${expectedBytes - 1}/${expectedBytes}`) {
    throw new Error('Unexpected partial media response')
  }
  let prefix = Buffer.alloc(0)
  return new Response(response.body.pipeThrough(new TransformStream({
    transform(chunk, sink) {
      bytes += chunk.length
      if (bytes > expectedBytes || bytes > maxBytes) throw new Error('Media byte budget exceeded')
      if (prefix !== null) {
        const accumulated = Buffer.concat([prefix, Buffer.from(chunk)])
        if (accumulated.length < 8) {
          prefix = accumulated
          return
        }
        if (accumulated.toString('ascii', 4, 8) !== 'ftyp') throw new Error('Media container did not match MP4')
        prefix = null
        sink.enqueue(accumulated)
      } else {
        sink.enqueue(chunk)
      }
    },
    flush() {
      if (bytes !== expectedBytes || prefix !== null) throw new Error('Media body length did not match')
    },
  })), { status: response.status, headers: response.headers })
}

