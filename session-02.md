# Session 02：DeepSeek API 设置接入

## 本次目标

- 在设置页新增 DeepSeek Chat 模型供应商。
- 用户可以直接输入 DeepSeek API Key，不再必须修改 `.env`。
- Key 验证成功后立即应用到现有 Ask 和 Today，无需重启。
- 保留 AI 总开关；保存 Key 后仍由用户手动启用 AI。
- 不新增通用多轮聊天页面，不改变 Telegram 只读边界。
- Embedding 继续默认使用本地 FastEmbed。

## DeepSeek Provider

- 固定使用官方 OpenAI-compatible 地址 `https://api.deepseek.com`。
- 支持 `deepseek-v4-flash` 和 `deepseek-v4-pro`。
- 默认模型为 `deepseek-v4-flash`。
- Chat 请求使用 Bearer 鉴权和 `/chat/completions`。
- 结构化任务使用 JSON Output。
- 关闭 thinking，并设置 `max_tokens=4096`。
- 空响应最多重试一次。
- 认证失败、余额不足、限流、超时和无效响应会转换为脱敏错误。

## Settings 与密钥管理

- `PATCH /api/v1/settings` 支持 `ai_provider="deepseek"`。
- 新增只写字段 `ai_api_key` 和 `clear_ai_api_key`。
- API 响应不会返回 Key，只返回是否已经配置。
- 密码框留空时保留原 Key；输入新值时验证并替换。
- “清除 Key”会删除本地 Key、关闭 AI，并把 Chat provider 切回 disabled。
- 新 Key 或 DeepSeek 模型变更时通过 `/models` 验证。
- 验证失败或数据库保存失败时保留旧配置和旧运行时模型。
- 并发保存设置会被串行处理，避免数据库配置与内存模型不一致。
- 不同供应商的环境变量 Key 不会被转发给 DeepSeek 或其他第三方端点。

## 本地存储与安全边界

- DeepSeek Key 保存在独立的 `AppSetting(key="ai.deepseek", secret=True)` 记录中。
- 当前仍是本机 SQLite 明文存储，没有应用层静态加密。
- SQLAlchemy 隐藏绑定参数，避免 Key 出现在 SQL 调试日志和异常信息中。
- 设置响应、后台错误、Ask 状态和日志均不得回显 Key。
- 使用界面配置 Key 时，应依赖本机文件权限和磁盘加密保护数据库及备份。
- Telegram Session、完整数据库和全部聊天历史不会发送给 DeepSeek。
- Ask/Today 只发送当前任务需要的问题、候选消息片段和证据。

## 运行时热切换

- 新增统一的 ChatModel runtime manager。
- 应用启动时从 SQLite 恢复已保存的 DeepSeek 配置。
- Key 验证和数据库提交成功后，Ask 与 Today 立即切换到新模型。
- 不需要重启 Relora。
- 单次 Ask 执行开始时固定模型快照，热切换不会让同一次回答混用模型。
- Today 每次构建开始时固定模型快照。
- 保留 Ollama、OpenAI-compatible 和测试注入模型的兼容性。
- `configured` 代表当前 Chat 模型具备必要配置；`enabled` 还要求用户已打开 AI 总开关。

## Ask 与 Today

- DeepSeek 接入现有 Telegram Ask，不新增独立 AIChat 页面。
- Ask 后台失败时结束加载动画并显示脱敏、可操作的错误。
- Today 使用 DeepSeek 生成 Topics。
- DeepSeek 故障时 Today 只跳过 AI Topics，并在 Coverage 中说明限制。
- Needs Reply、Important Updates 和 Files & Links 仍正常返回。
- 证据 ID 校验、消息编辑失效和删除失效规则保持不变。

## 前端设置体验

- AI provider 下拉框新增 DeepSeek。
- DeepSeek 模型使用 Flash/Pro 下拉选择。
- 新增密码输入框，以及“未配置”“已配置”“替换 Key”“清除 Key”状态。
- 保存期间显示连接验证状态，失败时保留输入并显示脱敏提示。
- 未完成配置时不能开启 AI 总开关。
- 首次保存并验证 Key 后，需要用户再次手动开启 AI。
- 界面明确提示消息片段会发送给 DeepSeek。
- 界面明确提示 Key 会以明文保存在本机 SQLite 中。
- 修正 Embedding provider 的 `openai-compatible` 连字符值。

## 文档与验证

- README 增加 DeepSeek 设置步骤和数据发送范围。
- `docs/security.md` 增加本地明文存储、备份和磁盘加密说明。
- Provider 测试全部使用 `httpx.MockTransport`，没有真实 DeepSeek 请求或真实 Key。
- Telegram 相关测试继续使用 Fake Telegram Gateway，不使用真实聊天数据。
- 接入完成时的验收结果：
  - 后端：74 项测试通过。
  - 前端：19 项测试通过。
  - Vue TypeScript 检查和 Vite production build 通过。

## 本次未实现

- ChatGPT 式通用多轮聊天页面。
- DeepSeek Embedding。
- 自动启用 AI；启用仍必须由用户明确操作。
- 操作系统凭据库或应用层 Key 加密。
- 自动从 DeepSeek 动态发现并展示任意模型。
- 多用户、多 Telegram 账号或公网部署能力。

## 协作复盘

- 本次需求本质上是一个设置页 API Key 接入。
- 实施过程中范围扩展到了大量并发、安全和兼容性边界，导致交付耗时过长。
- 后续类似需求应先完成最小可用链路和必要测试，再由用户决定是否继续加固。
- 用户明确要求简单实现时，不应自动扩大为完整架构重构。
