import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react'
import api, { downloadFromApi, errorMessage } from '../api/client'
import { useAuth } from '../hooks/useAuth'
import { useChatSocket } from '../hooks/useChatSocket'
import { useToast } from './Toast'
import {
  applyMessageDeltas,
  formatRelativeTime,
  makeClientId,
  mergeServerMessages,
} from '../utils'
import Sidebar from './Sidebar'
import MessageList from './MessageList'
import Composer from './Composer'
import ConnectionBadge from './ConnectionBadge'
import ConfirmDialog from './ConfirmDialog'
import Icon from './Icons'

const SettingsPanel = lazy(() => import('./SettingsPanel'))
const AdminPanel = lazy(() => import('./AdminPanel'))
const ImportConversationModal = lazy(() => import('./ImportConversationModal'))
const DeviceDownloadModal = lazy(() => import('./DeviceDownloadModal'))
const AiSetupPanel = lazy(() => import('./AiSetupPanel'))
const MemoryPanel = lazy(() => import('./MemoryPanel'))
const PluginPanel = lazy(() => import('./PluginPanel'))

function DeferredPanel({ open, children }) {
  const [requested, setRequested] = useState(open)
  useEffect(() => {
    if (open) setRequested(true)
  }, [open])
  if (!requested) return null
  return <Suspense fallback={null}>{children}</Suspense>
}

const MODE_KEY = 'dreikanterbot_mode'

function initialMode() {
  try {
    return localStorage.getItem(MODE_KEY) === 'reasoner' ? 'reasoner' : 'chat'
  } catch {
    return 'chat'
  }
}

function decorateMessage(message) {
  if (!message || message.role !== 'assistant') return message
  return {
    ...message,
    reasoningLive: message.status === 'streaming' && Boolean(message.reasoning),
  }
}

function mergeSessions(existing, incoming) {
  const map = new Map(existing.map((item) => [item.id, item]))
  incoming.forEach((item) => map.set(item.id, item))
  return [...map.values()].sort(
    (a, b) => new Date(b.updated_at).getTime() - new Date(a.updated_at).getTime()
  )
}

export default function ChatPage({ theme, onToggleTheme }) {
  const { user, token, logout } = useAuth()
  const toast = useToast()

  const [sessions, setSessions] = useState([])
  const [sessionsLoading, setSessionsLoading] = useState(true)
  const [hasMoreSessions, setHasMoreSessions] = useState(false)
  const [sessionsLoadingMore, setSessionsLoadingMore] = useState(false)
  const [activeSessionId, setActiveSessionId] = useState(null)
  const [messages, setMessages] = useState([])
  const [messagesLoading, setMessagesLoading] = useState(false)
  const [hasMore, setHasMore] = useState(false)
  const [nextBefore, setNextBefore] = useState(null)
  const [loadingMore, setLoadingMore] = useState(false)
  const [streaming, setStreaming] = useState(false)
  const [quota, setQuota] = useState(null)
  const [mode, setMode] = useState(initialMode)
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [adminOpen, setAdminOpen] = useState(false)
  const [importOpen, setImportOpen] = useState(false)
  const [deviceOpen, setDeviceOpen] = useState(false)
  const [aiOpen, setAiOpen] = useState(false)
  const [memoryOpen, setMemoryOpen] = useState(false)
  const [pluginOpen, setPluginOpen] = useState(false)
  const [aiConfig, setAiConfig] = useState(null)
  const [plugins, setPlugins] = useState([])
  const [deleteTarget, setDeleteTarget] = useState(null)
  const [deleting, setDeleting] = useState(false)
  const [exporting, setExporting] = useState('')

  const activeSessionRef = useRef(null)
  const sessionsRef = useRef([])
  const messagesRef = useRef([])
  const streamingRef = useRef(false)
  const pendingRef = useRef(null)
  const aiWarnedRef = useRef(false)
  const manualNavRef = useRef(false)
  const deltaBufferRef = useRef(new Map())
  const deltaFrameRef = useRef(null)
  const modeRef = useRef(mode)
  const selectMode = useCallback((nextMode) => {
    modeRef.current = nextMode
    setMode(nextMode)
  }, [])

  useEffect(() => {
    modeRef.current = mode
  }, [mode])

  const flushDeltas = useCallback(() => {
    deltaFrameRef.current = null
    const deltas = deltaBufferRef.current
    deltaBufferRef.current = new Map()
    if (deltas.size) setMessages((current) => applyMessageDeltas(current, deltas))
  }, [])

  const queueDelta = useCallback(
    (event) => {
      const id = event.message_id
      const delta = deltaBufferRef.current.get(id) || {
        content: '',
        reasoning: '',
        mode: modeRef.current,
        sessionId: activeSessionRef.current,
      }
      if (event.type === 'delta') delta.content += event.content
      else delta.reasoning += event.content
      deltaBufferRef.current.set(id, delta)
      if (deltaFrameRef.current === null) requestAnimationFrame(flushDeltas)
    },
    [flushDeltas]
  )

  useEffect(
    () => () => {
      if (deltaFrameRef.current !== null) cancelAnimationFrame(deltaFrameRef.current)
      deltaBufferRef.current.clear()
    },
    []
  )

  useEffect(() => {
    activeSessionRef.current = activeSessionId
  }, [activeSessionId])
  useEffect(() => {
    sessionsRef.current = sessions
  }, [sessions])
  useEffect(() => {
    messagesRef.current = messages
  }, [messages])
  useEffect(() => {
    streamingRef.current = streaming
  }, [streaming])
  useEffect(() => {
    try {
      localStorage.setItem(MODE_KEY, mode)
    } catch {
      /* ignore */
    }
  }, [mode])

  useEffect(() => {
    const params = new URLSearchParams(window.location.search)
    if (params.get('import') === '1') {
      setImportOpen(true)
      params.delete('import')
      const query = params.toString()
      window.history.replaceState(null, '', query ? `/?${query}` : '/')
    }
  }, [])

  const activeSession = sessions.find((item) => item.id === activeSessionId)
  const title = activeSession?.title || '新对话'
  const aiReady = Boolean(
    mode === 'reasoner'
      ? aiConfig?.reasoner_ready ?? aiConfig?.configured
      : aiConfig?.chat_ready ?? aiConfig?.configured
  )
  const currentModelId =
    mode === 'reasoner' ? aiConfig?.model_reasoner : aiConfig?.model_chat
  const currentModelLabel =
    aiConfig?.presets?.find((item) => item.id === currentModelId)?.label ||
    currentModelId ||
    '选择模型'

  const refreshSessions = useCallback(
    async (silent = true) => {
      try {
        const response = await api.get('/sessions', { params: { limit: 100 } })
        setSessions((current) => mergeSessions(current, response.data))
        if (response.data.length < 100) setHasMoreSessions(false)
        return response.data
      } catch (error) {
        if (!silent) toast(errorMessage(error, '加载会话列表失败'), 'error')
        return null
      }
    },
    [toast]
  )

  const loadMoreSessions = useCallback(async () => {
    if (sessionsLoadingMore || !hasMoreSessions) return
    setSessionsLoadingMore(true)
    try {
      const response = await api.get('/sessions', {
        params: { limit: 100, offset: sessions.length },
      })
      const items = response.data || []
      setSessions((current) => mergeSessions(current, items))
      setHasMoreSessions(items.length === 100)
    } catch (error) {
      toast(errorMessage(error, '加载更多会话失败'), 'error')
    } finally {
      setSessionsLoadingMore(false)
    }
  }, [hasMoreSessions, sessions.length, sessionsLoadingMore, toast])

  const resyncSession = useCallback(
    async (sessionId) => {
      try {
        const response = await api.get(`/sessions/${sessionId}/messages`, {
          params: { limit: 100 },
        })
        if (activeSessionRef.current !== sessionId) return
        const items = response.data.items || []
        const pending = pendingRef.current
        if (pending && !pending.acked) {
          const delivered = items.some(
            (item) => item.role === 'user' && item.content === pending.content
          )
          if (!delivered) {
            toast('连接曾中断，最近一条消息可能未发送成功，请检查后重试', 'warning')
          }
        }
        pendingRef.current = null
        setMessages((current) => mergeServerMessages(current, items.map(decorateMessage)))
        setHasMore(Boolean(response.data.has_more))
        setNextBefore(response.data.next_before_id || null)
        const stillStreaming = items.some(
          (item) => item.role === 'assistant' && item.status === 'streaming'
        )
        setStreaming(stillStreaming)
        streamingRef.current = stillStreaming
        refreshSessions(true)
      } catch (error) {
        toast(errorMessage(error, '恢复会话状态失败'), 'error')
      }
    },
    [refreshSessions, toast]
  )

  const handleSocketEvent = useCallback(
    (event) => {
      switch (event.type) {
        case 'ready': {
          if (event.quota) setQuota(event.quota)
          setAiConfig((current) => ({
            ...(current || {}),
            configured: Boolean(event.ai_configured),
            chat_ready: Boolean(event.ai_ready ?? event.ai_configured),
            reasoner_ready: Boolean(event.reasoner_ready ?? event.ai_configured),
            source: event.ai_source || current?.source || 'none',
            key_hint: event.ai_key_hint || current?.key_hint || '',
            provider: event.provider || current?.provider,
            provider_reasoner: event.provider_reasoner || current?.provider_reasoner,
            provider_status: event.provider_status || current?.provider_status,
            model_chat: event.model || current?.model_chat || 'deepseek-flash',
            model_reasoner: event.model_reasoner || current?.model_reasoner || 'deepseek-v4-pro',
            context_window: event.context_window || current?.context_window || 1048576,
            max_output_tokens: event.max_output_tokens || current?.max_output_tokens,
          }))
          if ((event.ai_configured === false || event.ai_ready === false) && !aiWarnedRef.current) {
            aiWarnedRef.current = true
            setAiOpen(true)
            toast('先用对应 Provider 的 API Key 接入模型，才能开始对话', 'warning')
          }
          break
        }
        case 'quota': {
          if (event.quota) setQuota(event.quota)
          break
        }
        case 'session_created': {
          const session = event.session
          setSessions((current) => mergeSessions(current, [session]))
          setActiveSessionId(session.id)
          activeSessionRef.current = session.id
          if (session.mode) selectMode(session.mode)
          if (pendingRef.current) pendingRef.current.sessionId = session.id
          window.history.replaceState(null, '', '/')
          break
        }
        case 'user_message': {
          const message = event.message
          setMessages((current) => {
            if (event.client_id) {
              const index = current.findIndex((item) => item.clientId === event.client_id)
              if (index >= 0) {
                const next = [...current]
                next[index] = { ...message, clientId: event.client_id }
                return next
              }
            }
            if (current.some((item) => item.id === message.id)) return current
            return [...current, message]
          })
          if (pendingRef.current && event.client_id === pendingRef.current.clientId) {
            pendingRef.current.acked = true
          }
          break
        }
        case 'assistant_start': {
          const message = event.message
          setMessages((current) =>
            current.some((item) => item.id === message.id)
              ? current
              : [...current, { ...message, reasoningLive: false }]
          )
          setStreaming(true)
          streamingRef.current = true
          break
        }
        case 'reasoning_delta': {
          queueDelta(event)
          break
        }
        case 'reasoning_done': {
          flushDeltas()
          setMessages((current) =>
            current.map((item) =>
              item.id === event.message_id
                ? {
                    ...item,
                    reasoning: event.reasoning || item.reasoning,
                    reasoningLive: false,
                    reasoningElapsedMs: item.reasoningStartedAt
                      ? Date.now() - item.reasoningStartedAt
                      : item.reasoningElapsedMs,
                  }
                : item
            )
          )
          break
        }
        case 'delta': {
          queueDelta(event)
          break
        }
        case 'assistant_done': {
          flushDeltas()
          const message = event.message
          if (message) {
            setMessages((current) => {
              const existing = current.find((item) => item.id === message.id)
              const merged = {
                ...message,
                reasoningLive: false,
                reasoningStartedAt: existing?.reasoningStartedAt,
                reasoningElapsedMs: existing?.reasoningElapsedMs,
              }
              return existing
                ? current.map((item) => (item.id === message.id ? merged : item))
                : [...current, merged]
            })
          }
          setStreaming(false)
          streamingRef.current = false
          pendingRef.current = null
          refreshSessions(true)
          break
        }
        case 'ai_required': {
          setAiOpen(true)
          break
        }
        case 'error': {
          flushDeltas()
          if (event.quota) setQuota(event.quota)
          if (event.code === 'api_key_required' || event.code === 'auth_error') setAiOpen(true)
          toast(event.message || '发生未知错误', 'error')
          setMessages((current) =>
            current.map((item) =>
              item.id === event.message_id
                ? { ...item, status: 'error', reasoningLive: false }
                : item
            )
          )
          const pending = pendingRef.current
          if (pending && !pending.acked) {
            setMessages((current) =>
              current.map((item) =>
                item.temp && item.clientId === pending.clientId
                  ? { ...item, status: 'failed' }
                  : item
              )
            )
          }
          pendingRef.current = null
          setStreaming(false)
          streamingRef.current = false
          if (event.code === 'session_not_found') {
            setActiveSessionId(null)
            setMessages([])
            refreshSessions(true)
          }
          break
        }
        case 'socket_reconnected': {
          toast('实时连接已恢复', 'success')
          if (activeSessionRef.current) resyncSession(activeSessionRef.current)
          break
        }
        case 'socket_unauthorized': {
          toast('登录已过期，请重新登录', 'error')
          logout()
          break
        }
        default:
          break
      }
    },
    [flushDeltas, logout, queueDelta, refreshSessions, resyncSession, selectMode, toast]
  )

  const { status: socketStatus, send } = useChatSocket({ token, onEvent: handleSocketEvent })

  // 流式期间轮询兜底：WebSocket 抖动或断线重连后，从服务端补齐已落库内容
  useEffect(() => {
    if (!streaming || !activeSessionId) return undefined
    const timer = setInterval(async () => {
      try {
        const response = await api.get(`/sessions/${activeSessionId}/messages`, {
          params: { limit: 100 },
        })
        if (activeSessionRef.current !== activeSessionId) return
        const items = response.data.items || []
        const stillStreaming = items.some(
          (item) => item.role === 'assistant' && item.status === 'streaming'
        )
        setMessages((current) => mergeServerMessages(current, items.map(decorateMessage)))
        if (!stillStreaming) {
          setHasMore(Boolean(response.data.has_more))
          setNextBefore(response.data.next_before_id || null)
          setStreaming(false)
          streamingRef.current = false
          pendingRef.current = null
          refreshSessions()
        }
      } catch {
        /* 轮询失败静默，等待下一次 */
      }
    }, 3500)
    return () => clearInterval(timer)
  }, [streaming, activeSessionId, refreshSessions])

  const openSession = useCallback(
    async (sessionId) => {
      if (streamingRef.current) {
        toast('请先停止当前回复，再切换会话', 'warning')
        return
      }
      manualNavRef.current = true
      if (sessionId === activeSessionRef.current) {
        setSidebarOpen(false)
        return
      }
      setSidebarOpen(false)
      setActiveSessionId(sessionId)
      activeSessionRef.current = sessionId
      const summary = sessionsRef.current.find((item) => item.id === sessionId)
      if (summary?.mode) selectMode(summary.mode)
      setMessagesLoading(true)
      setMessages([])
      setHasMore(false)
      setNextBefore(null)
      pendingRef.current = null
      try {
        const response = await api.get(`/sessions/${sessionId}/messages`, {
          params: { limit: 50 },
        })
        if (activeSessionRef.current !== sessionId) return
        setMessages((response.data.items || []).map(decorateMessage))
        setHasMore(Boolean(response.data.has_more))
        setNextBefore(response.data.next_before_id || null)
      } catch (error) {
        toast(errorMessage(error, '加载消息失败'), 'error')
        setActiveSessionId(null)
        activeSessionRef.current = null
      } finally {
        setMessagesLoading(false)
      }
    },
    [selectMode, toast]
  )

  const handleNewChat = useCallback(() => {
    if (streamingRef.current) {
      toast('请先停止当前回复，再新建对话', 'warning')
      return
    }
    manualNavRef.current = true
    setSidebarOpen(false)
    setActiveSessionId(null)
    activeSessionRef.current = null
    setMessages([])
    setHasMore(false)
    setNextBefore(null)
    setMessagesLoading(false)
    pendingRef.current = null
    window.history.replaceState(null, '', '/')
  }, [toast])

  // 首次进入：拉取会话列表，默认打开最近一次会话
  useEffect(() => {
    let cancelled = false
    const boot = async () => {
      try {
        const [sessionsResponse, quotaResponse, aiResponse, pluginResponse] = await Promise.all([
          api.get('/sessions', { params: { limit: 100 } }),
          api.get('/usage/me').catch(() => null),
          api.get('/settings/ai').catch(() => null),
          api.get('/plugins').catch(() => null),
        ])
        if (cancelled) return
        setSessions((current) => mergeSessions(current, sessionsResponse.data))
        setHasMoreSessions(sessionsResponse.data.length === 100)
        if (quotaResponse) setQuota(quotaResponse.data)
        if (aiResponse?.data) {
          setAiConfig(aiResponse.data)
          if (!aiResponse.data.configured) {
            aiWarnedRef.current = true
            setAiOpen(true)
          }
        }
        if (pluginResponse?.data) setPlugins(pluginResponse.data)

        const wantNew = new URLSearchParams(window.location.search).get('new') === '1'
        if (wantNew) window.history.replaceState(null, '', '/')

        const canAutoOpen =
          !wantNew &&
          !manualNavRef.current &&
          activeSessionRef.current === null &&
          messagesRef.current.length === 0 &&
          !pendingRef.current &&
          sessionsResponse.data.length > 0

        if (canAutoOpen) {
          const target = sessionsResponse.data[0]
          const messagesResponse = await api.get(`/sessions/${target.id}/messages`, {
            params: { limit: 50 },
          })
          if (cancelled || activeSessionRef.current !== null) return
          setActiveSessionId(target.id)
          activeSessionRef.current = target.id
          if (target.mode) selectMode(target.mode)
          setMessages((messagesResponse.data.items || []).map(decorateMessage))
          setHasMore(Boolean(messagesResponse.data.has_more))
          setNextBefore(messagesResponse.data.next_before_id || null)
        }
      } catch (error) {
        if (!cancelled) toast(errorMessage(error, '初始化会话失败'), 'error')
      } finally {
        if (!cancelled) setSessionsLoading(false)
      }
    }
    boot()
    return () => {
      cancelled = true
    }
  }, [selectMode, toast])

  const closeSidebar = useCallback(() => setSidebarOpen(false), [])
  const openSettings = useCallback(() => {
    setSidebarOpen(false)
    setSettingsOpen(true)
  }, [])
  const openAdmin = useCallback(() => {
    setSidebarOpen(false)
    setAdminOpen(true)
  }, [])
  const openImport = useCallback(() => {
    setSidebarOpen(false)
    setImportOpen(true)
  }, [])
  const openDevice = useCallback(() => {
    setSidebarOpen(false)
    setDeviceOpen(true)
  }, [])
  const openMemory = useCallback(() => {
    setSidebarOpen(false)
    setMemoryOpen(true)
  }, [])
  const openPlugins = useCallback(() => {
    setSidebarOpen(false)
    setPluginOpen(true)
  }, [])
  const openAi = useCallback(() => {
    setSidebarOpen(false)
    setAiOpen(true)
  }, [])
  const closeSettings = useCallback(() => setSettingsOpen(false), [])
  const closeAdmin = useCallback(() => setAdminOpen(false), [])
  const closeImport = useCallback(() => setImportOpen(false), [])
  const closeDevice = useCallback(() => setDeviceOpen(false), [])
  const closeAi = useCallback(() => setAiOpen(false), [])
  const closeMemory = useCallback(() => setMemoryOpen(false), [])
  const closePlugins = useCallback(() => setPluginOpen(false), [])
  const cancelDelete = useCallback(() => setDeleteTarget(null), [])
  const handleAiSaved = useCallback((data) => {
    setAiConfig(data)
    setAiOpen(false)
  }, [])
  const openImportFromSettings = useCallback(() => {
    setSettingsOpen(false)
    setImportOpen(true)
  }, [])
  const openAiFromSettings = useCallback(() => {
    setSettingsOpen(false)
    setAiOpen(true)
  }, [])

  // Ctrl/Cmd + K 新建对话
  useEffect(() => {
    const handler = (event) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        handleNewChat()
      }
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [handleNewChat])

  const sendMessage = useCallback(
    (raw, attachments = []) => {
      const content = String(raw || '').trim()
      if (!content && !attachments.length) return false
      if (!aiReady) {
        setAiOpen(true)
        toast('先接入模型 API Key，才能发送消息', 'warning')
        return false
      }
      if (streamingRef.current) {
        toast('上一条回复还在生成中，请稍候', 'warning')
        return false
      }
      if (socketStatus !== 'connected') {
        toast('实时连接尚未就绪，请稍后重试', 'error')
        return false
      }
      const clientId = makeClientId()
      const tempId = `temp-${clientId}`
      const attachmentMeta = attachments.map((item) => ({
        name: item.name,
        size: item.size,
        mime: item.mime,
        text_chars: item.text_chars || (item.text ? item.text.length : 0),
      }))
      const optimistic = {
        id: tempId,
        role: 'user',
        content,
        mode,
        attachments: attachmentMeta,
        status: 'sending',
        created_at: new Date().toISOString(),
        temp: true,
        clientId,
      }
      setMessages((current) => [...current, optimistic])
      setStreaming(true)
      streamingRef.current = true
      pendingRef.current = {
        clientId,
        content,
        acked: false,
        sessionId: activeSessionRef.current,
        tempId,
      }
      const ok = send({
        type: 'chat',
        session_id: activeSessionRef.current,
        content,
        client_id: clientId,
        mode,
        attachments: attachments.map((item) => ({
          name: item.name,
          size: item.size,
          mime: item.mime,
          text: item.text || '',
        })),
      })
      if (!ok) {
        setMessages((current) => current.filter((item) => item.id !== tempId))
        setStreaming(false)
        streamingRef.current = false
        pendingRef.current = null
        toast('消息发送失败，连接已断开，请稍后重试', 'error')
        return false
      }
      return true
    },
    [aiReady, mode, send, socketStatus, toast]
  )

  const stopGeneration = useCallback(() => {
    if (!streamingRef.current) return
    const ok = send({ type: 'stop' })
    if (!ok) toast('无法停止：实时连接已断开', 'error')
  }, [send, toast])

  const changeMode = useCallback(
    (nextMode) => {
      if (nextMode !== 'chat' && nextMode !== 'reasoner') return
      if (streamingRef.current) {
        toast('请先停止当前回复，再切换模式', 'warning')
        return
      }
      selectMode(nextMode)
      if (activeSessionRef.current) {
        setSessions((current) =>
          current.map((item) =>
            item.id === activeSessionRef.current ? { ...item, mode: nextMode } : item
          )
        )
      }
    },
    [selectMode, toast]
  )

  const handleImported = useCallback(
    async (sessionId) => {
      setImportOpen(false)
      const list = await refreshSessions(true)
      const target = list?.find((item) => item.id === sessionId)
      if (target?.mode) selectMode(target.mode)
      await openSession(sessionId)
      toast('已导入 DeepSeek 对话，可以继续聊天了', 'success')
    },
    [openSession, refreshSessions, selectMode, toast]
  )

  const loadMore = useCallback(async () => {
    if (!hasMore || !nextBefore || loadingMore) return
    setLoadingMore(true)
    try {
      const response = await api.get(`/sessions/${activeSessionRef.current}/messages`, {
        params: { before_id: nextBefore, limit: 50 },
      })
      setMessages((current) => [...(response.data.items || []).map(decorateMessage), ...current])
      setHasMore(Boolean(response.data.has_more))
      setNextBefore(response.data.next_before_id || null)
    } catch (error) {
      toast(errorMessage(error, '加载更早消息失败'), 'error')
    } finally {
      setLoadingMore(false)
    }
  }, [hasMore, loadingMore, nextBefore, toast])

  const requestDelete = useCallback(
    (session) => {
      if (streamingRef.current && session.id === activeSessionRef.current) {
        toast('请先停止当前回复，再删除会话', 'warning')
        return
      }
      setDeleteTarget(session)
    },
    [toast]
  )

  const confirmDelete = useCallback(async () => {
    if (!deleteTarget) return
    setDeleting(true)
    try {
      await api.delete(`/sessions/${deleteTarget.id}`)
      setSessions((current) => current.filter((item) => item.id !== deleteTarget.id))
      if (activeSessionRef.current === deleteTarget.id) handleNewChat()
      toast('会话已删除，可在设置 → 数据 → 回收站中恢复', 'success')
      setDeleteTarget(null)
    } catch (error) {
      toast(errorMessage(error, '删除会话失败'), 'error')
    } finally {
      setDeleting(false)
    }
  }, [deleteTarget, handleNewChat, toast])

  const renameSession = useCallback(
    async (session, nextTitle) => {
      try {
        const response = await api.patch(`/sessions/${session.id}`, { title: nextTitle })
        setSessions((current) =>
          current.map((item) => (item.id === session.id ? { ...item, ...response.data } : item))
        )
        toast('会话已重命名', 'success')
      } catch (error) {
        toast(errorMessage(error, '重命名失败'), 'error')
      }
    },
    [toast]
  )

  const downloadCurrent = useCallback(
    async (format) => {
      if (!activeSessionId) return
      setExporting(format)
      try {
        await downloadFromApi(
          `/sessions/${activeSessionId}/export?format=${format}`,
          `dreikanterbot-session.${format === 'markdown' ? 'md' : 'json'}`
        )
        toast('导出已开始下载', 'success')
      } catch (error) {
        toast(errorMessage(error, '导出失败'), 'error')
      } finally {
        setExporting('')
      }
    },
    [activeSessionId, toast]
  )

  return (
    <div className="chat-app">
      <Sidebar
        sessions={sessions}
        activeId={activeSessionId}
        loading={sessionsLoading}
        hasMore={hasMoreSessions}
        loadingMore={sessionsLoadingMore}
        onLoadMore={loadMoreSessions}
        user={user}
        quota={quota}
        open={sidebarOpen}
        onClose={closeSidebar}
        onNew={handleNewChat}
        onSelect={openSession}
        onDelete={requestDelete}
        onRename={renameSession}
        onOpenSettings={openSettings}
        onOpenAdmin={openAdmin}
        onOpenImport={openImport}
        onOpenDevice={openDevice}
        onOpenMemory={openMemory}
        onOpenPlugins={openPlugins}
        onOpenAi={openAi}
        onLogout={logout}
        theme={theme}
        onToggleTheme={onToggleTheme}
        busy={streaming}
      />

      {sidebarOpen ? (
        <div className="sidebar-overlay" onClick={() => setSidebarOpen(false)} aria-hidden="true" />
      ) : null}

      <main className={`chat-main ${messages.length === 0 ? 'is-empty' : ''}`}>
        <header className="chat-header">
          <button
            className="icon-btn mobile-only"
            onClick={() => setSidebarOpen(true)}
            aria-label="打开会话列表"
          >
            <Icon name="menu" size={21} />
          </button>

          <div className="chat-title-block">
            <h1 title={title}>{title}</h1>
            <span className="chat-subtitle">
              {activeSession
                ? `${activeSession.message_count || 0} 条消息 · ${formatRelativeTime(
                    activeSession.updated_at
                  )}`
                : '开始一段新的对话'}
            </span>
          </div>

          <div className="header-actions">
            <ConnectionBadge status={socketStatus} />
            <button
              className={`model-chip ${aiReady ? '' : 'warn'}`}
              onClick={() => setAiOpen(true)}
              title={`${aiReady ? '当前模型' : '尚未接入模型'} · ${currentModelLabel}`}
            >
              <span className="model-chip-dot" />
              <span>{currentModelLabel}</span>
            </button>
            <details className="more-menu">
              <summary className="icon-btn" title="更多" aria-label="更多">
                <Icon name="dots" size={19} />
              </summary>
              <div className="menu-panel menu-panel-right">
                <button onClick={() => setMemoryOpen(true)}>
                  <Icon name="memory" size={15} /> 记忆库
                </button>
                <button onClick={() => setPluginOpen(true)}>
                  <Icon name="plug" size={15} /> 插件
                </button>
                <button onClick={() => setImportOpen(true)}>
                  <Icon name="upload" size={15} /> 导入对话
                </button>
                <button onClick={() => setDeviceOpen(true)}>
                  <Icon name="download" size={15} /> 下载与设备
                </button>
                {activeSessionId ? (
                  <>
                    <div className="menu-divider" />
                    <button
                      onClick={(event) => {
                        event.currentTarget.closest('details')?.removeAttribute('open')
                        downloadCurrent('markdown')
                      }}
                    >
                      <Icon name="fileText" size={15} /> 导出 Markdown
                    </button>
                    <button
                      onClick={(event) => {
                        event.currentTarget.closest('details')?.removeAttribute('open')
                        downloadCurrent('json')
                      }}
                    >
                      <Icon name="database" size={15} /> 导出 JSON
                    </button>
                  </>
                ) : null}
                {user?.role === 'admin' ? (
                  <>
                    <div className="menu-divider" />
                    <button onClick={() => setAdminOpen(true)}>
                      <Icon name="shield" size={15} /> 管理控制台
                    </button>
                  </>
                ) : null}
              </div>
            </details>
            <button
              className="icon-btn"
              onClick={() => setSettingsOpen(true)}
              title="设置"
              aria-label="设置"
            >
              <Icon name="settings" size={18} />
            </button>
          </div>
        </header>

        <MessageList
          key={activeSessionId || 'new'}
          messages={messages}
          loading={messagesLoading}
          hasMore={hasMore}
          loadingMore={loadingMore}
          onLoadMore={loadMore}
          streaming={streaming}
          username={user?.username}
          onSuggestion={sendMessage}
          onImport={openImport}
          onDevice={openDevice}
          onMemory={openMemory}
          onPlugin={openPlugins}
          aiReady={aiReady}
          onOpenAi={openAi}
        />

        <Composer
          onSend={sendMessage}
          onStop={stopGeneration}
          streaming={streaming}
          connectionStatus={socketStatus}
          quota={quota}
          mode={mode}
          onModeChange={changeMode}
          aiReady={aiReady}
          onOpenAi={openAi}
          plugins={plugins}
          contextWindow={aiConfig?.context_window || 1048576}
          showKeyNotice={messages.length > 0}
        />
      </main>

      <DeferredPanel open={settingsOpen}>
        <SettingsPanel
          open={settingsOpen}
          onClose={closeSettings}
          user={user}
          quota={quota}
          onQuotaRefresh={setQuota}
          theme={theme}
          onToggleTheme={onToggleTheme}
          onSessionsChanged={refreshSessions}
          onOpenImport={openImportFromSettings}
          onOpenAi={openAiFromSettings}
          aiConfig={aiConfig}
          onAiSaved={setAiConfig}
        />
      </DeferredPanel>

      <DeferredPanel open={aiOpen}>
        <AiSetupPanel open={aiOpen} onClose={closeAi} onSaved={handleAiSaved} />
      </DeferredPanel>

      <DeferredPanel open={memoryOpen}>
        <MemoryPanel open={memoryOpen} onClose={closeMemory} />
      </DeferredPanel>

      <DeferredPanel open={pluginOpen}>
        <PluginPanel open={pluginOpen} onClose={closePlugins} onChanged={setPlugins} />
      </DeferredPanel>

      <DeferredPanel open={adminOpen}>
        <AdminPanel open={adminOpen} onClose={closeAdmin} currentUser={user} />
      </DeferredPanel>

      <DeferredPanel open={importOpen}>
        <ImportConversationModal
          open={importOpen}
          onClose={closeImport}
          onImported={handleImported}
        />
      </DeferredPanel>

      <DeferredPanel open={deviceOpen}>
        <DeviceDownloadModal open={deviceOpen} onClose={closeDevice} />
      </DeferredPanel>

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title="删除会话"
        message={`确定删除「${deleteTarget?.title || ''}」吗？删除后可在设置 → 数据 → 回收站中恢复。`}
        confirmText="确认删除"
        danger
        loading={deleting}
        onConfirm={confirmDelete}
        onCancel={cancelDelete}
      />

      {exporting ? (
        <div className="export-indicator">
          <span className="spinner spinner-sm" /> 正在导出…
        </div>
      ) : null}
    </div>
  )
}
