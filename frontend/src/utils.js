export function parseDate(value) {
  if (!value) return null
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : date
}

export function formatTime(value) {
  const date = parseDate(value)
  if (!date) return ''
  return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
}

export function formatDateTime(value) {
  const date = parseDate(value)
  if (!date) return '—'
  return date.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

export function formatDate(value) {
  const date = parseDate(value)
  if (!date) return '—'
  return date.toLocaleDateString('zh-CN', { year: 'numeric', month: '2-digit', day: '2-digit' })
}

export function formatRelativeTime(value) {
  const date = parseDate(value)
  if (!date) return ''
  const now = new Date()
  const diff = now.getTime() - date.getTime()
  if (diff < 60_000) return '刚刚'
  if (diff < 3_600_000) return `${Math.floor(diff / 60_000)} 分钟前`
  const sameDay =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate()
  if (sameDay) return formatTime(value)
  const yesterday = new Date(now)
  yesterday.setDate(now.getDate() - 1)
  if (
    date.getFullYear() === yesterday.getFullYear() &&
    date.getMonth() === yesterday.getMonth() &&
    date.getDate() === yesterday.getDate()
  ) {
    return `昨天 ${formatTime(value)}`
  }
  if (diff < 7 * 86_400_000) return `${Math.floor(diff / 86_400_000)} 天前`
  if (date.getFullYear() === now.getFullYear()) {
    return `${date.getMonth() + 1}月${date.getDate()}日`
  }
  return `${date.getFullYear()}/${date.getMonth() + 1}/${date.getDate()}`
}

export function formatContextWindow(value) {
  const tokens = Number(value || 0)
  if (tokens >= 1_000_000) {
    return `${(tokens / 1_000_000).toFixed(1).replace(/\.0$/, '')}M`
  }
  if (tokens >= 1_024) return `${Math.round(tokens / 1_024)}K`
  return String(tokens)
}

export function formatNumber(value) {
  const number = Number(value || 0)
  if (number >= 1_000_000) return `${(number / 1_000_000).toFixed(1)}M`
  if (number >= 10_000) return `${(number / 1_000).toFixed(1)}k`
  return String(number)
}

export function initialOf(name) {
  return (name || '?').trim().charAt(0).toUpperCase()
}

export function roleLabel(role) {
  return { admin: '管理员', member: '成员', guest: '访客' }[role] || role
}

export function roleTone(role) {
  return { admin: 'accent', member: 'success', guest: 'muted' }[role] || 'muted'
}

export async function copyText(text) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    /* 回退到 execCommand */
  }
  try {
    const area = document.createElement('textarea')
    area.value = text
    area.style.position = 'fixed'
    area.style.opacity = '0'
    document.body.appendChild(area)
    area.select()
    const ok = document.execCommand('copy')
    area.remove()
    return ok
  } catch {
    return false
  }
}

export function makeClientId() {
  if (typeof crypto !== 'undefined' && crypto.randomUUID) return crypto.randomUUID()
  return `c-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

export function truncate(text, length = 80) {
  if (!text) return ''
  const clean = text.replace(/\s+/g, ' ').trim()
  return clean.length > length ? `${clean.slice(0, length)}…` : clean
}

export function applyMessageDeltas(messages, deltas) {
  if (!deltas.size) return messages
  let next = messages
  deltas.forEach((delta, id) => {
    const index = next.findIndex((item) => item.id === id)
    if (index < 0) {
      next = [
        ...next,
        {
          id,
          session_id: delta.sessionId,
          role: 'assistant',
          content: delta.content || '',
          reasoning: delta.reasoning || '',
          mode: delta.mode || 'chat',
          status: 'streaming',
          created_at: new Date().toISOString(),
          reasoningStartedAt: delta.reasoning ? Date.now() : undefined,
          reasoningLive: Boolean(delta.reasoning && !delta.content),
        },
      ]
      return
    }
    if (next === messages) next = [...messages]
    const item = next[index]
    next[index] = {
      ...item,
      content: `${item.content || ''}${delta.content || ''}`,
      reasoning: `${item.reasoning || ''}${delta.reasoning || ''}`,
      status: 'streaming',
      reasoningStartedAt:
        item.reasoningStartedAt || (delta.reasoning ? Date.now() : undefined),
      reasoningLive: Boolean(delta.reasoning && !delta.content),
    }
  })
  return next
}

export function mergeServerMessages(messages, incoming) {
  const serverById = new Map(incoming.map((item) => [item.id, item]))
  const delivered = new Set(
    incoming.map((item) => `${item.role}:${item.content || ''}`)
  )
  const mergedById = new Map()
  for (const item of messages) {
    const server = serverById.get(item.id)
    if (!server) {
      if (!item.temp || !delivered.has(`${item.role}:${item.content || ''}`)) {
        mergedById.set(item.id, item)
      }
      continue
    }
    const content =
      (server.content || '').length > (item.content || '').length
        ? server.content
        : item.content || ''
    const reasoning =
      (server.reasoning || '').length > (item.reasoning || '').length
        ? server.reasoning
        : item.reasoning || ''
    const terminal = ['complete', 'stopped', 'error'].includes(item.status)
    const status = terminal && server.status === 'streaming' ? item.status : server.status
    mergedById.set(item.id, {
      ...server,
      content,
      reasoning,
      status,
      reasoningStartedAt: item.reasoningStartedAt,
      reasoningElapsedMs: item.reasoningElapsedMs,
      reasoningLive: status === 'streaming' && Boolean(reasoning) && !content,
    })
  }
  for (const item of incoming) mergedById.set(item.id, mergedById.get(item.id) || item)
  return [...mergedById.values()].sort((a, b) => {
    if (typeof a.id === 'number' && typeof b.id === 'number') return a.id - b.id
    if (typeof a.id === 'number') return -1
    if (typeof b.id === 'number') return 1
    return 0
  })
}
