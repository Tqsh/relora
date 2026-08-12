# Relora

> Search · Understand · Act — 一个本地优先、只读优先的个人 Telegram
> 信息工作台。

Relora 把 Telegram 作为完整数据源，把本地 SQLite 作为稀疏、持久的客户端
缓存。它不会在登录后复制全部历史消息：新消息通过实时更新进入本地；旧消息
只在浏览、搜索或有范围的 Ask 需要时按页获取并缓存。

当前仓库实现的是单用户、单账号、开发期只读 MVP：Today、统一 Search/Ask、
只读 Chats 和 Settings。任何读取路径都不会发送消息、转发、归档、静音或标记
已读。

## 主要能力

- Telegram 手机号、OTP、可选 2FA 登录与 Session 续连。
- 实时缓存新消息；断线后 catch-up；编辑和删除同步失效本地派生数据。
- 打开聊天加载最新一页，向上滚动时才继续获取历史。
- 本地 FTS5 与 Telegram 服务端搜索联邦查询，结果去重并展示来源。
- 有界 Ask 扫描、分批归纳、可继续扫描和逐条原消息证据。
- Today 当天窗口、Needs Reply、Important Updates、Files & Links。
- AI 可选；没有配置 AI 时聊天浏览、Today 规则和全文搜索仍然可用。
- 本地缓存覆盖范围显式建模，不把孤立搜索结果伪装成完整历史。

## 技术栈

- 后端：Python 3.12、FastAPI、Telethon 1.44、SQLAlchemy、SQLite/FTS5。
- 可选语义检索：FastEmbed 与固定版本的 sqlite-vec。
- 前端：Vue 3、TypeScript、Vite、Vue Router、Pinia、TanStack Vue Query。
- 开发工具：uv、pnpm。

详细设计见 [架构说明](docs/architecture.md)，数据与部署边界见
[安全说明](docs/security.md)。

## 开发环境

需要：

- Python 3.12
- [uv](https://docs.astral.sh/uv/)
- Node.js 22 或更高版本
- pnpm 10
- 从 [my.telegram.org](https://my.telegram.org/) 创建的个人 Telegram
  `api_id` 与 `api_hash`

复制环境配置：

```powershell
Copy-Item .env.example .env
```

至少填写：

```dotenv
RELORA_TELEGRAM_API_ID=123456
RELORA_TELEGRAM_API_HASH=your_api_hash
```

安装后端依赖并启动：

```powershell
cd backend
uv sync --all-extras
uv run relora dev
```

另开一个终端安装并启动前端：

```powershell
pnpm install
pnpm --dir frontend dev
```

访问 `http://127.0.0.1:5173`。首次使用时创建 Relora 管理员密码，再完成
Telegram 登录。后端 API 与 OpenAPI 文档位于 `http://127.0.0.1:8000` 和
`http://127.0.0.1:8000/docs`。

开发服务被限制为 loopback 地址。当前版本不提供应用层静态加密，也不应直接
暴露在公网。

## AI 配置

AI 默认关闭。可连接 Ollama 或其他 OpenAI-compatible endpoint；本地
embedding 是可选依赖。配置前请阅读界面中的数据范围提示，以及 Telegram 的
[内容许可条款](https://telegram.org/tos/content-licensing) 和
[API 条款](https://core.telegram.org/api/terms)。个人运行或开源并不自动代表
满足聊天中其他参与者的内容授权要求。

Relora 不使用 Telegram 数据训练或微调模型。远程模型的保留、训练和隐私策略
由部署者选择的供应商决定。

## 测试

```powershell
cd backend
uv run pytest

cd ..
pnpm --dir frontend test
pnpm --dir frontend build
```

自动测试必须使用 Fake Telegram Gateway，不能使用真实账号或真实聊天内容。

可选的 10 万条中英混合本地检索基准（不计 Telegram、LLM 或模型网络耗时）：

```powershell
cd backend
uv run python benchmarks/search_benchmark.py
```

脚本会生成一次性 SQLite 数据库，预热后分别验证关键词搜索 p95 `<250ms`
和 FTS + sqlite-vec 混合检索 p95 `<500ms`，结束后自动删除基准数据。

## 缓存语义

- `live_update`：连接后收到的新消息。
- `history_page`：浏览时完整获取的连续历史页。
- `server_search`：Telegram 关键词搜索命中的孤立消息。
- `ask_scan`：为有界 Ask 补取的连续历史。
- `today_window`：Today 补取的当天窗口。

只有能够由历史分页链证明连续的内容才会扩展 `history_segments`。Telegram
搜索命中的单条消息会进入本地 FTS，但不会证明它前后的历史已缓存。所有
Search/Ask 响应均携带 `Coverage`，说明实际扫描范围、数量、是否完整和限制。

## 项目状态与边界

该项目仍处于早期开发阶段。当前不支持多账号、多用户、Secret Chats、完整
媒体客户端体验、Telegram 写操作或公网部署。后续计划是在只读数据链稳定后，
加入 People Memory、Action Proposal，以及必须人工确认的 Send/Reply/Forward。

Relora 使用 Telegram API，但与 Telegram 无隶属、赞助或认可关系，也不使用
Telegram 官方 Logo。

## License

[Apache License 2.0](LICENSE)
