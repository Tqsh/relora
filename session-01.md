# Session 01：首版 MVP 实现功能

## 项目基础

- Python 3.12、FastAPI、Telethon 1.44 后端。
- Vue 3、TypeScript、Vite 前端。
- SQLite WAL、FTS5，以及可选 FastEmbed 和 sqlite-vec。
- 单用户、单 Telegram 账号、单进程、单 worker。
- Apache-2.0 开源项目基础结构。

## 管理员与安全

- 管理员首次初始化与登录。
- 服务端 Session、CSRF 和登录状态管理。
- 开发服务限制在本机访问。
- 敏感配置、Telegram Session、数据库和附件目录排除版本控制。
- 所有读取功能禁止发送消息、修改 Telegram 状态或标记已读。

## Telegram 对接与初始化

- Telegram 手机号、OTP 和可选 2FA 登录。
- Telethon Session 保存与自动续连。
- 初始化 dialogs、contacts 和聊天 top message。
- 启动时执行 `catch_up()`，但不全量回填历史消息。
- 实时接收所有聊天的新消息。
- 同步消息编辑和删除事件。
- 未打开、静音或归档聊天的新消息也会进入本地缓存。

## 消息缓存与 Chats

- Telegram 作为完整数据源，SQLite 作为持久客户端缓存。
- 打开聊天时先展示本地缓存，再刷新最新 50 条。
- 向上滚动时每次加载更早 50 条。
- 支持指定消息附近的上下文补取和跳转。
- 使用 `message_sources` 记录消息进入缓存的来源。
- 使用 `history_segments` 记录已证明连续的历史区间。
- Telegram Search 的孤立命中不会扩大完整缓存区间。
- 删除消息时清除正文、FTS、向量和附件，只保留最小墓碑。

## Search

- SQLite FTS5 本地全文搜索。
- Telegram 聊天内和全局关键词搜索。
- 本地结果立即返回，Telegram 结果随后通过 SSE 加入。
- 按账号、聊天和消息 ID 去重。
- 使用 RRF 合并本地与 Telegram 排名。
- 标注结果来自“本地”“Telegram”或两者。
- 支持聊天、时间和附件类型筛选。
- 离线时只搜索本地缓存。
- 支持 1–2 字中文查询和 FTS 特殊字符容错。

## Ask

- 支持指定聊天、时间范围和全局问题。
- 指定范围时检查缓存覆盖缺口并按需补齐历史。
- 全局 Ask 使用本地混合检索和 Telegram 关键词搜索。
- 单次默认最多扫描 5,000 条消息。
- 每次模型调用最多处理 100 条消息，并受 token 上限约束。
- 超长消息拆分后仍保留同一个原消息证据 ID。
- 多批次先生成 findings，再逐层归并答案。
- 每项结论保留原消息证据引用。
- 扫描不完整时返回部分答案和 Coverage。
- 支持通过持久游标继续扫描，不重复处理旧批次。
- 编辑或删除消息时使相关答案和证据失效。
- AI 未配置时保留关键词证据检索能力。

## Today

- Needs Reply：私聊、提及和回复关系规则。
- Important Updates：用户关注的群和频道。
- Files & Links：从结构化消息元数据生成。
- Topics：仅在 AI 已配置时生成。
- 机器人、静音和归档聊天默认不进入 Today。
- Today 当天窗口具有数量限制和 Coverage 状态。

## 附件与语义检索

- 附件默认只缓存元数据。
- 用户打开附件时按需下载。
- 附件缓存使用 2GB LRU。
- 媒体被替换或删除时清理旧附件缓存。
- FTS5 支持中英混合关键词搜索。
- 可选 384 维多语 embedding 和 sqlite-vec 检索。
- sqlite-vec 不可用时自动降级为 FTS，不阻止应用启动。

## 后台任务与实时状态

- 持久化 jobs、Ask runs 和批次状态。
- 应用重启后恢复未完成任务。
- SSE 推送同步、Search、Ask 和缓存失效事件。
- SSE 支持事件快照、重连和最终状态恢复。
- 离线时仍可启动并浏览缓存。
- Telegram 不可用时明确标注远程能力不可用，不伪装完整覆盖。

## Settings 与前端

- Today、Search / Ask、Chats、Settings 页面。
- 管理员设置和 Telegram 登录流程。
- Telegram 连接与同步状态展示。
- Search / Ask 扫描限制和 AI 配置。
- 缓存清理与附件缓存管理。
- 深色、浅色主题和移动端适配。

## 工程验证

- Fake Telegram Gateway 自动测试，避免使用真实聊天数据。
- 覆盖缓存分页、Search、Ask、Today、离线、编辑删除和永不 read-ack。
- Windows 为主要开发与人工验收平台。
- CI 同时覆盖 Windows 和 Linux。
- 10 万条中英混合数据的本地搜索性能基准。

## 本次未实现

- People Memory。
- Action Proposal / Action Preview。
- Send、Reply、Forward 等 Telegram 写操作。
- 多用户和多 Telegram 账号。
- Docker 与公网部署加固。
- 应用层静态加密。
- 跨频道抽样并判断“纯广告频道”的语义分类能力。

