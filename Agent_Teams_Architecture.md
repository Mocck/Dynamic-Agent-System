# Agent Teams System Architecture
## 多Agent协作系统架构设计

---

# 目录

1. 系统概述
2. 目录结构
3. Agent类型
4. 通信机制
5. 运行流程
6. Session存储
7. 压缩机制
8. 工具系统
9. Heartbeat机制
10. RAG检索
11. 团队管理
12. Web UI
13. Task系统

---

# 1. 系统概述

## 核心理念

基于**文件系统隔离**的多Agent协作系统

### 三大支柱
- **Inbox** - 文件邮箱通信
- **Session** - 持久化对话记忆
- **Task** - 持久化任务状态

### 协作模式
- Leader → Teammate 分层协作
- Subagent 后台执行模式

---

# 2. 目录结构

```
learn-claude-code/
├── agents/
│   ├── web_ui.py                 # Web UI 服务端入口
│   ├── s09_agent_teams_fixed.py  # Agent 系统核心
│   ├── rag_recall.py             # RAG 转录检索
│   ├── context_manager.py        # 上下文管理器
│   ├── micro_compact.py          # 细粒度压缩器
│   ├── api_adapter.py            # API 适配器
│   ├── session_manager.py        # Session 管理器
│   ├── multi_team_manager.py     # 多团队管理器
│   └── start_web_ui.bat          # 一键启动脚本
│
│   ├── .team/{team_name}/        # 团队配置 + 成员
│   │   ├── config.json           # 成员列表配置
│   │   ├── inbox/                # 成员收件箱
│   │   └── .sessions/{agent}/    # Agent独立session
│   │
│   ├── .sessions/                # 全局session（兼容）
│   ├── .tasks/{team_name}/       # 团队任务
│   └── .transcripts/             # 压缩后完整转录
│
├── skills/                       # 技能文件
└── templates/
    └── index.html                # Web UI 前端
```

---

# 3. Agent 类型

| 类型 | 角色 | 生命周期 | 技术实现 |
|:---|:---|:---|:---|
| **Leader** | 团队领导，接收用户指令，分配任务 | 随Web UI启动，每轮对话一个session | Web UI中的`process_query()`，每轮调API |
| **Teammate** | 队员，执行具体任务 | `spawn_teammate`创建，持续运行直到`dismiss` | `teammate_loop()`后台线程，轮询inbox |
| **Subagent** | 子Agent，一次性后台任务 | 单次调用，返回摘要 | `run_subagent()`单次API调用 |

---

# 4. 通信机制（MessageBus）

## 基于文件邮箱的异步通信

```
队员A.send_message("队员B", "...")
  → 写入 .team/crypto/.sessions/队员B.inbox/
    （实际是 inbox/{to}.jsonl）

队员B.read_inbox()
  → 读取并清空自己的inbox文件
```

### 特点
- 所有`{name}.jsonl`存储在`.team/{team}/inbox/`
- 心跳线程扫描整个inbox目录
- 异步、可靠、持久化

---

# 5. Agent 运行流程

## Leader（Web UI）

```
服务器启动 → start_heartbeat() → 全局daemon线程（每5秒扫inbox）

用户输入
  │
  ├─ switch_to_team(team_name) → 切换全局TEAM/BUS/TASKS
  ├─ 每轮AI调用前：
  │     ├─ microcompact() → 删旧工具结果
  │     └─ token>80% → full compact总结
  │
  ├─ Agent Loop（最多15轮）
  │     ├─ 调API（流式输出给前端）
  │     ├─ 执行工具 → 发回前端tool_status
  │     └─ 有工具调用 → 继续下一轮
  │
  ├─ Auto-save session → .team/{team}/.sessions/lead/
  └─ 返回 → 后台heartbeat自动监测队员完成情况
```

---

## Teammate（后台线程）

```
spawn_teammate(name, role, prompt)
  ├─ load_latest_messages() → 加载历史session
  └─ teammate_loop() → 持续运行直到stop_event
       ├─ microcompact() → 每轮
       ├─ token>80% → full compact
       ├─ read_inbox() → 有信则处理
       ├─ 调API → 执行工具
       └─ idle → sleep(5s) → 继续循环
```

---

# 6. Session 存储架构

## 存储路径

```
.team/{team}/.sessions/{agent}/
  └── session_{timestamp}_{hash}.json
```

## 保存时机

| 场景 | 保存方式 | 路径 |
|:---|:---|:---|
| Web UI每轮对话结束 | 自动 | `.team/{team}/.sessions/lead/` |
| Teammate退出时 | finally块 | `.team/{team}/.sessions/{name}/` |
| Leader手动`/save_session` | 按需 | 同上 |
| 前端点击Compact | 压缩后 | 同上 |

---

## Session 内容

```json
{
  "session_id": "...",
  "created_at": 1234567890,
  "messages": [
    {"role": "user|assistant", "content": "..."}
  ],
  "metadata": {
    "team_name": "...",
    "agent_name": "...",
    "description": "..."
  }
}
```

### Messages 保存策略
- **正常**：完整对话 + 工具结果
- **Full compact后**：只剩LLM摘要 + `.transcripts/`完整转录

---

# 7. 压缩机制（3 Layers + 2 Sub-layers）

```
┌─────────────────────────────────────────────────────────────┐
│ Layer 1: Microcompact（每轮自动，无损）                      │
│   ├─ Time-based: 10min无活动 → 删旧工具结果，保留8个        │
│   └─ Count-based: 累积20个工具 → 保留10个                   │
├─────────────────────────────────────────────────────────────┤
│ Layer 2: 阈值监控（只读）                                    │
│   60% warning  → 前端黄条                                   │
│   75% error    → 前端红条                                   │
│   80% auto     → 触发Layer 3                                │
│   90% blocking → 阻止对话，强制压缩                         │
├─────────────────────────────────────────────────────────────┤
│ Layer 3: Full Compact（LLM总结，有损）                       │
│   ├─ 原始对话完整写入.transcripts/{agent}_transcript_{ts}   │
│   ├─ LLM总结为3072 token摘要                                │
│   └─ 摘要替换原对话，LLM可用recall_transcript回溯           │
└─────────────────────────────────────────────────────────────┘
```

**记忆保护**：full compact后仍可通过`recall_transcript` + RAG找回历史

---

## 各Agent压缩策略

| Agent | microcompact | full compact |
|:---|:---|:---|
| Leader (Web UI) | 每轮 | token > 80% |
| Teammate | 每轮 | token > 80% 或消息>150 |
| CLI Lead | 每轮 | token > 80% 或消息>200 |
| Subagent | 无（短生命周期） | 无 |

---

# 8. 工具系统

## 三层工具架构

```
CHILD_TOOLS      → Subagent可用
  ├─ bash, read_file, write_file, todo
  
TEAMMATE_TOOLS   → CHILD_TOOLS + 通信工具
  ├─ send_message, read_inbox, spawn_subagent
  
LEAD_TOOLS       → TEAMMATE_TOOLS + 管理工具
  ├─ spawn/dismiss/list/broadcast
  ├─ task + team + transcripts
```

## 工具处理器
- 所有工具绑定到全局`TEAM`/`BUS`/`TASKS`
- 通过`switch_to_team()`切换上下文
- 确保工具操作正确的团队

---

# 9. Heartbeat 机制

## 全局后台线程

```
启动 → start_heartbeat() → daemon线程每5秒循环

每轮检查（对所有活跃session）：
  ├─ 1. 扫描.team/{team}/inbox/*.jsonl → 有新消息？
  │     └─ 注入leader session → auto-process_query("Read inbox")
  ├─ 2. 队友全部完成(shutdown)？
  │     └─ 通知leader → auto-process_query("Check progress")
  └─ 3. 无活跃session → 继续等待
```

**防递归**：`_heartbeat_active`标志防止重复触发

---

# 10. RAG 转录检索

## Pipeline

```
recall_transcript(agent_name, keyword)
  │
  ├─ TranscriptRAG（全局单例，懒加载）
  │     ├─ 加载.transcripts/*.jsonl
  │     ├─ RecursiveCharacterTextSplitter (500 chars, 50 overlap)
  │     ├─ 嵌入模型: intfloat/multilingual-e5-large-instruct (1.1GB)
  │     ├─ query → "query: {keyword}", doc → "passage: {text}"
  │     ├─ FAISS IndexFlatIP → cosine similarity top-5
  │     └─ 索引持久化到.transcripts/.rag_index/
  │
  └─ 无依赖时降级关键词搜索
```

---

## 默认限制

| 参数 | 值 |
|:---|:---|
| API输出max_tokens | 8192 |
| 压缩摘要token | 3072 |
| RAG召回每条 | ≤ 1200字符 |
| RAG总返回 | ≤ 3000字符 |
| Heartbeat最长监控 | 10分钟 (120×5s) |
| Agent Loop最大轮数 | 15 |

---

# 11. 团队管理

## 生命周期

```
create_team(name) → .team/{name}/config.json + inbox/
  │
  ├─ switch_to_team(name) → 切换全局TEAM
  │
  ├─ spawn_teammate(name, role, prompt)
  │     ├─ 加入config.json
  │     ├─ 启动teammate_loop后台线程
  │     └─ 加载历史session
  │
  ├─ dismiss_teammate(name)
  │     ├─ 发送stop_event
  │     └─ 从config.json移除
  │
  └─ delete_team(name)
        ├─ shutdown_all()
        └─ 删除整个目录
```

---

## 状态机

```
        ┌─────────────┐
        │  starting   │
        └──────┬──────┘
               │
               ▼
┌──────┐   ┌─────────┐   ┌──────┐
│ idle │ ←─┤ working │→  │ idle │
└──┬───┘   └────┬────┘   └──┬───┘
   │            │            │
   │            ▼ error      │
   │       ┌─────────┐       │
   └──────→│ shutdown│←──────┘
           └─────────┘
```

后台线程：`while not stop_event.is_set()`，每次遍历检查inbox

---

# 12. Web UI 前端

## 页面布局

```
┌─ Sidebar (左) ───────────────┬─ Chat (中) ───────┬─ Stats (右) ─┐
│                              │                   │              │
│  Teams 列表                  │  消息流（流式）   │  Token 占用  │
│  Sessions 下拉               │  输入框 + 发送    │  消息计数    │
│  Skills                      │                   │  上下文窗口  │
│  Team Members 列表           │                   │  Compact按钮 │
│                              │                   │              │
└──────────────────────────────┴───────────────────┴──────────────┘
```

---

## 前端轮询（自动更新）

| 内容 | 间隔 |
|:---|:---|
| Sessions 列表 | 10s |
| Teams 列表 | 15s |
| Team Members | 15s + 对话完成后立即刷新 |

---

# 13. Task 系统

## 存储结构

```
.tasks/{team_name}/
  ├── task_1.json
  ├── task_2.json
  └── ...
```

## Task JSON 格式

```json
{
  "id": 1,
  "subject": "任务主题",
  "status": "pending|in_progress|completed",
  "description": "...",
  "owner": "agent_name",
  "blockedBy": [2, 3],
  "blocks": [4, 5]
}
```

## 操作
- **create** - 创建任务
- **update** - 更新状态/负责人/依赖
- **list** - 列出所有任务
- **get** - 获取任务详情

## 依赖关系
- `blockedBy` - 被哪些任务阻塞
- `blocks` - 阻塞哪些任务

---

# 总结

## 核心优势

1. **文件系统隔离** - 团队间完全独立，安全可靠
2. **异步通信** - Inbox机制支持松耦合协作
3. **记忆持久化** - Session + RAG实现长期记忆
4. **智能压缩** - 三层压缩平衡上下文与成本
5. **灵活扩展** - 技能系统支持功能扩展

## 适用场景

- 复杂任务分解与并行执行
- 多角色协作工作流
- 长期运行的自动化任务
- 需要记忆保持的对话系统

---

# 谢谢！

## Agent Teams System Architecture

**基于文件系统隔离的多Agent协作系统**

---
