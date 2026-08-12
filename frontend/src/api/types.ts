export type ThemeMode = 'light' | 'dark' | 'system'
export type ConnectionState = 'online' | 'offline' | 'connecting'

export interface TimeRange {
  start: string | null
  end: string | null
}

export interface Coverage {
  mode: 'cache' | 'live' | 'hybrid' | 'local' | 'telegram' | string
  complete: boolean
  scanned_messages: number
  cached_messages: number
  remote_messages: number
  requested_time_range: TimeRange | null
  actual_time_range: TimeRange | null
  remaining_cursor: string | null
  limitations: string[]
}

export interface SetupStatus {
  setup_required: boolean
  admin_configured: boolean
  authenticated: boolean
  telegram_configured: boolean
  telegram_authorized: boolean
  ai_enabled: boolean
}

export interface TelegramStatus {
  configured: boolean
  authorized: boolean
  connected: boolean
  phone_hint?: string | null
  display_name?: string | null
  username?: string | null
  needs_password?: boolean
}

export interface Chat {
  id: string
  telegram_peer_id?: string
  title: string
  username?: string | null
  kind: 'private' | 'group' | 'channel' | 'bot' | string
  avatar_url?: string | null
  unread_count: number
  muted: boolean
  archived: boolean
  pinned: boolean
  last_message?: Message | null
  updated_at?: string | null
}

export interface Attachment {
  id: string
  cache_id?: string | null
  kind: 'image' | 'video' | 'audio' | 'file' | 'link' | string
  name?: string | null
  mime_type?: string | null
  size?: number | null
  cached?: boolean
  url?: string | null
}

export interface Message {
  id: string
  telegram_message_id?: number
  chat_id: string
  chat_title?: string
  sender_id?: string | null
  sender_name: string
  text: string
  sent_at: string
  outgoing: boolean
  edited: boolean
  deleted: boolean
  reply_to_id?: string | null
  source?: 'live_update' | 'history_page' | 'server_search' | 'ask_scan' | 'today_window' | string
  attachments: Attachment[]
}

export interface CursorPage<T> {
  items: T[]
  next_cursor: string | null
  coverage: Coverage
}

export interface SearchFilters {
  chat_id?: string | null
  start?: string | null
  end?: string | null
  attachment_type?: string | null
  remote_limit?: number
}

export interface SearchResult {
  id: string
  message: Message
  score?: number
  origin: 'local' | 'telegram' | 'both'
  highlights?: string[]
}

export interface SearchRun {
  id: string
  status: 'queued' | 'running' | 'completed' | 'failed' | string
  query: string
  results: SearchResult[]
  coverage: Coverage
  error?: string | null
}

export interface EvidenceRef {
  id: string
  message_id: string
  chat_id: string
  chat_title: string
  sender_name: string
  sent_at: string
  excerpt: string
  deleted?: boolean
}

export interface Claim {
  id: string
  text: string
  evidence_ids: string[]
}

export interface AskRun {
  id: string
  status: 'queued' | 'hydrating' | 'indexing' | 'answering' | 'completed' | 'partial' | 'failed' | string
  question: string
  answer?: string | null
  claims: Claim[]
  evidence: EvidenceRef[]
  coverage: Coverage
  progress?: number
  progress_label?: string
  error?: string | null
}

export interface TodayItem {
  id: string
  title: string
  summary?: string | null
  chat_id: string
  chat_title: string
  sender_name?: string | null
  sent_at: string
  message_id?: string | null
  attachment?: Attachment | null
  importance?: 'high' | 'normal' | 'low'
}

export interface TodaySection {
  key: 'needs_reply' | 'important_updates' | 'files_links' | 'topics' | string
  title: string
  items: TodayItem[]
}

export interface TodayResponse {
  date: string
  sections: TodaySection[]
  coverage: Coverage
}

export interface SyncStatus {
  state: 'idle' | 'syncing' | 'offline' | 'error' | string
  last_synced_at?: string | null
  queued_jobs: number
  cached_messages: number
  cache_size_bytes: number
  telegram_connected: boolean
  detail?: string | null
}

export interface AppSettings {
  theme: ThemeMode
  today_include_muted: boolean
  today_include_archived: boolean
  today_sources: number[]
  remote_search_limit: number
  max_scan_messages: number
  llm_batch_messages: number
  cache_limit_bytes: number
  ai_enabled: boolean
  ai_provider: 'disabled' | 'ollama' | 'openai-compatible' | string
  ai_model?: string | null
  embedding_provider?: string | null
  restart_required?: boolean
  restart_required_fields?: string[]
  settings_note?: string
}

export interface EventEnvelope<T = unknown> {
  type: string
  data: T
  at?: string
}

export const emptyCoverage = (mode = 'cache'): Coverage => ({
  mode,
  complete: false,
  scanned_messages: 0,
  cached_messages: 0,
  remote_messages: 0,
  requested_time_range: null,
  actual_time_range: null,
  remaining_cursor: null,
  limitations: [],
})
