import { fireEvent, render, screen, waitFor } from '@testing-library/vue'
import { createPinia } from 'pinia'
import { QueryClient, VueQueryPlugin } from '@tanstack/vue-query'
import type { AppSettings } from '@/api/types'
import SettingsView from '../SettingsView.vue'

const replace = vi.fn()
vi.mock('vue-router', () => ({ useRouter: () => ({ replace }) }))

const apiMock = vi.hoisted(() => ({
  getSettings: vi.fn(),
  updateSettings: vi.fn(),
  getSyncStatus: vi.fn(),
  telegramStatus: vi.fn(),
  getChats: vi.fn(),
  retrySync: vi.fn(),
  clearCache: vi.fn(),
  logout: vi.fn(),
}))

vi.mock('@/api/client', () => ({ api: apiMock }))

const baseSettings = (overrides: Partial<AppSettings> = {}): AppSettings => ({
  theme: 'system',
  today_include_muted: false,
  today_include_archived: false,
  today_sources: [],
  remote_search_limit: 200,
  max_scan_messages: 5000,
  llm_batch_messages: 100,
  cache_limit_bytes: 2 * 1024 ** 3,
  ai_enabled: false,
  ai_provider: 'deepseek',
  ai_model: 'deepseek-v4-flash',
  embedding_provider: 'fastembed',
  ai_configured: false,
  ai_api_key_configured: false,
  ...overrides,
})

const renderView = () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(SettingsView, {
    global: { plugins: [createPinia(), [VueQueryPlugin, { queryClient }]] },
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  apiMock.getSyncStatus.mockResolvedValue({ state: 'offline', queued_jobs: 0, cached_messages: 0, cache_size_bytes: 0, telegram_connected: false })
  apiMock.telegramStatus.mockResolvedValue({ configured: false, authorized: false, connected: false })
  apiMock.getChats.mockResolvedValue({ items: [], next_cursor: null })
})

describe('DeepSeek settings', () => {
  it('defaults to Flash, validates a password key, then requires a second explicit save to enable AI', async () => {
    apiMock.getSettings.mockResolvedValue(baseSettings({ ai_model: null }))
    apiMock.updateSettings
      .mockResolvedValueOnce(baseSettings({ ai_enabled: false, ai_configured: true, ai_api_key_configured: true }))
      .mockResolvedValueOnce(baseSettings({ ai_enabled: true, ai_configured: true, ai_api_key_configured: true }))
    renderView()

    await fireEvent.click(screen.getByRole('button', { name: 'AI 与数据' }))
    const model = await screen.findByRole('combobox', { name: 'DeepSeek 模型' }) as HTMLSelectElement
    expect(model.value).toBe('deepseek-v4-flash')
    const key = screen.getByLabelText('DeepSeek API Key') as HTMLInputElement
    expect(key.type).toBe('password')
    const toggle = screen.getByRole('checkbox', { name: '启用 Agent 与智能摘要' }) as HTMLInputElement
    expect(toggle.disabled).toBe(true)

    await fireEvent.update(key, '  sk-test-secret  ')
    expect(toggle.disabled).toBe(true)
    const saveButton = screen.getByRole('button', { name: '保存更改' }) as HTMLButtonElement
    await fireEvent.click(saveButton)

    await waitFor(() => expect(apiMock.updateSettings).toHaveBeenCalledTimes(1))
    expect(apiMock.updateSettings.mock.calls[0]![0]).toMatchObject({
      ai_provider: 'deepseek',
      ai_model: 'deepseek-v4-flash',
      ai_api_key: 'sk-test-secret',
      ai_enabled: false,
      embedding_provider: 'fastembed',
    })
    await waitFor(() => expect(toggle.disabled).toBe(false))
    await waitFor(() => expect(saveButton.disabled).toBe(false))
    await fireEvent.click(toggle)
    await fireEvent.click(saveButton)
    await waitFor(() => expect(apiMock.updateSettings).toHaveBeenCalledTimes(2))
    expect(apiMock.updateSettings.mock.calls[1]![0]).toMatchObject({ ai_enabled: true })
    expect(apiMock.updateSettings.mock.calls[1]![0]).not.toHaveProperty('ai_api_key')
  })

  it('leaves an existing key untouched when blank and clears it only explicitly', async () => {
    apiMock.getSettings.mockResolvedValue(baseSettings({ ai_configured: true, ai_api_key_configured: true }))
    apiMock.updateSettings.mockImplementation(async (payload: Record<string, unknown>) => baseSettings({
      ai_provider: payload.clear_ai_api_key ? 'disabled' : 'deepseek',
      ai_configured: !payload.clear_ai_api_key,
      ai_api_key_configured: !payload.clear_ai_api_key,
    }))
    renderView()

    await fireEvent.click(screen.getByRole('button', { name: 'AI 与数据' }))
    await screen.findByText('已配置')
    const saveButton = screen.getByRole('button', { name: '保存更改' }) as HTMLButtonElement
    await fireEvent.click(saveButton)
    await waitFor(() => expect(apiMock.updateSettings).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(saveButton.disabled).toBe(false))
    expect(apiMock.updateSettings.mock.calls[0]![0]).not.toHaveProperty('ai_api_key')
    expect(apiMock.updateSettings.mock.calls[0]![0]).not.toHaveProperty('clear_ai_api_key')

    await fireEvent.click(screen.getByRole('button', { name: '清除 Key' }))
    await fireEvent.click(saveButton)
    await waitFor(() => expect(apiMock.updateSettings).toHaveBeenCalledTimes(2))
    expect(apiMock.updateSettings.mock.calls[1]![0]).toMatchObject({ clear_ai_api_key: true, ai_enabled: false })
  })

  it('shows provider validation failures without losing the entered key', async () => {
    apiMock.getSettings.mockResolvedValue(baseSettings())
    apiMock.updateSettings.mockRejectedValue(new Error('DeepSeek API Key 验证失败，请检查后重试。'))
    renderView()

    await fireEvent.click(screen.getByRole('button', { name: 'AI 与数据' }))
    const key = await screen.findByLabelText('DeepSeek API Key') as HTMLInputElement
    await fireEvent.update(key, 'sk-invalid')
    await fireEvent.click(screen.getByRole('button', { name: '保存更改' }))

    expect((await screen.findByRole('alert')).textContent).toContain('DeepSeek API Key 验证失败')
    expect(key.value).toBe('sk-invalid')
  })

  it('disables AI when the selected model differs from the last validated configuration', async () => {
    apiMock.getSettings.mockResolvedValue(baseSettings({ ai_enabled: true, ai_configured: true, ai_api_key_configured: true }))
    apiMock.updateSettings.mockResolvedValue(baseSettings({ ai_enabled: false, ai_configured: true, ai_api_key_configured: true, ai_model: 'deepseek-v4-pro' }))
    renderView()

    await fireEvent.click(screen.getByRole('button', { name: 'AI 与数据' }))
    const toggle = await screen.findByRole('checkbox', { name: '启用 Agent 与智能摘要' }) as HTMLInputElement
    expect(toggle.checked).toBe(true)
    expect(toggle.disabled).toBe(false)
    await fireEvent.update(screen.getByRole('combobox', { name: 'DeepSeek 模型' }), 'deepseek-v4-pro')
    await waitFor(() => expect(toggle.disabled).toBe(true))
    expect(toggle.checked).toBe(false)

    await fireEvent.click(screen.getByRole('button', { name: '保存更改' }))
    await waitFor(() => expect(apiMock.updateSettings).toHaveBeenCalledTimes(1))
    expect(apiMock.updateSettings.mock.calls[0]![0]).toMatchObject({ ai_model: 'deepseek-v4-pro', ai_enabled: false })
  })

  it('shows restart requirements from the latest settings update immediately', async () => {
    apiMock.getSettings.mockResolvedValue(baseSettings({
      ai_configured: true,
      ai_api_key_configured: true,
      restart_required: false,
    }))
    apiMock.updateSettings.mockResolvedValue(baseSettings({
      restart_required: true,
      restart_required_fields: ['embedding_provider'],
      settings_note: 'Embedding 配置将在重启 Relora 后生效。',
    }))
    renderView()

    await fireEvent.click(screen.getByRole('button', { name: 'AI 与数据' }))
    const saveButton = await screen.findByRole('button', { name: '保存更改' })
    await fireEvent.click(saveButton)

    await waitFor(() => expect(apiMock.updateSettings).toHaveBeenCalledTimes(1))
    expect(await screen.findByText('Embedding 配置将在重启 Relora 后生效。')).toBeTruthy()
  })
})
