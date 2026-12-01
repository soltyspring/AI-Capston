import {API_ROOT} from '../apiRoot.js'
const BASE = `${API_ROOT}/console`

export class ApiError extends Error {
  constructor(message, status) { super(message); this.status = status }
}

function detailMessage(detail, status) {
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) return detail.map(item => String(item.msg || '').replace(/^Value error, /, '')).filter(Boolean).join(' ')
  if (status === 404) return '콘솔 API가 꺼져 있습니다. 백엔드를 AICAP_CONSOLE=1 로 실행해 주세요.'
  return `요청을 처리하지 못했습니다 (${status})`
}

export async function call(path, {method, body} = {}) {
  method = method || (body === undefined ? 'GET' : 'POST')
  let response
  try {
    response = await fetch(BASE + path, {
      method, credentials: 'same-origin', cache: 'no-store',
      headers: {'X-QLess-Console': '1', ...(body === undefined ? {} : {'Content-Type': 'application/json'})},
      body: body === undefined ? undefined : JSON.stringify(body),
    })
  } catch {
    throw new ApiError('콘솔 서버에 연결할 수 없습니다. 네트워크와 백엔드 실행 상태를 확인해 주세요.', 0)
  }
  let data = null
  try { data = await response.json() } catch { /* empty body */ }
  if (!response.ok) throw new ApiError(detailMessage(data?.detail, response.status), response.status)
  return data
}

export const number = value => value == null || Number.isNaN(value) ? '—' : Number(value).toLocaleString('ko-KR', {maximumFractionDigits: 1})
export const ms = value => value == null ? '—' : value >= 1000 ? `${number(value / 1000)}초` : `${number(Math.round(value))}ms`
export const when = value => value ? new Intl.DateTimeFormat('ko-KR', {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false}).format(new Date(value * 1000)) : '—'
export const date = value => value ? new Intl.DateTimeFormat('ko-KR', {year: 'numeric', month: 'long', day: 'numeric'}).format(new Date(value * 1000)) : '—'
export const duration = seconds => {
  if (seconds == null) return '—'
  const s = Math.max(0, Math.round(seconds))
  if (s < 60) return `${s}초`
  if (s < 3600) return `${Math.floor(s / 60)}분${s % 60 ? ` ${s % 60}초` : ''}`
  return `${Math.floor(s / 3600)}시간 ${Math.floor((s % 3600) / 60)}분`
}
export const HEALTH = {healthy: ['정상', 'ok'], down: ['응답 없음', 'bad'], unknown: ['확인 전', 'muted']}
export const INSTALL = {registered: '등록됨', ready: '설치 완료', failed: '설치 실패'}
export const CLUSTER = {draft: '설치 전', deploying: '설치 중', active: '운영 중', degraded: '일부 장애'}
export const SEVERITY = {critical: ['긴급', 'bad'], warning: ['주의', 'warn'], info: ['알림', 'info']}
export const ALERT_STATUS = {open: '미확인', acknowledged: '확인함', resolved: '해결됨'}
