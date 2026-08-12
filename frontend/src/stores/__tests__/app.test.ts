import { createPinia, setActivePinia } from 'pinia'
import { useAppStore } from '../app'

describe('app store', () => {
  beforeEach(() => setActivePinia(createPinia()))

  it('可在深浅主题间切换并写入文档', () => {
    const store = useAppStore()
    store.theme = 'light'
    store.toggleTheme()
    expect(store.theme).toBe('dark')
    expect(document.documentElement.dataset.theme).toBe('dark')
  })
})
