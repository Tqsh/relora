# 消息加载机制调研

> 调研日期：2026-08-12
>
> 主题：Telegram 打开聊天时如何 refresh / 加载消息，以及 Relora 当前实现的对照。
> 相关代码：`backend/relora/telegram.py`、`backend/relora/services.py`、
> `backend/relora/repositories.py`、`frontend/src/views/ChatsView.vue`。

> 当前状态：Today 工作台已从前端入口和后端启动链路中停用。以下 Today 内容仅保留
> 为历史设计记录，不代表当前运行时行为。

## 一、Telegram 官方（协议层）的加载机制

Telegram 客户端（官方 App、TDlib、Telethon）底层都是同一个 MTProto 协议，
打开聊天的流程如下。

### 1. 打开聊天 = 先显示缓存，再拉最新页

```text
打开聊天
  ├─ 本地数据库读缓存 → 立即渲染（秒开，离线也能看）
  └─ 请求 messages.getHistory(peer, limit=50, offset_id=0)
       ├─ 返回最新一页（"最新一条"在页底）
       └─ 若返回数 == 请求数 → 还有更早 → has_more=true
```

- `offset_id=0` 表示"从最新开始"；向上滚动时传 `offset_id=最后一条的id` 拉更早的页。
- 消息 ID 在同一聊天内单调递增（服务端分配），所以可以当游标。
- **ID 不连续 ≠ 缺消息**：被删消息的 ID 会留空洞，客户端不能用"ID 相邻"证明连续。

### 2. 滚动加载（向上翻历史）

```text
滚动到顶部附近
  └─ messages.getHistory(offset_id=当前最旧条目的id, limit=50)
       └─ 新页合并到列表顶部，滚动位置保持不跳动
```

客户端一般会**预取**（离顶部还有一屏就开始拉下一页）+ 列表虚拟化。

### 3. 实时更新 = 增量差分（不是全量刷新）

Telegram 用 **pts（update 序列号）** 做增量同步：

- 连接时 `updates.getState` 拿当前 pts。
- 断线重连后 `updates.getDifference` 拉取**断线期间的增量**。
- 在线时服务端**推送** `Updates` 事件：新消息 / 编辑 / 删除。
- 客户端据此**增量更新**本地缓存和界面——**不会重新拉整个聊天**。

### 4. 历史空洞（History Hole）

TDlib 里维护每个聊天的消息位置表，若出现 `[5..9]` 有、`[1..4]` 缺的情况
（比如第一次只拉到一部分），就标记一个 **hole**，等用户滚动到缺口附近时再
`getHistory` 回填。拉回来的页和已有段之间**靠游标桥接，不靠 ID 连续性**。

---

## 二、Relora 的实现

### 打开聊天（`ChatsView.vue` 的 `loadChat`）

```text
1. GET /chats/{id}/messages(limit=50)      ← 读本地 SQLite 缓存
   └─ 立即显示 + 滚到底部                     ← 秒开
2. POST /chats/{id}/hydrate (latest)        ← 联网拉 Telegram 最新一页
   └─ 合并进列表（按 id 去重 mergeMessages）
3. 若 URL 带 ?message=xxx → hydrate(context) ← 跳到指定消息附近
```

与官方一致：先缓存秒开、再后台拉最新页合并。

### 向上翻历史（`loadOlder`）

```text
hydrate(before_message_id=next_cursor)   ← 等价于 getHistory(offset_id=…)
```

`TelegramGateway.hydrate` 用 Telethon `iter_messages(entity, limit, offset_id)`，
`has_more` 判定、`next_cursor` 游标——与官方分页语义一一对应。

### 实时更新（`services.py` + `telegram.py`）

```text
Telethon 事件: NewMessage / MessageEdited / MessageDeleted
  → services.on_message / on_delete
  → 增量 upsert 到 SQLite（编辑时删 FTS 重建 = 失效派生数据）
  → SSE 推送 message.updated / message.deleted 到前端
  → 前端 openEventStream 订阅，增量更新界面
```

断线 catch-up 只做 update 重放（`catch_up`），不重拉历史——与官方
`getDifference` 思路一致。

### 历史连续性的诚实建模（`repositories.add_history_segment`）

- 只有 `history_page` / `ask_scan` / `today_window` 三种来源才能扩展
  `history_segments`。
- **用 `bridge_message_id`（拉取时用的游标）桥接相邻页**，代码注释明确：
  "Telegram IDs naturally contain gaps"。
- 搜索结果等孤立消息**永远不**扩展连续性段，避免把孤立命中伪装成完整历史。

---

## 三、对比表

| 环节 | Telegram 官方 | Relora | 一致？ |
|------|--------------|--------|--------|
| 打开聊天 | 缓存秒开 + getHistory 最新页 | 缓存秒开 + hydrate latest | ✅ |
| 向上翻历史 | getHistory(offset_id) 分页 | hydrate(before_message_id) 分页 | ✅ |
| 实时消息 | Updates 增量推送 + pts 差分 | Telethon 事件 → 写库 → SSE | ✅ |
| 断线重连 | getDifference 增量 | catch_up 重放 | ✅ |
| 历史空洞 | TDlib hole + 游标回填 | bridge_message_id 桥接段 | ✅ |
| 首页 Today | 只维护 dialog top_message，不遍历所有对话 | 原实现遍历 200 对话逐个拉历史 | ❌ 原设计过度 |

---

## 四、对 Today 卡顿的定位

官方客户端**从不**在打开首页时遍历所有对话拉历史——它只维护 dialog 列表的
`top_message`（最新一条），新消息靠增量推送。而 Relora 的
`TodayService._refresh_window` 把"每个对话的当天窗口"当成浏览动作逐页
hydrate，等于把 200 个聊天的 getHistory 串行跑一遍，首次打开 Today 会
阻塞数十秒到数分钟。

当前处理：Today 已整体停用。应用默认进入 Chats，后端不初始化或挂载
`TodayService`，因此启动阶段不会触发 Today 查询或窗口构建。

推荐的长期方案（对应官方"先缓存、后增量"模式）：

```text
build() 立即返回缓存 + coverage 标注"刷新中"
  └─ 后台任务执行窗口补全（串行遍历对话）
       └─ 完成后发布 today.refreshed 事件
            └─ 前端 TodayView 订阅事件自动 refetch
```

这样首次打开 Today 秒开显示缓存，数据在后台补，补完自动更新，不再阻塞首屏。
