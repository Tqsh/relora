import type {
  AppSettings,
  AppSettingsUpdate,
  AgentLogItem,
  AgentRun,
  AgentSession,
  AskActivity,
  Chat,
  CursorPage,
  EventEnvelope,
  Message,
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

const errorMessage = (detail: unknown, status: number) => {
  if (typeof detail === 'string' && detail) return detail
  if (detail && typeof detail === 'object' && 'detail' in detail) {
    const value = (detail as { detail: unknown }).detail
    if (typeof value === 'string') return value
    if (Array.isArray(value)) {
      const messages = value
        .map((item) => item && typeof item === 'object' && 'msg' in item ? String(item.msg) : '')
        .filter(Boolean)
      if (messages.length) return messages.join('；')
    }
  }
  return `请求失败（${status}）`
}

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
    throw new ApiError(errorMessage(detail, response.status), response.status, detail)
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

const objectValue = (value: unknown): Record<string, unknown> => value && typeof value === 'object'
  ? value as Record<string, unknown>
  : {}

const stringValue = (...values: unknown[]) => {
  const value = values.find((item) => typeof item === 'string' && item.trim())
  return typeof value === 'string' ? value : ''
}

const finiteNumber = (...values: unknown[]) => {
  const value = values.find((item) => typeof item === 'number' && Number.isFinite(item))
  return typeof value === 'number' ? value : null
}

const stringList = (value: unknown): string[] => Array.isArray(value) ? value.map(String) : []

const phaseLabel = (phase: string) => ({
  queued: '任务已加入队列', planning: '正在分析问题', retrieving: '正在查找 Telegram 信息',
  verifying: '正在核验证据', answering: '正在生成回答', completed: '回答已完成',
  partial: '已基于当前证据生成部分回答', failed: '任务未能完成', stale: '部分证据已发生变化',
}[phase] ?? phase)

const toolLabel = (toolName: string, status: 'running' | 'completed' | 'failed') => {
  const action = ({
    find_dialogs: '筛选相关会话', get_peer_info: '读取会话资料',
    search_messages: '搜索相关消息', get_messages: '读取消息上下文',
  } as Record<string, string>)[toolName] ?? '读取 Telegram 信息'
  return status === 'completed' ? `${action}完成` : status === 'failed' ? `${action}失败` : `正在${action}`
}

const traceActivity = (raw: Record<string, unknown>, index: number): AskActivity | null => {
  if (typeof raw.kind === 'string') return raw as unknown as AskActivity
  const data = objectValue(raw.data)
  const type = stringValue(raw.type)
  const seq = finiteNumber(raw.seq) ?? index + 1
  const at = stringValue(raw.at) || new Date(0).toISOString()
  const phase = stringValue(raw.phase, data.phase) || 'planning'
  if (type === 'ask.run.started' || type === 'ask.phase.changed') {
    return { kind: 'phase', id: `phase:${seq}`, seq, at, phase, label: stringValue(data.label, data.summary) || phaseLabel(phase) }
  }
  if (type === 'ask.reasoning.summary') {
    const summary = stringValue(data.summary, data.message, data.text)
    return summary ? { kind: 'reasoning', id: `reasoning:${seq}`, seq, at, summary } : null
  }
  if (type.startsWith('ask.tool.')) {
    const status = type.endsWith('.completed') ? 'completed' : type.endsWith('.failed') ? 'failed' : 'running'
    const toolName = stringValue(data.tool_name, data.tool, data.name) || 'telegram_tool'
    const callId = stringValue(data.call_id, data.tool_call_id, data.id) || toolName
    const argumentsValue = objectValue(data.safe_arguments ?? data.arguments ?? data.parameters ?? data.args)
    return {
      kind: 'tool', id: `tool:${callId}`, seq, at, call_id: callId, tool_name: toolName,
      label: stringValue(data.label, data.summary) || toolLabel(toolName, status), status,
      safe_arguments: argumentsValue,
      result_count: finiteNumber(data.result_count, data.count, data.results_count),
      duration_ms: finiteNumber(data.duration_ms, data.elapsed_ms),
      truncated: Boolean(data.truncated),
      evidence_ids: stringList(data.evidence_ids ?? data.evidence_refs),
      error: stringValue(data.error, data.message) || null,
    }
  }
  if (type === 'ask.run.stale' || type === 'ask.run.failed') {
    const error = type === 'ask.run.failed'
    return {
      kind: 'notice', id: `notice:${seq}`, seq, at, tone: error ? 'error' : 'warning',
      message: stringValue(data.message, data.error, data.reason) || (error ? '任务未能完成。' : '部分证据已发生变化。'),
    }
  }
  return null
}

const normalizeActivities = (wire: unknown): AskActivity[] => {
  const activities: AskActivity[] = []
  for (const [index, item] of (Array.isArray(wire) ? wire : []).entries()) {
    const activity = traceActivity(objectValue(item), index)
    if (!activity) continue
    if (activity.kind === 'tool') {
      const existing = activities.findIndex((value) => value.kind === 'tool' && value.call_id === activity.call_id)
      if (existing >= 0) {
        const previous = activities[existing] as Extract<AskActivity, { kind: 'tool' }>
        activities[existing] = {
          ...previous, ...activity,
          safe_arguments: Object.keys(activity.safe_arguments).length ? activity.safe_arguments : previous.safe_arguments,
          evidence_ids: activity.evidence_ids.length ? activity.evidence_ids : previous.evidence_ids,
        }
        continue
      }
    }
    activities.push(activity)
  }
  return activities
}

const normalizeAgentRun = (wire: Record<string, unknown>): AgentRun => {
  const answer = wire.answer && typeof wire.answer === 'object' ? wire.answer as Record<string, unknown> : {}
  const evidence = (Array.isArray(wire.evidence) ? wire.evidence : []).map((raw) => {
    const value = raw as Record<string, unknown>
    const snapshot = objectValue(value.snapshot)
    const evidenceRef = stringValue(value.evidence_ref)
    if (value.kind === 'chat' || evidenceRef.startsWith('chat:')) {
      const chatId = String(value.chat_id ?? snapshot.chat_id ?? '')
      const title = stringValue(value.title, snapshot.title, snapshot.chat_title) || 'Telegram 会话'
      return {
        kind: 'chat' as const,
        id: evidenceRef || `chat:${String(value.id ?? chatId)}`,
        chat_id: chatId,
        chat_title: title,
        title,
        username: stringValue(snapshot.username) || null,
        description: stringValue(snapshot.description, snapshot.about, snapshot.bio) || null,
        participant_count: finiteNumber(snapshot.participant_count, snapshot.participants_count),
        peer_kind: stringValue(snapshot.kind, snapshot.peer_kind) || null,
        observed_at: stringValue(value.observed_at, snapshot.observed_at) || new Date(0).toISOString(),
        stale: Boolean(value.stale),
        snapshot,
      }
    }
    const message = value.message && typeof value.message === 'object' ? normalizeMessage(value.message as WireMessage) : null
    return {
      kind: 'message' as const,
      id: evidenceRef || `message:${String(value.message_id ?? message?.id ?? '')}`, message_id: String(value.message_id ?? message?.id ?? ''), chat_id: message?.chat_id ?? String(value.chat_id ?? ''),
      chat_title: message?.chat_title || '聊天', sender_name: message?.sender_name || '未知发送者', sent_at: message?.sent_at || new Date(0).toISOString(),
      excerpt: typeof value.quote === 'string' ? value.quote : message?.text ?? '', deleted: Boolean(value.deleted),
    }
  })
  const rawClaims = Array.isArray(answer.claims) ? answer.claims : []
  const activities = normalizeActivities(wire.activities ?? wire.trace_events)
  const traceSequence = finiteNumber(wire.trace_sequence) ?? activities.reduce((max, item) => Math.max(max, item.seq), 0)
  const status = String(wire.status ?? 'running') === 'complete' ? 'completed' : String(wire.status ?? 'running')
  return {
    id: String(wire.id ?? ''), session_id: String(wire.session_id ?? ''), turn_index: Number(wire.turn_index ?? 0), question: String(wire.question ?? ''), status,
    phase: stringValue(wire.phase) || (status === 'completed' ? 'completed' : status === 'failed' ? 'failed' : 'planning'),
    answer: typeof wire.answer === 'string' ? wire.answer : typeof answer.answer === 'string' ? answer.answer : typeof answer.text === 'string' ? answer.text : null,
    draft_answer: stringValue(wire.draft_answer),
    claims: rawClaims.map((raw, index) => {
      const claim = raw as Record<string, unknown>
      return { id: String(claim.id ?? index), text: String(claim.text ?? claim.claim ?? ''), evidence_ids: Array.isArray(claim.evidence_ids) ? claim.evidence_ids.map(String) : [] }
    }),
    evidence,
    activities,
    trace_sequence: traceSequence,
    artifacts: (Array.isArray(wire.artifacts) ? wire.artifacts : Array.isArray(answer.artifacts) ? answer.artifacts : []) as AgentRun['artifacts'],
    provider: stringValue(wire.provider),
    model: stringValue(wire.model),
    started_at: typeof wire.started_at === 'string' ? wire.started_at : null,
    completed_at: typeof wire.completed_at === 'string' ? wire.completed_at : null,
    metrics: objectValue(wire.metrics),
    streaming_unavailable: Boolean(wire.streaming_unavailable ?? answer.streaming_unavailable),
    coverage: (wire.coverage as AgentRun['coverage']) ?? fallbackCoverage('agent'),
    progress: typeof wire.progress === 'number' ? wire.progress : undefined,
    progress_label: typeof wire.progress_label === 'string' ? wire.progress_label : undefined,
    error: typeof wire.error === 'string' ? wire.error : null,
  }
}

const normalizeAgentSession = (wire: Record<string, unknown>): AgentSession => ({
  id: String(wire.id ?? ''),
  title: String(wire.title ?? '新对话'),
  status: wire.status === 'archived' ? 'archived' : 'active',
  default_chat_id: wire.default_chat_id == null ? null : String(wire.default_chat_id),
  default_start: typeof wire.default_start === 'string' ? wire.default_start : null,
  default_end: typeof wire.default_end === 'string' ? wire.default_end : null,
  summary_through_turn: Number(wire.summary_through_turn ?? 0),
  turn_count: Number(wire.turn_count ?? 0),
  last_activity_at: String(wire.last_activity_at ?? new Date(0).toISOString()),
  created_at: String(wire.created_at ?? new Date(0).toISOString()),
  updated_at: String(wire.updated_at ?? new Date(0).toISOString()),
})

const normalizeSettings = (wire: Record<string, unknown>): AppSettings => {
  const ai = wire.ai && typeof wire.ai === 'object' ? wire.ai as Record<string, unknown> : {}
  return {
    theme: wire.theme === 'light' || wire.theme === 'dark' ? wire.theme : 'system',
    today_include_muted: Boolean(wire.today_include_muted),
    today_include_archived: Boolean(wire.today_include_archived),
    today_sources: Array.isArray(wire.today_sources) ? wire.today_sources.map(Number).filter(Number.isFinite) : [],
    remote_search_limit: Number(wire.remote_search_limit ?? 200),
    max_scan_messages: Number(wire.max_scan_messages ?? 5000),
    llm_batch_messages: Number(wire.llm_batch_messages ?? 100),
    cache_limit_bytes: Number(wire.cache_limit_bytes ?? wire.attachment_cache_bytes ?? 2 * 1024 ** 3),
    ai_enabled: Boolean(wire.ai_enabled),
    ai_provider: String(wire.ai_provider ?? ai.provider ?? 'disabled') as AppSettings['ai_provider'],
    ai_model: wire.ai_model == null ? (ai.chat_model == null ? null : String(ai.chat_model)) : String(wire.ai_model),
    embedding_provider: wire.embedding_provider == null ? null : String(wire.embedding_provider) as AppSettings['embedding_provider'],
    embedding_model: wire.embedding_model == null ? null : String(wire.embedding_model),
    ai_configured: Boolean(wire.ai_configured ?? ai.configured),
    ai_api_key_configured: Boolean(wire.ai_api_key_configured ?? ai.api_key_configured),
    restart_required: Boolean(wire.restart_required),
    restart_required_fields: Array.isArray(wire.restart_required_fields) ? wire.restart_required_fields.map(String) : [],
    settings_note: typeof wire.settings_note === 'string' ? wire.settings_note : undefined,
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

  getAgentSessions: (includeArchived = false) => request<Array<Record<string, unknown>>>(`/agent/sessions${queryString({ include_archived: includeArchived || undefined })}`).then((rows) => rows.map(normalizeAgentSession)),
  createAgentSession: (payload: { title?: string; default_chat_id?: string | null; default_start?: string | null; default_end?: string | null } = {}) => request<Record<string, unknown>>('/agent/sessions', { method: 'POST', body: payload }).then(normalizeAgentSession),
  getAgentSession: (sessionId: string) => request<Record<string, unknown>>(`/agent/sessions/${encodeURIComponent(sessionId)}`).then(normalizeAgentSession),
  patchAgentSession: (sessionId: string, payload: Partial<Pick<AgentSession, 'title' | 'status' | 'default_chat_id' | 'default_start' | 'default_end'>>) => request<Record<string, unknown>>(`/agent/sessions/${encodeURIComponent(sessionId)}`, { method: 'PATCH', body: payload }).then(normalizeAgentSession),
  deleteAgentSession: (sessionId: string) => request<void>(`/agent/sessions/${encodeURIComponent(sessionId)}`, { method: 'DELETE' }),
  getAgentTurns: (sessionId: string, beforeTurn?: number, limit = 20) => request<Array<Record<string, unknown>>>(`/agent/sessions/${encodeURIComponent(sessionId)}/turns${queryString({ before_turn: beforeTurn, limit })}`).then((rows) => rows.map(normalizeAgentRun)),
  createAgentTurn: (sessionId: string, payload: {
    question: string
    chat_id?: string | null
    start?: string | null
    end?: string | null
    max_scan_messages?: number
    llm_batch_messages?: number
  }) => request<Record<string, unknown>>(`/agent/sessions/${encodeURIComponent(sessionId)}/turns`, { method: 'POST', body: payload }).then(normalizeAgentRun),
  getAgentRun: (runId: string) => request<Record<string, unknown>>(`/agent/runs/${encodeURIComponent(runId)}`).then(normalizeAgentRun),
  continueAgentRun: (runId: string) => request<Record<string, unknown>>(`/agent/runs/${encodeURIComponent(runId)}/continue`, { method: 'POST' }).then(normalizeAgentRun),
  getAgentLogs: (filters: Record<string, string | number | undefined> = {}) => request<AgentLogItem[]>(`/agent/logs${queryString(filters)}`),
  getAgentLog: (runId: string) => request<Record<string, unknown>>(`/agent/logs/${encodeURIComponent(runId)}`),
  agentLogExportUrl: (runId: string) => `${API_BASE}/agent/logs/${encodeURIComponent(runId)}/export`,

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
  getSettings: () => request<Record<string, unknown>>('/settings').then(normalizeSettings),
  updateSettings: (settings: AppSettingsUpdate) => request<Record<string, unknown>>('/settings', { method: 'PATCH', body: settings }).then(normalizeSettings),
  clearCache: (payload: { chat_id?: string; start?: string; end?: string; attachments_only?: boolean }) =>
    request<{ deleted_messages?: number; reclaimed_bytes?: number }>('/cache/clear', { method: 'POST', body: payload }),
  cacheAttachment: (id: string) => request<{ id: number | string; cached: boolean; content_url?: string }>(`/attachments/${encodeURIComponent(id)}/cache`, { method: 'POST' }),
  attachmentContentUrl,
}

export interface StreamHandle {
  close: () => void
  getCursor: () => number
}

export interface EventStreamOptions {
  /** Per-run event sequence already represented by the loaded snapshot. */
  after?: number
  onCursor?: (sequence: number) => void
}

export function openEventStream<T = unknown>(
  path: string,
  onEvent: (event: EventEnvelope<T>) => void,
  onConnection?: (connected: boolean) => void,
  options: EventStreamOptions = {},
): StreamHandle {
  let closed = false
  let source: EventSource | null = null
  let retryTimer: number | undefined
  let retry = 1000
  let cursor = Math.max(0, Math.floor(options.after ?? 0))

  const streamUrl = () => {
    if (options.after === undefined) return `${API_BASE}${path}`
    const separator = path.includes('?') ? '&' : '?'
    return `${API_BASE}${path}${separator}after=${cursor}`
  }

  const connect = () => {
    if (closed) return
    source = new EventSource(streamUrl(), { withCredentials: true })
    source.onopen = () => { retry = 1000; onConnection?.(true) }
    const handleMessage = (message: MessageEvent<string>, namedType = 'message') => {
      try {
        const parsed = JSON.parse(message.data) as EventEnvelope<T> | T
        const event = parsed && typeof parsed === 'object' && 'type' in parsed
          ? parsed as EventEnvelope<T>
          : { type: namedType, data: parsed as T }
        const eventSequence = typeof event.seq === 'number' && Number.isFinite(event.seq)
          ? Math.floor(event.seq)
          : /^\d+$/.test(message.lastEventId || '') ? Number(message.lastEventId) : 0
        if (eventSequence > 0 && eventSequence <= cursor) return
        if (eventSequence > cursor) {
          cursor = eventSequence
          options.onCursor?.(cursor)
        }
        onEvent(event)
      } catch { /* heartbeat or malformed event */ }
    }
    source.onmessage = (message) => handleMessage(message)
    const namedEvents = [
      'ask.run.started', 'ask.phase.changed', 'ask.reasoning.summary',
      'ask.tool.started', 'ask.tool.completed', 'ask.tool.failed',
      'ask.answer.started', 'ask.answer.delta', 'ask.answer.completed', 'ask.run.stale', 'ask.run.failed',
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
    getCursor: () => cursor,
  }
}

export { API_BASE }
