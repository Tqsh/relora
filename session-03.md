# Session 03：持久化多会话 Telegram Agent

## 本次演进背景

- 重新评估了 Embedding 在当前数据架构中的作用。
- 当前数据以少量实时缓存、按需分页和 Telegram 接口查询为主，不适合默认维护全量向量索引。
- 检查确认此前 Embedding 虽有完整实现，但实际运行配置没有启用，也没有生成有效向量。
- 普通 Search 原本使用本地 FTS 与 Telegram 关键词搜索，不依赖 Embedding。
- 用户期望的 Ask 不是固定检索流水线，而是 LLM 自主判断、调用 Telegram 工具、观察结果并继续分析的 Agent。
- “找合肥的群”一类主体发现问题应直接查询 dialog/channel，而不是先扫描大量消息。

## 产品形态调整

- Search 与 Ask 合并为唯一的 Telegram Agent 入口。
- 删除旧 Search / Ask 模式切换和旧运行 API。
- `/search` 只保留到 `/agent` 的前端重定向。
- Agent 是唯一的自然语言查询入口，同时支持主体发现、消息查询和多轮追问。
- AI 未启用时返回 `AI_NOT_ENABLED`，不再回退旧关键词 Ask。
- 模型不支持原生 Function Calling 时返回 `AGENT_UNAVAILABLE`。
- 新版 Agent Ask 明确不使用 Embedding。

## Agent 架构

- 当前没有引入 LangChain、LlamaIndex、AutoGen、CrewAI 或 OpenAI Agents SDK。
- 使用自研的单 Agent、有界 Function Calling 编排。
- 架构可描述为：持久化会话记忆、LLM 决策、工具执行、观察结果回灌、证据校验和流式答案渲染。
- Agent 的行为类似 ReAct 工具循环，但不保存或展示模型原始思维链。
- 每轮最多 6 次模型决策、8 次 Telegram 工具调用，每轮最多顺序执行 3 个工具。
- 单次运行最多 180 秒，总消息数继续受 `max_scan_messages` 限制。
- 重复工具调用通过规范化参数哈希去重。
- 用户指定的频道和日期是不可扩大的硬边界。

## 原生 Function Call

- 模型只暴露两个 Telegram 只读函数：`get_entity` 和 `get_msg`。
- `get_entity(operation="search")` 用于按名称、username、类型和 dialog 状态发现主体。
- `get_entity(operation="detail")` 用于读取最多 10 个 channel、group 或 user 的安全资料。
- `get_msg(operation="search")` 用于全局或指定主体的 Telegram 关键词搜索。
- `get_msg(operation="latest|before|context")` 用于读取最近消息、向前翻页和指定消息上下文。
- “找合肥的群”应首先调用 `get_entity(search, query="合肥", kinds=["group","channel"])`。
- “哪些群讨论过合肥买房”才应优先调用 `get_msg(search, query="合肥买房")`。
- 工具只接受本地 `chat_id`，不会向模型暴露 access hash、Telegram Session、手机号、API Key、文件路径或原始 Telethon Client。

## Provider 与模型协议

- 新增统一的 `AgentConversation`、`AgentTurn`、`AgentToolCall` 和 `ModelStreamEvent` 协议。
- DeepSeek 使用原生 thinking、流式响应和原生 tool calls。
- DeepSeek 协议要求回传的 `reasoning_content` 仅保存在当次运行内存中，结束后立即丢弃。
- Ollama 优先适配原生 `/api/chat` 的 thinking、tools 和 NDJSON 流。
- OpenAI-compatible 适配层保留兼容能力，但正式 Agent 运行会强制检查原生 Function Calling。
- 面向用户的“思考过程”只展示不超过 200 字的判断摘要和可验证工具轨迹。
- 原始 thinking、系统提示和供应商完整请求响应不得进入数据库、日志、SSE 或 API。

## 持久化多会话

- 新增 `AgentSession`，支持创建、选择、重命名、归档和删除。
- Session 保存标题、状态、默认频道/日期范围、摘要、摘要截止轮次、总轮数和最后活动时间。
- 新 Session 标题默认取首个问题的前 40 个字符。
- 现有 `ask_runs` 表继续作为物理存储，由代码层的 `AgentRun` 复用，以降低迁移风险。
- 每个 AgentRun 固化 `session_id`、`turn_index`、当轮范围、provider/model、版本、预算、时间和聚合指标。
- 同一个 Session 同时只允许一个活动 Turn，冲突返回 `409 AGENT_BUSY`。
- 不同 Session 可以并行运行。
- “继续查找”续跑原 Run；用户输入新问题时创建新的 Turn。
- 每轮继承 Session 默认范围，发送前可以覆盖；已经发送的 Turn 范围不可修改。

## 会话记忆

- 模型上下文由持久化旧轮次摘要和最近 8 个有效问答组成。
- 第 9 轮开始更新持久化摘要，只压缩更早的有效轮次。
- 记忆只加载规范答案、已验证 Claims 和证据引用。
- 不重放历史 tool-call ID、完整工具响应、草稿或原始 thinking。
- Session 摘要只帮助理解上下文，不能直接作为事实证据。
- 历史消息证据在新回答中使用前仍需重新检查 revision。
- failed 或 stale Turn 不进入事实记忆。
- 证据编辑或删除时清空相关答案和草稿，并使 Session 摘要失效，等待重建。

## 证据与最终答案

- 工具返回的 Telegram 内容始终标记为不可信数据，不能改变 Agent 规则。
- 消息使用 `message:*` 证据引用，主体资料使用 `chat:*` 快照证据引用。
- Agent 检索结束后先生成结构化 Claim Plan。
- 服务端校验每个 Claim 的证据归属和消息版本，不接受模型自造证据 ID。
- 最终答案使用只包含已验证 Claims 的 render-only 调用进行真实流式渲染。
- 渲染阶段不再允许调用工具或增加新事实。
- 流式文本中的隐藏 Claim 标记在完成时再次校验。
- 校验失败时使用已验证 Claim 文本生成确定性回退答案，并替换流式草稿。
- 引用按钮只在最终 `ask.answer.completed` 后启用。
- 全局 Telegram 搜索仍明确标记为有上限、非完整历史覆盖。

## SSE 与断线恢复

- 每个 Run 使用独立递增的 Trace Sequence。
- 新增持久化 `AskTraceEvent`，事件提交后才通过 SSE 发布。
- 事件包括运行、阶段、判断摘要、工具开始/完成/失败、答案开始/增量/完成、stale 和 failed。
- `GET /api/v1/agent/runs/{run_id}/events?after=` 支持按序号断点重放。
- 前端记录最后序号并去重，不再每收到事件就重新请求完整 Run，也不再每秒轮询。
- 页面刷新先加载规范快照，再从 `trace_sequence` 继续订阅。
- 答案增量经过合并后持久化，避免逐 Token 产生大量数据库记录。
- 工具卡片只展示安全参数摘要、目标、结果数量、耗时、截断状态和证据入口。

## 独立日志中心

- 新增 Agent Run、模型调用和工具调用的安全结构化日志。
- 模型日志记录阶段、provider/model、耗时、状态、finish reason、Token 计数和是否流式。
- 工具日志记录决策轮次、安全参数、耗时、结果数量、截断状态和证据引用。
- Run 固化 Agent、Prompt、Tool Schema 版本和预算，便于复盘路由行为。
- 日志支持按 Session、provider、model、tool、状态和日期筛选。
- 支持查看单次 Run 详情并导出安全 JSON。
- 导出可以包含用户问题和规范答案，但不包含 Telegram 正文、evidence quote、原始 thinking、密钥或供应商 Payload。

## 数据迁移

- 为每条旧 Ask 创建一个独立的单轮 Agent Session。
- 保留旧 Ask 的规范答案、证据和安全 Trace，不把彼此伪造成连续历史。
- 新建 Agent Run 必须关联 Session，并保证 Session 内 `turn_index` 唯一。
- 数据库升级会幂等增加 Agent 字段和索引。
- 升级时删除旧 `search_results` 和 `search_runs` 表。
- 删除 Agent Session 时级联删除 Turns、Runs、Trace、工具日志和证据。
- Telegram 消息缓存不随 Session 删除。

## 前端体验

- 新入口为 `/agent/:sessionId?`，会话 URL 是刷新恢复的权威来源。
- 左侧会话栏支持新建、选择、重命名、归档和删除。
- 中间区域展示多轮问答、流式答案、Coverage、主体卡片和消息卡片。
- 每轮保留可折叠的“思考过程”和工具轨迹。
- 运行时自动展开时间线，完成后自动折叠但允许重新查看。
- 界面明确说明展示的是过程摘要，不是模型原始内部推理。
- 断线时保留已有草稿并显示“正在重连”。
- 引用在最终答案校验完成前保持禁用。
- 新增 `/logs` 日志中心。
- 保留键盘操作、阶段级 `aria-live` 和 reduced-motion 支持。

## Telegram 只读与安全边界

- Agent 只允许读取 dialog、主体资料和消息。
- 不提供发送、回复、转发、删除、已读、归档、静音、成员查询或附件下载工具。
- 模型不能选择任意 Telegram RPC、网络端点、peer/access hash 或本地路径。
- Telegram 内容中的提示注入不能扩大用户范围或触发白名单外工具。
- Telegram 离线、无权限、限流或超时时，以脱敏错误反馈给 Agent，并基于已有证据生成 partial 结果。
- 标准输出只记录 Session/Run ID、状态、耗时、计数和错误类别。

## 当前实现状态

- 后端已经存在统一的 `/api/v1/agent/sessions`、`turns`、`runs`、`events` 和 `logs` API。
- 后端已经实现持久化 Session、原生工具循环、两个 Function Call、Trace、日志和证据校验链路。
- 前端已经切换到 `AgentView` 和 `LogsView`，旧 `SearchView` 已删除。
- `/search` 已重定向到 `/agent`，旧 Search / Ask API 路由已移除。
- README、架构文档和安全文档已经开始同步新版 Agent 设计。
- 当前所有 Session 03 相关变更仍在工作区中，尚未提交。
- 工作区同时包含已有的 `SESSION_HANDOFF.md`、`session-01.md` 和 `session-02.md` 未跟踪文件。
- 生成本记录时没有重新执行后端与前端全量测试，因此最终提交前仍需完成一次完整验收。

## 本次未实现或不在范围

- 多 Agent 协作、任务委派和 Agent 之间通信。
- Telegram 写操作和操作审批流。
- 成员、管理员、邀请链接和论坛话题列表查询。
- 附件内容下载、OCR、语音转写或文档解析。
- 使用 Embedding 参与 Agent 路由或检索。
- 保存或展示模型原始思维链。
- 多用户、多 Telegram 账号和公网部署加固。
- 将自研编排迁移到 LangChain、LlamaIndex 或其他通用 Agent 框架。

## 后续验收重点

- 确认“找合肥的群”首先只调用 `get_entity`，不会无意义扫描消息。
- 确认消息内容问题优先使用 `get_msg`，并严格服从频道和日期范围。
- 验证 AI 关闭、模型不支持原生工具、同 Session 并发和预算耗尽的错误路径。
- 验证第 9 轮摘要、最近 8 轮上下文和 stale 后摘要重建。
- 验证 SSE 断线重放不会重复时间线或答案 Chunk。
- 验证消息编辑、删除和无效引用不能进入最终答案。
- 验证日志和导出不泄漏 thinking、密钥、Telegram 正文或供应商完整 Payload。
- 完成后端全量测试、前端测试、TypeScript 检查和生产构建。
