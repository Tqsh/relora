# Relora 会话交接

最后更新：2026-08-12（Asia/Shanghai）

## 新会话使用方式

在同一工作目录 `D:\Code\AiCode\Codex\Relora` 中开启新会话，然后发送：

```text
请先完整读取 SESSION_HANDOFF.md、README.md 和 docs/architecture.md，
再检查 git status 与当前实现。先复述你理解的当前状态；除非我明确说
“修改”或“实现”，否则只分析和讨论，不要改动文件。
```

仓库文件是实现事实的最终来源；本文件用于交接产品意图、近期上下文和工作边界。

## 项目摘要

Relora 是个人、自托管、本地优先的 Telegram 信息工作台：Telegram 是完整数据源，
本地 SQLite 是稀疏、持久的客户端缓存。登录后不回填全部历史；实时消息、浏览、
Search、Ask 和 Today 按需把消息载入本地。

当前 MVP：

- Python 3.12、FastAPI、Telethon 1.44、SQLAlchemy。
- Vue 3、TypeScript、Vite、Pinia、TanStack Vue Query。
- SQLite WAL、FTS5，以及可选的 FastEmbed/sqlite-vec。
- 单用户、单 Telegram 账号、单进程和单 Uvicorn worker。
- 页面包括 Today、Search/Ask、Chats、Settings。
- Apache-2.0；Windows 是主要开发和人工验收平台。

## 已确定的设计边界

- 当前版本只读：禁止发送、回复、转发、归档、静音、删除、反应和 read-ack。
- `TelegramActor` 独占 Telethon Client 与 Session；不得让多个 worker 共用 Session。
- 打开聊天只刷新最新页，向上滚动才获取更早历史；搜索孤立命中不得扩大
  `history_segments`。
- 更新状态追平只代表实时事件已同步，不代表 Telegram 历史已完整缓存。
- Search 先返回本地 FTS，再联邦查询 Telegram，并按账号、聊天、消息 ID 去重。
- Ask 必须报告 Coverage、扫描数量、实际时间范围、限制和 continuation cursor；
  全局 Ask 不得声称完整覆盖 Telegram 历史。
- 删除上游消息时清除正文、附件、FTS、向量与派生证据，只保留最小墓碑。
- AI 默认关闭；使用云端模型时必须明确展示供应商和发送的数据范围。
- People Memory、Action Proposal、真实外发、Docker 和公网部署加固均属于后续阶段。

更完整的稳定设计见 `README.md`、`docs/architecture.md` 和 `docs/security.md`。

## 当前仓库基线

- 分支：`main`，跟踪 `origin/master`，添加本文件前领先 1 个提交。
- HEAD：`2c178dd` — `fix(events): expire snapshots immediately when TTL is zero or negative`。
- 添加本文件前工作区干净；本文件本身在提交前会显示为新增文件。
- 本次只创建交接记录，没有运行测试，也没有修改产品代码。
- 需要验证时使用 README 中的命令：后端 `uv run pytest`，前端
  `pnpm --dir frontend test` 和 `pnpm --dir frontend build`。

## 最近一次 Ask 问题诊断

复现问题：

```text
帮我找出现在纯粹是广告的的channel
```

观察结果：

- Ask 运行并非卡死，而是以 0 条候选消息完成，页面显示“未找到足够信息”。
- 当前全局 Ask 主要把问题转换为 Telegram 关键词查询；连续中文整句容易成为
  几乎无法命中的字面搜索词。
- “哪些频道主要/完全是广告”属于跨频道抽样、聚合和内容分类，不是普通消息
  关键词检索。
- 诊断时本地 AI provider 处于 disabled，且没有可用 Chat 模型；确定性回退只能
  做字面证据匹配，不能可靠判断频道整体内容类型。

当前结论：这是已有 Ask 能力边界与反馈文案的问题。尚未实施修复；此前尝试的
临时代码修改已经全部撤回。

若以后决定实现，应先讨论并锁定：频道采样窗口、每频道最小样本数、总扫描预算、
“疑似纯广告”的判定口径、证据展示、AI 未配置时的终态提示，以及误判处理。

## 协作与授权规则

- 用户提出“为什么”“检查一下”“分析一下”时，只允许诊断、解释和只读验证。
- 只有用户明确要求“修改”“实现”“修复”时，才可以编辑代码。
- 实施前先说明准确范围；不要把一个问题自动扩大成完整重构。
- 保留用户已有改动，先检查 `git status`，不要覆盖不相关工作。
- 不在本文件、日志、提交或回答中记录管理员密码、Telegram OTP/2FA、Session、
  `api_hash`、API Key、Cookie、消息正文或其他秘密。
- 浏览、Search、Ask、Today 和附件下载的验证不得改变 Telegram 未读状态。

## 维护规则

每次重要阶段结束时只更新以下内容，避免把完整聊天复制进来：

1. 新确认的产品或架构决策。
2. 当前分支、提交、未提交改动与验证结果。
3. 最近完成事项、未解决问题和明确下一步。
4. 新增的安全边界或用户授权限制。

