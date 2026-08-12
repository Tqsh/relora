import type {
  AppSettings,
  AskRun,
  Chat,
  CursorPage,
  EventEnvelope,
  Message,
  SearchFilters,
  SearchRun,
  SetupStatus,
  SyncStatus,
  TelegramStatus,
  TodayItem,
  TodayResponse,
} from './types'

const API_BASE = (import.meta.env.VITE_API_BASE || '/api/v1').replace(/\/$/, '')
const attachmentContentUrl = (id: string | number) => `${API_BASE}/attachments/${encodeURIComponent(String(id))}/content`
let csrfToken = sessionStorage.getItem('relora-csrf-token') || ''

const csrfFromCookie = () => {
  const match = document.cookie.match(/(?:^|;\s*)(?:csrf_token|relora_csrf)=([^;]+)/)
  return match?.[1] ? decodeURIComponent(match[1]) : ''
}

const rememberCsrf = (payload: unknown) => {
  if (payload && typeof payload === 'object' && 'csrf_token' in payload) {
    const token = (payload as { csrf_token?: unknown }).csrf_token
    if (typeof token === 'string' && token) {
      csrfToken = token
      sessionStorage.setItem('relora-csrf-token', token)
    }
  }
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly detail?: unknown,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

type RequestOptions = Omit<RequestInit, 'body'> & { body?: unknown }

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const headers = new Headers(options.headers)
  if (options.body !== undefined) headers.set('Content-Type', 'application/json')
  headers.set('Accept', 'application/json')
  const requestCsrf = csrfToken || csrfFromCookie()
  if (requestCsrf && options.method && !['GET', 'HEAD', 'OPTIONS'].includes(options.method.toUpperCase())) {
    headers.set('X-CSRF-Token', requestCsrf)
  }

  const response = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers,
    credentials: 'include',
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
  })

  if (!response.ok) {
    let detail: unknown
    try { detail = await response.json() } catch { detail = await response.text() }
    const message = typeof detail === 'object' && detail && 'detail' in detail
      ? String((detail as { detail: unknown }).detail)
      : `请求失败（${response.status}）`
    throw new ApiError(message, response.status, detail)
  }
  if (response.status === 204) return undefined as T
  const payload = await response.json() as T
  rememberCsrf(payload)
  return payload
}

const queryString = (params: Record<string, unknown>) => {
  const query = new URLSearchParams()
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== '') query.set(key, String(value))
  })
  const value = query.toString()
  return value ? `?${value}` : ''
}

type WireMessage = Record<string, unknown>
type WirePage = { items?: WireMessage[]; next_cursor?: string | null; coverage?: CursorPage<Message>['coverage'] }

const normalizeMessage = (wire: WireMessage): Message => {
  const media = wire.media && typeof wire.media === 'object' ? wire.media as Record<string, unknown> : {}
  const mediaKind = typeof wire.media_kind === 'string' ? wire.media_kind : undefined
  const wireAttachments = Array.isArray(wire.attachments) ? wire.attachments : []
  const attachment = wireAttachments.length
    ? wireAttachments.map((raw, index) => {
        const value = raw && typeof raw === 'object' ? raw as Record<string, unknown> : {}
        const localId = value.local_attachment_id ?? value.id
        return {
          id: String(localId ?? `${wire.id}-attachment-${index}`),
          cache_id: localId == null ? null : String(localId),
          kind: String(value.kind ?? value.media_kind ?? 'file'),
          name: value.name == null && value.file_name == null ? null : String(value.name ?? value.file_name),
          mime_type: value.mime_type == null ? null : String(value.mime_type),
          size: typeof value.size === 'number' ? value.size : typeof value.size_bytes === 'number' ? value.size_bytes : null,
          cached: Boolean(value.cached ?? value.local_path),
          url: Boolean(value.cached ?? value.local_path) && localId != null ? attachmentContentUrl(String(localId)) : null,
        }
      })
    : mediaKind ? [{
        id: String(media.local_attachment_id ?? `${wire.id}-media`),
        cache_id: media.local_attachment_id == null ? null : String(media.local_attachment_id),
        kind: mediaKind,
        name: typeof media.name === 'string' ? media.name : typeof media.file_name === 'string' ? media.file_name : null,
        mime_type: typeof media.mime_type === 'string' ? media.mime_type : null,
        size: typeof media.size === 'number' ? media.size : typeof media.size_bytes === 'number' ? media.size_bytes : null,
        cached: Boolean(media.cached ?? media.local_path),
        url: Boolean(media.cached ?? media.local_path) && media.local_attachment_id != null
          ? attachmentContentUrl(String(media.local_attachment_id))
          : null,
      }] : []
  return {
    id: String(wire.id ?? ''),
    telegram_message_id: typeof wire.telegram_message_id === 'number' ? wire.telegram_message_id : undefined,
    chat_id: String(wire.chat_id ?? ''),
    chat_title: typeof wire.chat_title === 'string' ? wire.chat_title : '',
    sender_id: wire.sender_id == null ? null : String(wire.sender_id),
    sender_name: typeof wire.sender_name === 'string' && wire.sender_name ? wire.sender_name : '未知发送者',
    text: typeof wire.text === 'string' ? wire.text : '',
    sent_at: String(wire.sent_at ?? new Date(0).toISOString()),
    outgoing: Boolean(wire.outgoing),
    edited: Boolean(wire.edited_at),
    deleted: Boolean(wire.deleted_at),
    reply_to_id: wire.reply_to_message_id == null ? null : String(wire.reply_to_message_id),
    source: typeof wire.source === 'string' ? wire.source : undefined,
    attachments: attachment,
  }
}

const normalizeMessagePage = (wire: WirePage): CursorPage<Message> => ({
  items: (wire.items ?? []).map(normalizeMessage),
  next_cursor: wire.next_cursor ?? null,
  coverage: wire.coverage ?? { mode: 'cache', complete: false, scanned_messages: 0, cached_messages: 0, remote_messages: 0, requested_time_range: null, actual_time_range: null, remaining_cursor: null, limitations: [] },
})

const fallbackCoverage = (mode: string): CursorPage<Message>['coverage'] => ({
  mode, complete: false, scanned_messages: 0, cached_messages: 0, remote_messages: 0,
  requested_time_range: null, actual_time_range: null, remaining_cursor: null, limitations: [],
})

const normalizeChat = (wire: Record<string, unknown>): Chat => ({
  id: String(wire.id ?? ''),
  telegram_peer_id: wire.peer_id == null ? undefined : String(wire.peer_id),
  title: typeof wire.title === 'string' && wire.title ? wire.title : '未命名聊天',
  username: typeof wire.username === 'string' ? wire.username : null,
  kind: String(wire.kind ?? 'unknown'),
  unread_count: typeof wire.unread_count === 'number' ? wire.unread_count : 0,
  muted: Boolean(wire.muted), archived: Boolean(wire.archived), pinned: Boolean(wire.pinned),
  updated_at: wire.last_message_at == null ? null : String(wire.last_message_at),
})

const normalizeToday = (wire: Record<string, unknown>): TodayResponse => {
  const labels: Record<string, string> = { needs_reply: '等待你的回复', important_updates: '重要动态', files_links: '文件与链接', topics: '今日话题' }
  const normalizeItem = (raw: unknown, key: string, index: number): TodayItem => {
      const payload = raw && typeof raw === 'object' ? raw as Record<string, unknown> : {}
      if (!payload.message && payload.chat_id != null) {
        const rawAttachment = payload.attachment && typeof payload.attachment === 'object' ? payload.attachment as Record<string, unknown> : null
        return {
          id: String(payload.id ?? `${key}:${payload.message_id ?? index}`),
          title: String(payload.title ?? payload.summary ?? payload.chat_title ?? '新消息'),
          summary: payload.summary == null ? null : String(payload.summary),
          chat_id: String(payload.chat_id),
          chat_title: String(payload.chat_title ?? '聊天'),
          sender_name: payload.sender_name == null ? null : String(payload.sender_name),
          sent_at: String(payload.sent_at ?? new Date(0).toISOString()),
          message_id: payload.message_id == null ? null : String(payload.message_id),
          attachment: rawAttachment ? {
            id: String(rawAttachment.id ?? `${payload.message_id ?? index}-media`),
            kind: String(rawAttachment.kind ?? rawAttachment.media_kind ?? rawAttachment.type ?? 'file'),
            name: rawAttachment.name == null && rawAttachment.file_name == null ? null : String(rawAttachment.name ?? rawAttachment.file_name),
            mime_type: rawAttachment.mime_type == null ? null : String(rawAttachment.mime_type),
            size: typeof rawAttachment.size === 'number' ? rawAttachment.size : typeof rawAttachment.size_bytes === 'number' ? rawAttachment.size_bytes : null,
            cached: Boolean(rawAttachment.cached),
          } : null,
        }
      }
      const message = normalizeMessage((payload.message && typeof payload.message === 'object' ? payload.message : payload) as WireMessage)
      return {
        id: `${key}:${message.id || index}`,
        title: message.attachments[0]?.name || message.text || message.chat_title || '新消息',
        summary: message.text || null,
        chat_id: message.chat_id,
        chat_title: message.chat_title || '聊天',
        sender_name: message.sender_name,
        sent_at: message.sent_at,
        message_id: message.id,
        attachment: message.attachments[0] ?? null,
      }
  }
  const rawSections = wire.sections
  const sectionEntries: Array<[string, string, unknown[]]> = Array.isArray(rawSections)
    ? rawSections.map((raw, index) => {
        const section = raw && typeof raw === 'object' ? raw as Record<string, unknown> : {}
        const key = String(section.key ?? index)
        return [key, String(section.title ?? labels[key] ?? key), Array.isArray(section.items) ? section.items : []]
      })
    : rawSections && typeof rawSections === 'object'
      ? Object.entries(rawSections as Record<string, unknown>).map(([key, items]) => [key, labels[key] ?? key, Array.isArray(items) ? items : []])
      : []
  const sections = sectionEntries.map(([key, title, rawItems]) => ({
    key,
    title,
    items: rawItems.map((item, index) => normalizeItem(item, key, index)),
  }))
  return { date: String(wire.date ?? ''), sections, coverage: (wire.coverage as TodayResponse['coverage']) ?? fallbackCoverage('today_window') }
}

const normalizeSearchRun = (wire: Record<string, unknown>): SearchRun => ({
  id: String(wire.id ?? ''),
  query: String(wire.query ?? ''),
  status: String(wire.status ?? 'running') === 'complete' ? 'completed' : String(wire.status ?? 'running'),
  results: (Array.isArray(wire.results) ? wire.results : []).map((item) => {
    const value = item as WireMessage
    const message = normalizeMessage(value)
    const origin = value.origin === 'telegram' ? 'telegram' : value.origin === 'both' ? 'both' : 'local'
    return { id: message.id, message, origin, score: typeof value.score === 'number' ? value.score : undefined }
  }),
  coverage: wire.coverage as SearchRun['coverage'],
  error: typeof wire.error === 'string' ? wire.error : null,
})

const normalizeAskRun = (wire: Record<string, unknown>): AskRun => {
  const answer = wire.answer && typeof wire.answer === 'object' ? wire.answer as Record<string, unknown> : {}
  const evidence = (Array.isArray(wire.evidence) ? wire.evidence : []).map((raw) => {
    const value = raw as Record<string, unknown>
    const message = value.message && typeof value.message === 'object' ? normalizeMessage(value.message as WireMessage) : null
    return {
      id: `message:${String(value.message_id ?? message?.id ?? '')}`, message_id: String(value.message_id ?? message?.id ?? ''), chat_id: message?.chat_id ?? '',
      chat_title: message?.chat_title || '聊天', sender_name: message?.sender_name || '未知发送者', sent_at: message?.sent_at || new Date(0).toISOString(),
      excerpt: typeof value.quote === 'string' ? value.quote : message?.text ?? '', deleted: Boolean(value.deleted),
    }
  })
  const rawClaims = Array.isArray(answer.claims) ? answer.claims : []
  return {
    id: String(wire.id ?? ''), question: String(wire.question ?? ''), status: String(wire.status ?? 'running') === 'complete' ? 'completed' : String(wire.status ?? 'running'),
    answer: typeof answer.answer === 'string' ? answer.answer : typeof answer.text === 'string' ? answer.text : null,
    claims: rawClaims.map((raw, index) => {
      const claim = raw as Record<string, unknown>
      return { id: String(claim.id ?? index), text: String(claim.text ?? claim.claim ?? ''), evidence_ids: Array.isArray(claim.evidence_ids) ? claim.evidence_ids.map(String) : [] }
    }),
    evidence,
    coverage: wire.coverage as AskRun['coverage'],
    progress: typeof wire.progress === 'number' ? wire.progress : undefined,
    progress_label: typeof wire.progress_label === 'string' ? wire.progress_label : undefined,
    error: typeof wire.error === 'string' ? wire.error : null,
  }
}

export const api = {
  setupStatus: async () => {
    const wire = await request<Record<string, unknown>>('/setup/status')
    return {
      setup_required: Boolean(wire.setup_required ?? wire.requires_setup),
      admin_configured: Boolean(wire.admin_configured ?? !(wire.setup_required ?? wire.requires_setup)),
      authenticated: Boolean(wire.authenticated),
      telegram_configured: Boolean(wire.telegram_configured),
      telegram_authorized: Boolean(wire.telegram_authorized),
      ai_enabled: Boolean(wire.ai_enabled),
    } satisfies SetupStatus
  },
  sessionStatus: () => request<{ authenticated: boolean; username?: string; csrf_token?: string }>('/auth/session'),
  createAdmin: (password: string) => request<{ authenticated: boolean; csrf_token?: string }>('/setup/admin', { method: 'POST', body: { username: 'admin', password } }),
  login: (password: string) => request<{ authenticated: boolean; csrf_token?: string }>('/auth/session', { method: 'POST', body: { username: 'admin', password } }),
  logout: async () => { await request<void>('/auth/logout', { method: 'POST' }); csrfToken = ''; sessionStorage.removeItem('relora-csrf-token') },

  telegramStatus: () => request<TelegramStatus>('/telegram/status'),
  sendTelegramCode: (phone: string) => request<{ phone_code_hash?: string }>('/telegram/login/code', { method: 'POST', body: { phone } }),
  verifyTelegramCode: (_phone: string, code: string, _phoneCodeHash?: string) => request<TelegramStatus>('/telegram/login/verify', {
    method: 'POST', body: { code },
  }),
  verifyTelegramPassword: (password: string) => request<TelegramStatus>('/telegram/login/2fa', { method: 'POST', body: { password } }),

  getToday: () => request<Record<string, unknown>>('/today').then(normalizeToday),
  getChats: async (cursor?: string, limit = 50) => {
    const wire = await request<{ items?: Array<Record<string, unknown>>; next_cursor?: string | null; coverage?: CursorPage<Chat>['coverage'] }>(`/chats${queryString({ cursor, limit })}`)
    return { items: (wire.items ?? []).map(normalizeChat), next_cursor: wire.next_cursor ?? null, coverage: wire.coverage ?? fallbackCoverage('dialogs') }
  },
  getMessages: async (chatId: string, cursor?: string, limit = 50) => normalizeMessagePage(await request<WirePage>(
    `/chats/${encodeURIComponent(chatId)}/messages${queryString({ cursor, limit })}`,
  )),
  hydrateChat: (chatId: string, payload: { direction: 'latest' | 'older' | 'context'; cursor?: string; message_id?: string; limit?: number }) => {
    const numeric = (value?: string) => value && /^\d+$/.test(value) ? Number(value) : undefined
    return request<WirePage>(`/chats/${encodeURIComponent(chatId)}/hydrate`, {
      method: 'POST',
      body: {
        mode: payload.direction === 'older' ? 'before' : payload.direction,
        before_message_id: payload.direction === 'older' ? numeric(payload.cursor) : undefined,
        local_message_id: payload.direction === 'context' ? numeric(payload.message_id) : undefined,
        limit: payload.limit ?? 50,
      },
    }).then(normalizeMessagePage)
  },

  createSearchRun: (query: string, filters: SearchFilters) => request<Record<string, unknown>>('/search/runs', {
    method: 'POST', body: { query, filters, remote_limit: filters.remote_limit },
  }).then(normalizeSearchRun),
  getSearchRun: (runId: string) => request<Record<string, unknown>>(`/search/runs/${encodeURIComponent(runId)}`).then(normalizeSearchRun),

  createAskRun: (payload: {
    question: string
    chat_id?: string | null
    start?: string | null
    end?: string | null
    max_scan_messages?: number
    llm_batch_messages?: number
  }) => request<Record<string, unknown>>('/ask/runs', { method: 'POST', body: payload }).then(normalizeAskRun),
  getAskRun: (runId: string) => request<Record<string, unknown>>(`/ask/runs/${encodeURIComponent(runId)}`).then(normalizeAskRun),
  continueAskRun: (runId: string) => request<Record<string, unknown>>(`/ask/runs/${encodeURIComponent(runId)}/continue`, { method: 'POST' }).then(normalizeAskRun),

  getSyncStatus: async () => {
    const wire = await request<Record<string, unknown>>('/sync/status')
    const telegram = wire.telegram && typeof wire.telegram === 'object' ? wire.telegram as Record<string, unknown> : {}
    return {
      state: telegram.connected ? 'idle' : 'offline',
      last_synced_at: typeof wire.last_synced_at === 'string' ? wire.last_synced_at : null,
      queued_jobs: Number(wire.queued_jobs ?? wire.pending_jobs ?? 0),
      cached_messages: Number(wire.cached_messages ?? wire.cached_message_count ?? 0),
      cache_size_bytes: Number(wire.cache_size_bytes ?? 0),
      telegram_connected: Boolean(telegram.connected),
      detail: typeof wire.detail === 'string' ? wire.detail : null,
    } satisfies SyncStatus
  },
  retrySync: () => request<void>('/sync/retry', { method: 'POST' }),
  getSettings: () => request<AppSettings>('/settings'),
  updateSettings: (settings: Partial<AppSettings>) => request<AppSettings>('/settings', { method: 'PATCH', body: settings }),
  clearCache: (payload: { chat_id?: string; start?: string; end?: string; attachments_only?: boolean }) =>
    request<{ deleted_messages?: number; reclaimed_bytes?: number }>('/cache/clear', { method: 'POST', body: payload }),
  cacheAttachment: (id: string) => request<{ id: number | string; cached: boolean; content_url?: string }>(`/attachments/${encodeURIComponent(id)}/cache`, { method: 'POST' }),
  attachmentContentUrl,
}

export interface StreamHandle { close: () => void }

export function openEventStream<T = unknown>(
  path: string,
  onEvent: (event: EventEnvelope<T>) => void,
  onConnection?: (connected: boolean) => void,
): StreamHandle {
  let closed = false
  let source: EventSource | null = null
  let retryTimer: number | undefined
  let retry = 1000

  const connect = () => {
    if (closed) return
    source = new EventSource(`${API_BASE}${path}`, { withCredentials: true })
    source.onopen = () => { retry = 1000; onConnection?.(true) }
    const handleMessage = (message: MessageEvent<string>, namedType = 'message') => {
      try {
        const parsed = JSON.parse(message.data) as EventEnvelope<T> | T
        if (parsed && typeof parsed === 'object' && 'type' in parsed) onEvent(parsed as EventEnvelope<T>)
        else onEvent({ type: namedType, data: parsed as T })
      } catch { /* heartbeat or malformed event */ }
    }
    source.onmessage = (message) => handleMessage(message)
    const namedEvents = [
      'search.started', 'search.local', 'search.remote', 'search.complete', 'search.failed',
      'ask.started', 'ask.hydrating', 'ask.indexing', 'ask.batch', 'ask.partial', 'ask.complete', 'ask.failed',
      'sync.status', 'sync.complete', 'cache.invalidated', 'today.updated', 'message.created', 'message.edited', 'message.deleted',
    ]
    namedEvents.forEach((type) => source?.addEventListener(type, (event) => handleMessage(event as MessageEvent<string>, type)))
    source.onerror = () => {
      onConnection?.(false)
      source?.close()
      if (!closed) {
        retryTimer = window.setTimeout(connect, retry)
        retry = Math.min(retry * 2, 15_000)
      }
    }
  }
  connect()
  return {
    close: () => {
      closed = true
      source?.close()
      if (retryTimer) window.clearTimeout(retryTimer)
    },
  }
}

export { API_BASE }
