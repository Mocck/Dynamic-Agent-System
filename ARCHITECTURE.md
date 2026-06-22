# Agent Teams System Architecture

## 系统概述

基于文件系统隔离的多 Agent 协作系统。每个 Agent 通过 Inbox（文件邮箱）通信，通过 Session 持久化对话记忆，通过 Task 持久化任务状态。支持 Leader → Teammate 的分层协作模式，以及 Subagent 的后台执行模式。

---

## 1. 目录结构

```
learn-claude-code/
├── agents/
│   ├── web_ui.py                           # Web UI 服务端入口
│   ├── s09_agent_teams_fixed.py            # Agent 系统核心
│   ├── rag_recall.py                       # RAG 转录检索
│   ├── context_manager.py                  # 上下文管理器（阈值+熔断）
│   ├── micro_compact.py                    # 细粒度压缩器
│   ├── api_adapter.py                      # API 适配器（Anthropic/OpenAI）
│   ├── session_manager.py                  # Session 管理器
│   ├── multi_team_manager.py               # 多团队管理器
│   └── start_web_ui.bat                    # 一键启动脚本
│
│   ├── .team/{team_name}/                  # 团队配置 + 成员 session
│   │   ├── config.json                     # 配置（成员列表）
│   │   ├── inbox/                          # 成员收件箱
│   │   └── .sessions/{agent_name}/         # 每个 Agent 独立 session
│   │
│   ├── .sessions/                          # 全局 session（旧，兼容用）
│   ├── .tasks/{team_name}/                 # 团队任务
│   └── .transcripts/                       # 压缩后的完整转录
│
├── skills/                                 # 技能文件
└── templates/
    └── index.html                          # Web UI 前端
```

## 2. Agent 类型

| 类型 | 角色 | 生命周期 | 技术实现 |
|---|---|---|---|
| **Leader** | 团队领导，接收用户指令，分配任务 | 随 Web UI 启动，每次对话一个 session | Web UI 中的 `process_query()`，每轮调 API |
| **Teammate** | 队员，执行具体任务 | `spawn_teammate` 创建，持续运行直到 `dismiss` 或 shutdown | `teammate_loop()` 后台线程，轮询 inbox |
| **Subagent** | 子 Agent，一次性后台任务 | 单次调用，返回摘要 | `run_subagent()` 单次 API 调用 |

## 3. 通信机制（MessageBus）

基于**文件邮箱**的异步通信：

```
队员A.send_message("队员B", "...")
  → 写入 .team/crypto/.sessions/队员B.inbox/ (实际是 inbox/{to}.jsonl)

队员B.read_inbox()
  → 读取并清空自己的 inbox 文件
```

所有 `{name}.jsonl` 文件存储在 `.team/{team}/inbox/` 目录下。心跳线程会扫描整个 inbox 目录。

## 4. Agent 运行流程

### Leader（Web UI）

```
服务器启动 → start_heartbeat() → 全局 daemon 线程（每 5 秒扫 inbox + 查队员状态）

用户输入
  │
  ├─ switch_to_team(team_name) → 切换全局 TEAM/BUS/TASKS
  ├─ 每轮 AI 调用前：
  │     ├─ microcompact()        → 删旧工具结果
  │     └─ 检查 token > 80%   → full compact 总结
  │
  ├─ Agent Loop（最多 15 轮）
  │     ├─ 调 API（流式输出给前端）
  │     ├─ 执行工具 → 发回前端 tool_status
  │     └─ 有工具调用 → 继续下一轮
  │
  ├─ Auto-save session → .team/{team}/.sessions/lead/
  └─ 返回 → 后台 heartbeat 会自动监测队员完成情况，自动续联
```

### Teammate（后台线程）

```
spawn_teammate(name, role, prompt)
  ├─ load_latest_messages() → 加载历史 session
  └─ teammate_loop() → 持续运行直到 stop_event
       ├─ microcompact()         → 每轮
       ├─ 检查 token > 80%    → full compact
       ├─ read_inbox() → 有信则处理
       ├─ 调 API → 执行工具
       └─ idle → sleep(5s) → 继续循环
```

## 5. Session 存储架构

### 存储路径

```
.team/{team}/.sessions/{agent}/
  ├── session_{timestamp}_{hash}.json   ← 每轮对话自动保存
```

### 保存时机

| 场景 | 保存方式 | 路径 |
|---|---|---|
| Web UI 每轮对话结束 | 自动 | `.team/{team}/.sessions/lead/` |
| Teammate 退出时 | finally 块 | `.team/{team}/.sessions/{name}/` |
| Leader 手动 `/save_session` | 按需 | 同上 |
| 前端点击 Compact | 压缩后 | 同上 |

### session 内容

```
session_xxx.json:
{
  "session_id": "...",
  "created_at": 1234567890,
  "messages": [{"role": "user|assistant", "content": "..."}, ...],
  "metadata": {"team_name": "...", "agent_name": "...", "description": "..."}
}
```

messages 在保存时：
- 正常：完整对话 + 工具结果（microcompact 只删旧工具结果）
- full compact 后：只剩 LLM 摘要 + .transcripts/ 里有完整转录

## 6. 压缩机制（3 Layers + 2 Sub-layers）

```
Layer 1: Microcompact（每轮自动，无损）
  ├─ Time-based: 10min 无活动 → 删旧工具结果，保留 8 个
  └─ Count-based: 累积 20 个工具 → 保留 10 个

Layer 2: 阈值监控（只读）
  60%  warning  → 前端黄条
  75%  error    → 前端红条
  80%  auto     → 触发 Layer 3
  90%  blocking → 阻止对话，强制压缩

Layer 3: Full Compact（LLM 总结，有损）
  ├─ 原始对话完整写入 .transcripts/{agent}_transcript_{ts}.jsonl
  ├─ LLM 总结为 3072 token 摘要
  └─ 摘要替换原对话，LLM 可用 recall_transcript 回溯

记忆保护：full compact 后仍可通过 recall_transcript + RAG 找回历史细节
```

### 各 Agent 的压缩策略

| Agent | microcompact | full compact |
|---|---|---|
| Leader (Web UI) | 每轮 | token > 80% |
| Teammate | 每轮 | token > 80% 或消息 > 150 |
| CLI Lead | 每轮 | token > 80% 或消息 > 200 |
| Subagent | 无（短生命周期） | 无 |

## 7. 工具系统

### 工具定义

工具分为三个层级：

```
CHILD_TOOLS      → Subagent 可用（bash, read_file, write_file, todo）
TEAMMATE_TOOLS   → CHILD_TOOLS + 通信工具（send_message, read_inbox, spawn_subagent）
LEAD_TOOLS       → TEAMMATE_TOOLS + 管理工具（spawn/dismiss/list/broadcast + task + team + transcripts）
```

### 工具处理器（TOOL_HANDLERS）

所有工具绑定到全局 `TEAM`/`BUS`/`TASKS`。通过 `switch_to_team()` 切换上下文，确保工具操作正确的团队。

## 8. Heartbeat 机制

### 全局后台线程（服务器启动时创建）

```
启动 → start_heartbeat() → daemon 线程每 5 秒循环

每轮检查（对所有活跃 session）：
  ├─ 1. 扫描 .team/{team}/inbox/*.jsonl → 有新消息？
  │     └─ 注入 leader session → auto-process_query("Read inbox")
  ├─ 2. 队友全部完成 (shutdown)？
  │     └─ 通知 leader → auto-process_query("Check progress")
  └─ 3. 无活跃 session → 继续等待
```

`_heartbeat_active` 防止递归触发。

## 9. RAG 转录检索

### Pipeline

```
recall_transcript(agent_name, keyword)
  │
  ├─ TranscriptRAG（全局单例，懒加载）
  │     ├─ 加载 .transcripts/*.jsonl
  │     ├─ RecursiveCharacterTextSplitter (500 chars, 50 overlap)
  │     ├─ 嵌入模型: intfloat/multilingual-e5-large-instruct (1.1GB)
  │     ├─ query → "query: {keyword}", doc → "passage: {text}"
  │     ├─ FAISS IndexFlatIP → cosine similarity top-5
  │     └─ 索引持久化到 .transcripts/.rag_index/
  │
  └─ 无依赖时降级关键词搜索
```

### 默认限制

| 参数 | 值 |
|---|---|
| `max_tokens` API 输出 | 8192 |
| 压缩摘要 token | 3072 |
| RAG 召回每条 | ≤ 1200 字符 |
| RAG 总返回 | ≤ 3000 字符 |
| Heartbeat 最长监控 | 10 分钟 (120 × 5s) |
| Agent Loop 最大轮数 | 15 |

## 10. 团队管理

### 生命周期

```
create_team(name) → .team/{name}/config.json + inbox/
  ├─ switch_to_team(name) → 切换全局 TEAM
  ├─ spawn_teammate(name, role, prompt)
  │     ├─ 加入 config.json
  │     ├─ 启动 teammate_loop 后台线程
  │     └─ 加载历史 session
  ├─ dismiss_teammate(name)
  │     ├─ 发送 stop_event
  │     └─ 从 config.json 移除
  └─ delete_team(name)
        ├─ shutdown_all()
        └─ 删除整个目录
```

### 状态机

```
starting → working ←→ idle (轮询 inbox)
               ↓ error
               ↓ shutdown (停止)
```

后台线程：`while not stop_event.is_set()`，每次遍历检查 inbox。

## 11. Web UI 前端

### 页面组件

```
┌─ Sidebar (左) ───────────────┬─ Chat (中) ───────┬─ Stats (右) ─┐
│  Teams 列表                   │  消息流（流式）   │  Token 占用  │
│  Sessions 下拉                │  输入框 + 发送    │  消息计数    │
│  Skills                       │                   │  上下文窗口  │
│  Team Members 列表            │                   │  Compact 按钮 │
└──────────────────────────────┴───────────────────┴──────────────┘
```

### 前端轮询（自动更新）

| 内容 | 间隔 |
|---|---|
| Sessions 列表 | 10s |
| Teams 列表 | 15s |
| Team Members | 15s + 对话完成后立即刷新 |

## 12. Task 系统

```
.tasks/{team_name}/
  ├── task_1.json    {"id":1, "subject":"...", "status":"pending", ...}
  ├── task_2.json
  └── ...

操作: create / update / list / get
依赖: blockedBy / blocks（任务阻塞关系）
```
