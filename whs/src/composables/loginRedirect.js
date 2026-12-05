/**
 * 登录跳转：记录用户被要求登录时所在的页面，登录后回到原处。
 * 只接受站内绝对路径，防止 ?redirect= 被拿来做开放重定向。
 */

export function safeRedirect(value, fallback = '/') {
  const path = String(value || '')
  if (!path.startsWith('/') || path.startsWith('//')) return fallback
  if (path.startsWith('/login')) return fallback
  return path
}

export function loginLocation(route, fallback = '/') {
  const current = route && route.fullPath ? String(route.fullPath) : ''
  if (!current || current.startsWith('/login')) return { path: '/login' }
  return { path: '/login', query: { redirect: current } }
}
