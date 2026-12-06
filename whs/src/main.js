import { createApp, watch } from 'vue'
import './style.css'
import App from './App.vue'
import router from './router'
import i18n from './i18n'

// ---------------------------------------------------------------------------
// 统一 API 客户端：登录凭据是 HttpOnly Cookie（前端不持有 token）。
// - 剥掉组件里历史遗留的 `Authorization: Bearer session` 占位头；
// - 对写请求自动附带双提交 CSRF 头（取自可读 Cookie whs_csrf）；
// - 只对同源请求生效。
// ---------------------------------------------------------------------------
const CSRF_COOKIE = 'whs_csrf'
const CSRF_HEADER = 'X-CSRF-Token'
const SAFE_METHODS = ['GET', 'HEAD', 'OPTIONS', 'TRACE']

function readCookie(name) {
  const pattern = new RegExp('(?:^|; )' + name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '=([^;]*)')
  const matched = document.cookie.match(pattern)
  return matched ? decodeURIComponent(matched[1]) : ''
}

function isSameOrigin(url) {
  if (!/^https?:\/\//i.test(url)) return true
  try {
    return new URL(url, window.location.href).origin === window.location.origin
  } catch {
    return false
  }
}

const originalFetch = window.fetch.bind(window)
window.fetch = function authAwareFetch(input, init = {}) {
  const url = typeof input === 'string' ? input : (input && input.url) || ''
  if (!isSameOrigin(url)) return originalFetch(input, init)

  const options = { ...init }
  const headers = new Headers(options.headers || {})
  if (headers.get('Authorization') === 'Bearer session') {
    headers.delete('Authorization')
  }
  const method = String(options.method || 'GET').toUpperCase()
  if (!SAFE_METHODS.includes(method)) {
    const csrf = readCookie(CSRF_COOKIE)
    if (csrf && !headers.has(CSRF_HEADER)) headers.set(CSRF_HEADER, csrf)
  }
  options.headers = headers
  if (!options.credentials) options.credentials = 'same-origin'
  return originalFetch(input, options)
}

const app = createApp(App)
app.use(router).use(i18n)
app.mount('#app')

const locale = i18n.global.locale
document.documentElement.lang = locale.value
watch(locale, (val) => {
  document.documentElement.lang = val
})

export async function fetchBackend(url, { timeout = 5000 } = {}) {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeout)

  try {
    const response = await fetch(url, { signal: controller.signal })
    if (!response.ok) {
      throw new Error(`HTTP error! status: ${response.status}`)
    }
    return await response.json()
  } catch (error) {
    if (error.name === 'AbortError') {
      console.error('Request timed out')
    } else {
      console.error('Fetch error, URL: ' + url + ', Error:', error)
    }
    return null
  }
  finally {
    clearTimeout(timer)
  }
}
