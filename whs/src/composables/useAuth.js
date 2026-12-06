import { reactive } from 'vue'
import i18n from '../i18n'
import { useTips } from './useTips'

// 登录态：凭据只保存在后端下发的 HttpOnly Cookie（whs_token）中，前端不再持有 token。
// `state.token` 仅作为“已登录”的布尔标记（值固定为 SENTINEL），供现有组件做条件渲染；
// main.js 的全局 fetch 拦截器会把由它拼出的伪 Authorization 头剥掉。
const SENTINEL = 'session'

function readCachedUser() {
  try {
    return JSON.parse(localStorage.getItem('user') || 'null')
  } catch {
    return null
  }
}

// 兼容旧版本：删除历史遗留的明文 token
localStorage.removeItem('token')
const cachedUser = readCachedUser()

const state = reactive({
  token: cachedUser ? SENTINEL : '',
  user: cachedUser,
})

// 并行 fetchMe 合并：同一时刻只发一个 /api/user/me 请求。
let mePromise = null

// 后端错误消息结构 {zh, en}，按当前界面语言取一条
function localMessage(data) {
  const m = data && data.message
  if (!m) return ''
  const loc = i18n.global.locale.value
  return m[loc] || m.zh || m.en || ''
}

export function useAuth() {
  // 登录/注册成功后调用：凭据由响应里的 Set-Cookie 写入，这里只更新用户态。
  function setAuth(user) {
    state.user = user || null
    state.token = state.user ? SENTINEL : ''
    if (state.user) {
      localStorage.setItem('user', JSON.stringify(state.user))
    } else {
      localStorage.removeItem('user')
    }
  }

  function updateUser(user) {
    setAuth(user)
  }

  function clearAuth() {
    state.token = ''
    state.user = null
    localStorage.removeItem('user')
    localStorage.removeItem('token')
  }

  function isLoggedIn() {
    return !!state.user || !!state.token
  }

  // 退出登录：通知服务端吊销会话（递增 token_version）后清空本地状态。
  async function logout() {
    try {
      await fetch('/api/user/logout', { method: 'POST' })
    } catch {
      // 网络异常也要清空本地状态
    }
    clearAuth()
  }

  // 用 Cookie 向后端拉取最新用户信息（登录后刷新头像等）
  async function fetchMe() {
    if (!state.token && !state.user) return null
    if (!mePromise) {
      mePromise = (async () => {
        try {
          const res = await fetch('/api/user/me')
          if (!res.ok) {
            // 账号被封禁 / 锁定：后端返回 403 + 错误码，统一用 tips 提示后登出
            const data = await res.json().catch(() => ({}))
            if (
              res.status === 403 &&
              (data.code === 'account_banned' || data.code === 'account_locked')
            ) {
              const { showTip } = useTips()
              showTip('error', localMessage(data) || i18n.global.t('auth.request_failed'))
            }
            clearAuth()
            return null
          }
          const user = await res.json()
          updateUser(user)
          return user
        } catch {
          return null
        } finally {
          mePromise = null
        }
      })()
    }
    return mePromise
  }

  return { state, setAuth, updateUser, clearAuth, isLoggedIn, fetchMe, logout }
}
