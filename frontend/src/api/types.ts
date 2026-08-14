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

export interface MessageEvidenceRef {
  kind: 'message'
  id: string
  message_id: string
  chat_id: string
  chat_title: string
  sender_name: string
  sent_at: string
  excerpt: string
  deleted?: boolean
}

export interface ChatEvidenceRef {
  kind: 'chat'
  id: string
  chat_id: string
  chat_title: string
  title: string
  username?: string | null
  description?: string | null
  participant_count?: number | null
  peer_kind?: string | null
  observed_at: string
  stale?: boolean
  snapshot: Record<string, unknown>
}

export type EvidenceRef = MessageEvidenceRef | ChatEvidenceRef

export type AskPhase = 'queued' | 'planning' | 'retrieving' | 'verifying' | 'answering' | 'completed' | 'partial' | 'failed' | 'stale' | string

interface AskActivityBase {
  id: string
  seq: number
  at: string
}

export interface AskPhaseActivity extends AskActivityBase {
  kind: 'phase'
  phase: AskPhase
  label: string
}

export interface AskReasoningActivity extends AskActivityBase {
  kind: 'reasoning'
  summary: string
}

export interface AskToolActivity extends AskActivityBase {
  kind: 'tool'
  call_id: string
  tool_name: string
  label: string
  status: 'running' | 'completed' | 'failed'
  safe_arguments: Record<string, unknown>
  result_count?: number | null
  duration_ms?: number | null
  truncated?: boolean
  evidence_ids: string[]
  error?: string | null
}

export interface AskNoticeActivity extends AskActivityBase {
  kind: 'notice'
  tone: 'info' | 'warning' | 'error'
  message: string
}

export type AskActivity = AskPhaseActivity | AskReasoningActivity | AskToolActivity | AskNoticeActivity

export interface Claim {
  id: string
  text: string
  evidence_ids: string[]
}

export interface AgentArtifact {
  kind: 'entity' | 'message'
  evidence_ref: string
  chat_id?: string
  title?: string
  username?: string | null
  sender_name?: string
  sent_at?: string
  text?: string
  media_kind?: string | null
  [key: string]: unknown
}

export interface AgentRun {
  id: string
  session_id: string
  turn_index: number
  status: 'queued' | 'hydrating' | 'indexing' | 'answering' | 'completed' | 'partial' | 'failed' | string
  phase: AskPhase
  question: string
  answer?: string | null
  draft_answer: string
  claims: Claim[]
  evidence: EvidenceRef[]
  activities: AskActivity[]
  trace_sequence: number
  artifacts: AgentArtifact[]
  provider: string
  model: string
  started_at?: string | null
  completed_at?: string | null
  metrics: Record<string, unknown>
  streaming_unavailable?: boolean
  coverage: Coverage
  progress?: number
  progress_label?: string
  error?: string | null
}

export interface AgentSession {
  id: string
  title: string
  status: 'active' | 'archived'
  default_chat_id?: string | null
  default_start?: string | null
  default_end?: string | null
  summary_through_turn: number
  turn_count: number
  last_activity_at: string
  created_at: string
  updated_at: string
}

export interface AgentLogItem {
  run_id: string
  session_id: string
  turn_index: number
  question: string
  answer: string
  status: string
  provider: string
  model: string
  started_at?: string | null
  completed_at?: string | null
  duration_ms?: number | null
  tool_calls: number
  model_calls: number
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

export type AiProvider = 'disabled' | 'ollama' | 'openai-compatible' | 'deepseek'
export type DeepSeekModel = 'deepseek-v4-flash' | 'deepseek-v4-pro'
export type EmbeddingProvider = 'disabled' | 'fastembed' | 'ollama' | 'openai-compatible'

/** Settings returned by the API. Secrets are represented only by configured flags. */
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
  ai_provider: AiProvider
  ai_model?: string | null
  embedding_provider?: EmbeddingProvider | null
  embedding_model?: string | null
  ai_configured: boolean
  ai_api_key_configured: boolean
  restart_required?: boolean
  restart_required_fields?: string[]
  settings_note?: string
}

/** Settings accepted by PATCH /settings. API keys are write-only and never returned. */
export interface AppSettingsUpdate {
  theme?: ThemeMode
  today_include_muted?: boolean
  today_include_archived?: boolean
  today_sources?: number[]
  remote_search_limit?: number
  max_scan_messages?: number
  llm_batch_messages?: number
  cache_limit_bytes?: number
  ai_enabled?: boolean
  ai_provider?: AiProvider
  ai_model?: string | null
  embedding_provider?: EmbeddingProvider | null
  embedding_model?: string | null
  ai_api_key?: string
  clear_ai_api_key?: boolean
}

export interface EventEnvelope<T = unknown> {
  type: string
  data: T
  v?: number
  run_id?: string
  seq?: number
  phase?: string
  at?: string
}

export interface AskTraceEvent<T extends Record<string, unknown> = Record<string, unknown>> extends EventEnvelope<T> {
  v: 1
  run_id: string
  seq: number
  phase: AskPhase
  at: string
  type:
    | 'ask.run.started'
    | 'ask.phase.changed'
    | 'ask.reasoning.summary'
    | 'ask.tool.started'
    | 'ask.tool.completed'
    | 'ask.tool.failed'
    | 'ask.answer.started'
    | 'ask.answer.delta'
    | 'ask.answer.completed'
    | 'ask.run.stale'
    | 'ask.run.failed'
    | string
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
