function authHeaders(token) {
  return token ? { Authorization: `Bearer ${token}` } : {}
}

async function readJson(res) {
  const data = await res.json().catch(() => ({}))
  if (!res.ok) {
    const message = data.message
    const text = typeof message === 'string'
      ? message
      : message?.[document.documentElement.lang] || message?.zh || message?.en || 'request failed'
    throw new Error(text)
  }
  return data
}

export async function fetchLoginRecords(token) {
  const res = await fetch('/api/user/security/logins', { headers: authHeaders(token) })
  const data = await readJson(res)
  return Array.isArray(data.logins) ? data.logins : []
}

export async function fetchSecuritySessions(token) {
  const res = await fetch('/api/user/security/sessions', { headers: authHeaders(token) })
  const data = await readJson(res)
  return Array.isArray(data.sessions) ? data.sessions : []
}

export async function logoutAllDevices(token) {
  const res = await fetch('/api/user/security/logout_all', {
    method: 'POST',
    headers: authHeaders(token),
  })
  return readJson(res)
}
