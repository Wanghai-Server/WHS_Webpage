/**
 * 官网 AI 接口封装：状态、账号、SSE 流式提问、取消。
 *
 * 浏览器只访问本站 /api/ai/*，不直连 GamesAI 的 WebSocket。
 */
import i18n from '../../i18n'

export class AiApiError extends Error {
  constructor(code, message, retryable = false, status = 0) {
    super(message || code)
    this.name = 'AiApiError'
    this.code = code || 'ai_failed'
    this.retryable = retryable
    this.status = status
  }
}

function authHeaders(token, extra = {}) {
  return {
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
    ...extra,
  }
}

/** 后端错误消息是 {zh, en}，按当前界面语言取一条；字符串原样返回。 */
export function localMessage(data) {
  const message = data && data.message
  if (!message) return ''
  if (typeof message === 'string') return message
  const locale = i18n.global.locale.value
  return message[locale] || message.zh || message.en || ''
}

async function readError(res) {
  const data = await res.json().catch(() => ({}))
  return new AiApiError(data.code, localMessage(data), false, res.status)
}

/**
 * AI 服务状态：登录后返回完整状态，匿名只返回 {enabled, available}。
 * 带上 token 才能拿到完整状态；401/403 由调用方按未登录处理。
 */
export async function fetchAiStatus(token, signal) {
  const res = await fetch('/api/ai/status', {
    headers: authHeaders(token),
    signal,
  })
  if (!res.ok) throw await readError(res)
  return res.json()
}

/** 当前用户的 MC 账号（与工程管理同一个接口）。 */
export async function fetchAiAccounts(token) {
  const res = await fetch('/api/projects/accounts', { headers: authHeaders(token) })
  if (!res.ok) throw await readError(res)
  const data = await res.json().catch(() => ({}))
  return {
    accounts: Array.isArray(data.accounts) ? data.accounts : [],
    default: data.default || '',
  }
}

/** 当前游戏账号的 AI 会话（hub 每账号一条，内含多轮对话）。 */
export async function fetchAiSession(token, account, signal) {
  const query = encodeURIComponent(account || '')
  const res = await fetch(`/api/ai/sessions?account=${query}`, {
    headers: authHeaders(token),
    signal,
  })
  if (!res.ok) throw await readError(res)
  return res.json()
}

function parseFrame(chunk, onEvent) {
  let event = 'message'
  const dataLines = []
  for (const line of chunk.split('\n')) {
    if (line.startsWith('event:')) event = line.slice(6).trim()
    else if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart())
  }
  if (!dataLines.length) return
  let data
  try {
    data = JSON.parse(dataLines.join('\n'))
  } catch {
    return
  }
  onEvent(event, data)
}

/**
 * 发起一次流式提问。
 *
 * @param {object} options
 * @param {string} options.token 登录 token
 * @param {string} options.chatId 前端生成的本轮 id，用于取消
 * @param {string} options.account 选择的游戏账号
 * @param {string} options.content 问题
 * @param {AbortSignal} options.signal 用于中途停止
 * @param {(event: string, data: object) => void} options.onEvent SSE 事件回调
 */
export async function streamAiChat({ token, chatId, account, content, signal, onEvent }) {
  const res = await fetch('/api/ai/chat', {
    method: 'POST',
    headers: authHeaders(token, {
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
    }),
    body: JSON.stringify({ chat_id: chatId, account, content }),
    signal,
  })

  if (!res.ok || !res.body) throw await readError(res)

  const reader = res.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  try {
    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      let index
      while ((index = buffer.indexOf('\n\n')) >= 0) {
        parseFrame(buffer.slice(0, index), onEvent)
        buffer = buffer.slice(index + 2)
      }
    }
    if (buffer.trim()) parseFrame(buffer, onEvent)
  } finally {
    reader.releaseLock?.()
  }
}

/** 取消当前用户自己发起的一轮。 */
export async function cancelAiChat(token, chatId) {
  const res = await fetch('/api/ai/cancel', {
    method: 'POST',
    headers: authHeaders(token, { 'Content-Type': 'application/json' }),
    body: JSON.stringify({ chat_id: chatId }),
  })
  if (!res.ok) throw await readError(res)
  return res.json().catch(() => ({ ok: true }))
}
