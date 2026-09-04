import { router } from './router'

describe('disabled Today workspace', () => {
  it('starts in Chats and redirects old Today links there', () => {
    const root = router.getRoutes().find((route) => route.path === '/')
    const today = router.getRoutes().find((route) => route.path === '/today')

    expect(root?.redirect).toBe('/chats')
    expect(today?.redirect).toBe('/chats')
    expect(router.getRoutes().some((route) => route.name === 'today')).toBe(false)
  })
})
