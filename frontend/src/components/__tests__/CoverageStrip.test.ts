import { render, screen } from '@testing-library/vue'
import CoverageStrip from '../CoverageStrip.vue'
import type { Coverage } from '@/api/types'

const partial: Coverage = {
  mode: 'hybrid', complete: false, scanned_messages: 5000, cached_messages: 3200, remote_messages: 1800,
  requested_time_range: { start: '2026-08-01T00:00:00Z', end: '2026-08-12T00:00:00Z' },
  actual_time_range: { start: '2026-08-05T00:00:00Z', end: '2026-08-12T00:00:00Z' },
  remaining_cursor: 'cursor-2', limitations: ['达到本次扫描上限'],
}

describe('CoverageStrip', () => {
  it('清楚展示部分覆盖和限制', () => {
    render(CoverageStrip, { props: { coverage: partial } })
    expect(screen.getByText('当前为部分结果')).toBeTruthy()
    expect(screen.getByText(/5,000 条/)).toBeTruthy()
    expect(screen.getByText('达到本次扫描上限')).toBeTruthy()
  })

  it('在完整覆盖时显示成功状态', () => {
    render(CoverageStrip, { props: { coverage: { ...partial, complete: true, limitations: [] } } })
    expect(screen.getByText('范围已完整覆盖')).toBeTruthy()
  })
})
