# Relora Frontend

Vue 3 + TypeScript 的 Relora 桌面信息工作台。开发服务器只绑定 `127.0.0.1`，并把 `/api` 代理到本机 FastAPI。

```bash
pnpm install
pnpm dev
pnpm test
pnpm build
```

可通过 `VITE_API_BASE` 覆盖默认的 `/api/v1`。前端不保存 Telegram Session、AI 密钥或消息数据库；这些均由本机后端管理。
