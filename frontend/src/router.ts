import { createRouter, createWebHistory } from 'vue-router'

export const router = createRouter({
  history: createWebHistory(),
  scrollBehavior: () => ({ top: 0 }),
  routes: [
    { path: '/', redirect: '/today' },
    { path: '/setup', name: 'setup', component: () => import('@/views/SetupView.vue'), meta: { public: true } },
    { path: '/login', name: 'login', component: () => import('@/views/LoginView.vue'), meta: { public: true } },
    { path: '/today', name: 'today', component: () => import('@/views/TodayView.vue'), meta: { shell: true } },
    { path: '/agent/:sessionId?', name: 'agent', component: () => import('@/views/AgentView.vue'), meta: { shell: true } },
    { path: '/search', redirect: '/agent' },
    { path: '/logs', name: 'logs', component: () => import('@/views/LogsView.vue'), meta: { shell: true } },
    { path: '/chats/:chatId?', name: 'chats', component: () => import('@/views/ChatsView.vue'), meta: { shell: true } },
    { path: '/settings', name: 'settings', component: () => import('@/views/SettingsView.vue'), meta: { shell: true } },
    { path: '/:pathMatch(.*)*', redirect: '/today' },
  ],
})
