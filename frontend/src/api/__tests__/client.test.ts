import { api } from '../client'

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

  it('规范化后端扁平消息搜索结果', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({
      id: 'search-1', query: '发布', status: 'completed',
      results: [{ id: 9, chat_id: 2, telegram_message_id: 88, sender_name: '林悦', text: '发布窗口改到周五', sent_at: '2026-08-12T09:00:00Z', outgoing: false, media: {}, origin: 'telegram' }],
      coverage: { mode: 'hybrid', complete: true, scanned_messages: 1, cached_messages: 0, remote_messages: 1, requested_time_range: null, actual_time_range: null, remaining_cursor: null, limitations: [] },
    })))
    const run = await api.createSearchRun('发布', {})
    expect(run.results[0]?.message.text).toBe('发布窗口改到周五')
    expect(run.results[0]?.origin).toBe('telegram')
  })

  it('不会把 Telegram 媒体 ID 当作本地附件路由 ID', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response({
      id: 'search-media', query: '图片', status: 'complete',
      results: [{ id: 11, chat_id: 2, telegram_message_id: 89, sender_name: '林悦', text: '', sent_at: '2026-08-12T09:00:00Z', outgoing: false, media_kind: 'image', media: { id: 'telegram-file-reference' }, origin: 'local' }],
      coverage: { mode: 'cache', complete: true, scanned_messages: 1, cached_messages: 1, remote_messages: 0, requested_time_range: null, actual_time_range: null, remaining_cursor: null, limitations: [] },
    })))
    const run = await api.createSearchRun('图片', {})
    expect(run.results[0]?.message.attachments[0]?.cache_id).toBeNull()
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
})
