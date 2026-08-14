import { api, openEventStream } from '../client'

const response = (body: unknown, status = 200) => new Response(
  status === 204 ? null : JSON.stringify(body),
  { status, headers: { 'Content-Type': 'application/json' } },
)

describe('API client', () => {
  it('对管理员请求使用固定的单用户账号名', async () => {
    const fetchMock = vi.fn().mockResolvedValue(response({ authenticated: true, csrf_token: 'csrf-a' }))
    vi.stubGlobal('fetch', fetchMock)
    await api.createAdmin('a-secure-password')
    expect(JSON.parse(fetchMock.mock.calls[0]![1].body)).toEqual({ username: 'admin', password: 'a-secure-password' })
  })

  it('从会话响应保存 CSRF 并用于后续副作用请求', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(response({ authenticated: true, csrf_token: 'fresh-token' }))
      .mockResolvedValueOnce(response({}, 204))
    vi.stubGlobal('fetch', fetchMock)
    await api.sessionStatus()
    await api.retrySync()
    const headers = fetchMock.mock.calls[1]![1].headers as Headers
    expect(headers.get('X-CSRF-Token')).toBe('fresh-token')
  })

  it('把客户端分页动作翻译为后端 hydrate 契约', async () => {
    const fetchMock = vi.fn().mockResolvedValue(response({
      items: [], next_cursor: null,
      coverage: { mode: 'live', complete: false, scanned_messages: 0, cached_messages: 0, remote_messages: 0, requested_time_range: null, actual_time_range: null, remaining_cursor: null, limitations: [] },
    }))
    vi.stubGlobal('fetch', fetchMock)
    await api.hydrateChat('7', { direction: 'older', cursor: '442', limit: 50 })
    expect(JSON.parse(fetchMock.mock.calls[0]![1].body)).toMatchObject({ mode: 'before', before_message_id: 442, limit: 50 })
  })

  it('证据跳转明确使用本地消息主键', async () => {
    const fetchMock = vi.fn().mockResolvedValue(response({
      items: [], next_cursor: null,
      coverage: { mode: 'live', complete: false, scanned_messages: 0, cached_messages: 0, remote_messages: 0, requested_time_range: null, actual_time_range: null, remaining_cursor: null, limitations: [] },
    }))
    vi.stubGlobal('fetch', fetchMock)
    await api.hydrateChat('7', { direction: 'context', message_id: '19' })
    expect(JSON.parse(fetchMock.mock.calls[0]![1].body)).toMatchObject({ mode: 'context', local_message_id: 19 })
  })

  it('创建并规范化持久化 Agent session', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({
      id: 'session-1', title: '新对话', status: 'active', turn_count: 0,
      summary_through_turn: 0, last_activity_at: '2026-08-12T09:00:00Z',
      created_at: '2026-08-12T09:00:00Z', updated_at: '2026-08-12T09:00:00Z',
    })))
    const session = await api.createAgentSession()
    expect(session).toMatchObject({ id: 'session-1', status: 'active', turn_count: 0 })
  })

  it('规范化 Agent turn 的结构化 artifact', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({
      id: 'run-1', session_id: 'session-1', turn_index: 1, question: '找合肥的群', status: 'complete', phase: 'completed',
      answer: { answer: '找到一个群', claims: [] }, draft_answer: '找到一个群', trace_sequence: 0,
      artifacts: [{ kind: 'entity', evidence_ref: 'chat:2', chat_id: 2, title: '合肥生活群' }],
      coverage: { mode: 'agent', complete: false, scanned_messages: 0, cached_messages: 0, remote_messages: 0, requested_time_range: null, actual_time_range: null, remaining_cursor: null, limitations: [] },
    })))
    const run = await api.getAgentRun('run-1')
    expect(run.artifacts[0]).toMatchObject({ kind: 'entity', title: '合肥生活群' })
    expect(run.status).toBe('completed')
  })

  it('为已缓存的本地附件生成受鉴权的内容地址', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({
      items: [{
        id: 12, chat_id: 2, sender_name: '林悦', text: '', sent_at: '2026-08-12T09:00:00Z',
        attachments: [{ id: 31, local_attachment_id: 31, kind: 'file', name: '方案.pdf', cached: true }],
      }],
      next_cursor: null,
      coverage: { mode: 'cache', complete: false, scanned_messages: 1, cached_messages: 1, remote_messages: 0, requested_time_range: null, actual_time_range: null, remaining_cursor: null, limitations: [] },
    })))
    const page = await api.getMessages('2')
    expect(page.items[0]?.attachments[0]).toMatchObject({
      cache_id: '31',
      cached: true,
      url: '/api/v1/attachments/31/content',
    })
  })

  it('兼容 Today 的分区数组和扁平项目', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({
      date: '2026-08-12',
      sections: [{ key: 'needs_reply', title: 'Needs Reply', items: [{
        id: 'message:9', title: '请确认发布时间', summary: '请确认发布时间', chat_id: 2,
        chat_title: '产品讨论', sender_name: '林悦', sent_at: '2026-08-12T09:00:00Z', message_id: 9,
      }] }],
      coverage: { mode: 'today_window', complete: true, scanned_messages: 1, cached_messages: 1, remote_messages: 0, requested_time_range: null, actual_time_range: null, remaining_cursor: null, limitations: [] },
    })))
    const today = await api.getToday()
    expect(today.sections[0]?.key).toBe('needs_reply')
    expect(today.sections[0]?.items[0]?.chat_title).toBe('产品讨论')
    expect(today.sections[0]?.items[0]?.message_id).toBe('9')
  })

  it('把设置响应中的密钥状态规范化为布尔值且不构造密钥字段', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({
      theme: 'dark', ai_enabled: false, ai_provider: 'deepseek', ai_model: 'deepseek-v4-flash',
      ai: { configured: true, api_key_configured: true },
    })))
    const settings = await api.getSettings()
    expect(settings.ai_provider).toBe('deepseek')
    expect(settings.ai_configured).toBe(true)
    expect(settings.ai_api_key_configured).toBe(true)
    expect(settings).not.toHaveProperty('ai_api_key')
  })

  it('仅在写请求中发送显式提供的 DeepSeek 密钥操作', async () => {
    const fetchMock = vi.fn().mockImplementation(() => Promise.resolve(response({
      ai_enabled: false, ai_provider: 'disabled', ai_api_key_configured: false,
    })))
    vi.stubGlobal('fetch', fetchMock)
    await api.updateSettings({ ai_provider: 'deepseek', ai_model: 'deepseek-v4-pro', ai_api_key: 'sk-replace' })
    await api.updateSettings({ clear_ai_api_key: true })
    expect(JSON.parse(fetchMock.mock.calls[0]![1].body)).toEqual({
      ai_provider: 'deepseek', ai_model: 'deepseek-v4-pro', ai_api_key: 'sk-replace',
    })
    expect(JSON.parse(fetchMock.mock.calls[1]![1].body)).toEqual({ clear_ai_api_key: true })
  })

  it('规范化 Agent 快照、合并工具轨迹并区分消息和会话证据', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({
      id: 'ask-agent', session_id: 'session-agent', turn_index: 1, question: '哪个频道在讨论发布？', status: 'answering', phase: 'answering',
      draft_answer: '正在整理', trace_sequence: 4,
      answer: { answer: '', claims: [] },
      activities: [
        { v: 1, run_id: 'ask-agent', seq: 1, type: 'ask.phase.changed', phase: 'planning', at: '2026-08-12T09:00:00Z', data: {} },
        { v: 1, run_id: 'ask-agent', seq: 2, type: 'ask.reasoning.summary', phase: 'planning', at: '2026-08-12T09:00:01Z', data: { summary: '先找到候选频道。' } },
        { v: 1, run_id: 'ask-agent', seq: 3, type: 'ask.tool.started', phase: 'retrieving', at: '2026-08-12T09:00:02Z', data: { call_id: 'call-1', tool_name: 'find_dialogs', safe_arguments: { query: '发布' } } },
        { v: 1, run_id: 'ask-agent', seq: 4, type: 'ask.tool.completed', phase: 'retrieving', at: '2026-08-12T09:00:03Z', data: { call_id: 'call-1', tool_name: 'find_dialogs', result_count: 2, evidence_refs: ['chat:8'] } },
      ],
      evidence: [
        { kind: 'message', id: 3, evidence_ref: 'message:3', message_id: 19, quote: '周五发布', message: { id: 19, chat_id: 8, chat_title: '产品', sender_name: '林悦', text: '周五发布', sent_at: '2026-08-12T09:00:00Z' } },
        { kind: 'chat', id: 8, evidence_ref: 'chat:8', chat_id: 8, title: '产品', observed_at: '2026-08-12T09:00:03Z', snapshot: { username: 'product', about: '产品发布讨论', participants_count: 42, kind: 'channel' } },
      ],
      coverage: { mode: 'agent', complete: false, scanned_messages: 1, cached_messages: 1, remote_messages: 0, requested_time_range: null, actual_time_range: null, remaining_cursor: null, limitations: [] },
    })))

    const run = await api.getAgentRun('ask-agent')
    expect(run).toMatchObject({ phase: 'answering', draft_answer: '正在整理', trace_sequence: 4 })
    expect(run.activities).toHaveLength(3)
    expect(run.activities[2]).toMatchObject({ kind: 'tool', status: 'completed', result_count: 2, safe_arguments: { query: '发布' } })
    expect(run.evidence[0]).toMatchObject({ kind: 'message', id: 'message:3', message_id: '19' })
    expect(run.evidence[1]).toMatchObject({ kind: 'chat', id: 'chat:8', description: '产品发布讨论', participant_count: 42 })
  })

  it('从 after 游标订阅 Ask 事件并忽略重放中的重复序号', () => {
    class FakeEventSource {
      static instances: FakeEventSource[] = []
      onopen: (() => void) | null = null
      onmessage: ((event: MessageEvent<string>) => void) | null = null
      onerror: (() => void) | null = null
      listeners = new Map<string, (event: MessageEvent<string>) => void>()
      constructor(readonly url: string) { FakeEventSource.instances.push(this) }
      addEventListener(type: string, listener: EventListenerOrEventListenerObject) {
        this.listeners.set(type, listener as (event: MessageEvent<string>) => void)
      }
      close() {}
    }
    vi.stubGlobal('EventSource', FakeEventSource)
    const received = vi.fn()
    const handle = openEventStream('/agent/runs/ask-1/events', received, undefined, { after: 7 })
    const source = FakeEventSource.instances[0]!
    expect(source.url).toBe('/api/v1/agent/runs/ask-1/events?after=7')
    const emit = (seq: number) => source.listeners.get('ask.answer.delta')?.({
      data: JSON.stringify({ v: 1, run_id: 'ask-1', seq, type: 'ask.answer.delta', phase: 'answering', at: '2026-08-12T09:00:00Z', data: { delta: 'a' } }),
      lastEventId: String(seq),
    } as MessageEvent<string>)
    emit(8)
    emit(8)
    emit(9)
    expect(received).toHaveBeenCalledTimes(2)
    expect(handle.getCursor()).toBe(9)
    handle.close()
  })
})
