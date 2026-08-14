import { render, screen } from '@testing-library/vue'
import { createRouter, createMemoryHistory } from 'vue-router'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import AgentView from '../AgentView.vue'

const apiMock = vi.hoisted(() => ({
  getAgentSessions: vi.fn(), getAgentTurns: vi.fn(), createAgentSession: vi.fn(),
  createAgentTurn: vi.fn(), patchAgentSession: vi.fn(), deleteAgentSession: vi.fn(),
  getAgentRun: vi.fn(), continueAgentRun: vi.fn(),
}))
vi.mock('@/api/client', () => ({ api: apiMock, ApiError: class extends Error {}, openEventStream: vi.fn(() => ({ close: vi.fn(), getCursor: () => 0 })) }))

describe('AgentView', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    apiMock.getAgentSessions.mockResolvedValue([])
    apiMock.getAgentTurns.mockResolvedValue([])
  })

  it('只展示统一 Agent 入口和会话栏', async () => {
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/agent/:sessionId?', component: AgentView }] })
    await router.push('/agent')
    await router.isReady()
    render(AgentView, { global: { plugins: [router] } })
    expect(await screen.findByText('Telegram Agent')).toBeTruthy()
    expect(screen.getByRole('button', { name: /新对话/ })).toBeTruthy()
    expect(screen.queryByText('搜索')).toBeNull()
  })
})
