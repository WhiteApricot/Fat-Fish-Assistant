// Restricted to the fixed read-only API routes in the video bridges.
import { boundAccount } from './bili_headless_account.mjs'

const api = 'https://api.bilibili.com'

export function publicVideo(view) {
  const rights = view?.rights
  return view?.state === 0 && rights && rights.pay === 0 &&
    !view.is_upower_exclusive && !view.is_upower_play && !view.is_upower_preview &&
    !view.is_chargeable_season && !view.redirect_url &&
    !rights.is_cooperation_only &&
    !rights.is_upower_exclusive && !rights.is_stein_gate_only && !rights.area_limit &&
    !rights.movie && !rights.paid && !rights.is_vip && !rights.is_paid && !rights.is_private &&
    !view.is_private && !view.is_preview && !view.need_pay && !view.need_vip
}

export async function videoAccess(tools) {
  const uid = process.env.FFA_VIDEO_READER_UID
  if (uid === undefined) return null
  if (!/^[1-9]\d{0,23}$/.test(uid)) throw Error('Invalid video reader')
  const { headers, wbi } = await boundAccount(tools, uid)
  const cookie = new Headers(headers).get('cookie')
  if (!cookie) throw Error('No video session')
  // Called only after each bridge has checked its exact operation and target.
  const request = (address, options) => {
    const url = new URL(address)
    if (url.origin !== api && url.origin !== 'https://comment.bilibili.com') return options
    if (url.username || url.password || url.hash || url.port) throw Error('Invalid video origin')
    const headers = new Headers(options.headers)
    headers.set('cookie', cookie)
    return { ...options, headers, redirect: 'error' }
  }
  return { request, wbi, proof: { transport_authentication: 'verified_bot' } }
}

export function checkedView(url, bvid) {
  const query = url.searchParams
  return url.origin === api && url.pathname === '/x/web-interface/wbi/view' &&
    query.size === 3 && query.get('bvid') === bvid && /^\d{1,14}$/.test(query.get('wts') ?? '') &&
    /^[a-f0-9]{32}$/.test(query.get('w_rid') ?? '')
}

export async function verifyPublicPart(apiGet, bvid, cid) {
  const view = await apiGet(api + '/x/web-interface/view?bvid=' + bvid, {}, { noCache: true })
  if (view?.code !== 0 || view.data?.bvid !== bvid || !publicVideo(view.data) ||
      (cid && !view.data.pages?.some(p => String(p.cid) === cid))) process.exit(4)
}
