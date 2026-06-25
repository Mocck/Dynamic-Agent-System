# Agent Teams — 多智能体协作平台

## 项目简介

基于**文件邮箱通信**的 Multi-Agent 协作系统。支持 Leader → Teammate → Subagent 三层 Agent 架构，通过 Inbox 消息总线实现异步解耦通信，Session 持久化对话记忆，Task 持久化任务状态。

### 核心技术栈

| 维度 | 实现 |
|------|------|
| **Agent 架构** | 三层分级 (Leader / Teammate / Subagent)，每级内置专属 Tool Set |
| **通信机制** | 文件邮箱 (JSONL) + 原子读写，支持广播、点对点、心跳自动续联 |
| **工具系统** | CHILD_TOOLS → TEAMMATE_TOOLS → LEAD_TOOLS 三级权限，24 个工具 |
| **上下文管理** | 三层压缩 (Micro-compact → 阈值监控 → LLM 摘要) + 熔断保护 |
| **记忆系统** | 短期：Session 自动持久化，开启对话自动加载；长期：RAG 转录检索 |
| **Skills 引擎** | 两级加载 (摘要列表 → 全文注入)，YAML Frontmatter 解析 |
| **RAG 检索** | LangChain 分块 + FAISS 向量索引 + Semantic Cache，支持降级关键词搜索 |
| **并发安全** | 互斥锁保护全局 Team 切换，Teammate 线程 Bus 引用隔离 |
| **实时交互** | Flask + SocketIO WebSocket，流式 API 输出，工具执行状态实时推送 |
| **多团队管理** | 文件系统隔离 `.team/{name}/`，独立 config / inbox / sessions / tasks |

### Agent 三层架构

```
┌─────────────────────────────────────────────┐
│  LEADER (Web UI)                            │
│  接收用户指令 → Agent Loop (15 轮)          │
│  工具：spawn / dismiss / broadcast / task   │
│  每轮：microcompact → API → 执行工具 → 循环 │
│  Auto-save → .team/{team}/.sessions/lead/   │
└──────────────┬──────────────────────────────┘
               │ send_message / broadcast
               ▼
┌─────────────────────────────────────────────┐
│  TEAMMATE (后台线程，持续运行)               │
│  轮询 inbox → 处理消息 → API → 执行工具     │
│  工具：send_message / read_inbox / subagent │
│  完成后自动通知 leader                      │
└──────────────┬──────────────────────────────┘
               │ spawn_subagent
               ▼
┌─────────────────────────────────────────────┐
│  SUBAGENT (一次性后台任务)                   │
│  独立 context → API → 执行 → 返回摘要       │
│  工具：bash / read_file / write_file / todo │
└─────────────────────────────────────────────┘
```

### 上下文压缩（3 Layers）

| 层级 | 触发 | 效果 |
|------|------|------|
| **Micro-compact** | 每轮自动 | 删除旧工具结果，保留 5-8 个 |
| **阈值监控** | 60%/75%/80%/90% | 前端黄/红条 → 自动压缩 → 阻止对话 |
| **LLM 摘要** | token > 80% | 完整转录存档 → LLM 总结 3072 tokens |

### 通信流程

```
队员 A.send_message("队员B", "...")
  → 写入 .team/{team}/inbox/B.jsonl

队员 B.read_inbox()
  → 原子 rename → 读取 → 清空

心跳线程 (5s)
  → 扫 lead.jsonl → 有新消息?
  → 自动 process_query("Read inbox")
  → 队友全部完成?
  → 自动 process_query("Check progress")
```

### 记忆模块

| 类型 | 存储 | 生命周期 |
|------|------|---------|
| **短期记忆** | Session JSON (完整对话) | 自动加载最新一次 |
| **长期记忆** | `.transcripts/` JSONL | RAG 检索 + LLM 自主召回 |
| **RAG Pipeline** | Chunk → Embed → FAISS | 语义搜索历史转录片段 |

---

## 快速开始

```powershell
# 1. 安装依赖
pip install -r requirements_web.txt

# 2. 可选：安装 skill 依赖
pip install loguru requests
# 如使用 FinBERT 情绪分析：
# pip install torch transformers
# 如使用 RAG 转录检索：
# pip install sentence-transformers faiss-cpu

# 3. 激活 conda 环境（如有）
conda activate 你的环境

# 4. 启动 Web UI
cd C:\Users\zhaow\Desktop\learn-claude-code\agents
python web_ui.py
# 打开浏览器 → http://localhost:5000
```

## 依赖清单

| 包 | 用途 | 必需 |
|------|------|------|
| `anthropic` | API 调用 | ✅ |
| `python-dotenv` | 环境变量 | ✅ |
| `Flask` | Web 框架 | ✅ |
| `flask-socketio` | WebSocket | ✅ |
| `python-socketio` | + `eventlet` | ✅ |
| `loguru` | skill 日志 | 推荐 |
| `requests` | skill 网络请求 | 推荐 |
| `torch` + `transformers` | FinBERT 情绪分析 | 可选 |
| `sentence-transformers` + `faiss-cpu` | RAG 转录检索 | 可选 |

## 基本操作

### 创建团队

左侧 **+ Create Team**，输入名称和描述 → 自动创建 `.team/{name}/` 目录。

### 切换团队

点击左侧团队名 → 自动加载该团队的历史 session 和成员列表。

### 开始对话

点击 **+ New Session** 创建新会话，或者从下拉列表加载历史 session。输入消息，Enter 发送。

### 唤醒队员

直接告诉 leader 要做什么，比如：

```
让策略师分析 BTC 行情，交易师负责执行
```

leader 会自动 `send_message` → 首次调用时**自动 spawn** 队员线程，无需手动 `spawn_teammate`。

### 查看队员状态

左侧 👥 Team Members 显示所有队员及状态（🟢 working / 🔴 shutdown）。

### 查看 leader 信箱

左侧 📬 Inbox 显示队友发来的未读消息数，30 秒自动刷新。

### 压缩上下文

右侧 **🗜️ Compact Context** — 对话过长时手动压缩。低于 80% 占用时只做微压缩，高于 80% 触发 LLM 摘要。

### 删除队员 / 团队

队员旁的 ✕ 删除成员，团队旁的 ✕ 删除整个团队（含 `.team/{name}/` 全部文件）。

## 目录结构

```
agents/
├── web_ui.py                    # Web UI 入口
├── agent_teams.py               # Agent 核心
├── .team/                       # 团队数据
│   ├── crypto_quant_trading/
│   │   ├── config.json          # 成员列表
│   │   ├── inbox/               # 队员信箱 (.jsonl)
│   │   └── .sessions/           # 每个队员的对话历史
│   └── default/
├── .sessions/                   # 全局 session (旧，兼容)
├── .tasks/                      # 团队任务持久化
└── templates/index.html         # 前端页面
```

## 核心概念

| 角色 | 说明 |
|------|------|
| **Leader** | 你的 AI 助手，接收指令、分配任务、汇总结果 |
| **Teammate** | 后台运行的队员线程，轮询 inbox，处理任务后汇报 |
| **Subagent** | 一次性后台任务，执行完返回摘要 |

### 通信方式

- Leader → Teammate：`send_message` → 写入 `inbox/{name}.jsonl`
- Teammate → Leader：`send_message` → leader 的 inbox → 心跳检测 → 自动处理
- Teammate ↔ Teammate：同上

### Agent Loop

每轮对话 leader 最多跑 15 轮工具调用：

```
用户输入 → switch_to_team → microcompact → API 调用 
  → 执行工具 → 返回结果 → 继续/结束
  → 保存 session → heartbeat 监测队员
```

## 常见问题

### Q: 队员显示 working 但没在跑

重启服务器时线程被杀，状态残留。已自动修复——启动时将全部成员重置为 shutdown。

### Q: 前端卡在 "Agent is processing..."

等 API 超时（10 分钟），或刷新页面。超时后自动解锁，可继续对话。

### Q: 切换团队后队员不说话

`switch_to_team` 会 shutdown 旧团队的队员线程。切回去后 leader 再 `send_message` 会自动重新 spawn。

### Q: Agent 回复 "Team: default" 而不是我的团队

已修复——`_team_switch_lock` 互斥锁防止并发切换。重启即可。

### Q: 心跳 `tracked_teams=[]`

需要至少有 1 个活跃 web session。打开网页创建 session 后自动追踪。

### Q: 压缩显示 0% reduction

低于 80% 阈值时只做微压缩，文本对话无可清理的旧工具结果 → 正常现象。

### Q: leader 冒充队员

已修复——SYSTEM prompt + 每条消息前缀双重锁定 leader 身份。

## 配置

`.env` 文件：

```
API_TYPE=anthropic
ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic
ANTHROPIC_API_KEY=sk-your-key
MODEL_ID=deepseek-chat
WEB_MAX_AGENT_TURNS=15
```
--------------------------------------------------

你的项目卖点甚至应该改成：

Hierarchical Workforce Architecture

而不是：

Multi-Agent Framework

因为你的 Teammate 不是预定义角色。

因为这意味着组织结构是模型自己决定的。

例如：

任务简单：

Leader
 └─ Teammate

任务复杂：

Leader
 ├─ Teammate1
 ├─ Teammate2
 ├─ Teammate3
 ├─ Teammate4
 └─ Teammate5

组织规模动态变化。

例如增加：

Team Planning

Leader先输出：

{
  "team_size": 3,
  "members": [
    {
      "name": "code_analyst",
      "responsibility": "分析代码结构"
    },
    {
      "name": "doc_reader",
      "responsibility": "分析文档"
    },
    {
      "name": "issue_reader",
      "responsibility": "分析issue"
    }
  ]
}

然后自动创建。


现在看起来是：

spawn
工作
dismiss

如果改成：

spawn
积累经验
形成专长
长期保留

例如：

{
  "name": "python_expert",
  "experience": [
    "修复pytest失败",
    "优化pandas代码",
    "实现FastAPI接口"
  ]
}

那么 Leader 下次遇到 Python 任务时：

优先调度 python_expert

这就从简单的多Agent，变成了：

Agent Workforce + Agent Memory

做Benchmark和Evaluation（最高优先级）
增加Reflection / Experience Memory
支持Parallel SubAgent


We decouple planning from execution to enforce structured agent organization. The LLM is responsible for generating a team plan, while the system enforces execution constraints based on validated plans, ensuring deterministic multi-agent coordination.
设计并实现动态层次化 Multi-Agent Framework，支持自主团队构建、异步协作、长期记忆与上下文压缩，可根据任务复杂度动态组织 Agent Workforce 完成复杂任务。
Hierarchical Multi-Agent Collaboration Framework
I designed a runtime agent organization system where the leader dynamically decides whether to form a team, what roles are needed, and how to decompose tasks, while the execution layer handles coordination and communication.


Dynamic Agent Workforce System
简历描述结构
1. Dynamic Agent Organization Framework

这是你的最大亮点。
• 设计 Leader–Teammate–SubAgent 三层 Agent 架构，支持 Leader 自主规划组织结构、动态创建 Teammate、任务分派与生命周期管理

• 实现异步 Agent Workforce 协作机制，Leader 根据任务复杂度动态扩展团队规模，而非依赖预定义固定角色

2. Agent Communication
• 基于 JSONL Message Bus 实现 Agent 间异步通信，支持点对点消息、广播、原子读取和状态监控

• 设计 Inbox/Polling 机制，实现长期运行 Teammate 的事件驱动执行
3. Memory System
• 构建短期 Session Memory 与长期 Transcript Memory 双层记忆系统

• 基于 FAISS + multilingual-e5 实现历史经验检索，支持 Agent 自主召回相关上下文
4. Context Engineering

• 设计三级 Context Compression Pipeline，在长对话场景下自动执行无损压缩、语义摘要和上下文替换

• 引入熔断机制避免压缩失效导致的上下文损坏
5. Skill System
• 实现两阶段 Skill Loading 机制，通过摘要级索引与按需全文加载降低 Context Window 消耗


================================================
正确结构：
[Decision Layer]
  PLAN TOOL (LLM)

        ↓

[Execution Layer]
  spawn_teammate
  send_message
  subagent

✅ 正确实现：control gate tool

结构应该是：

User Input
   ↓
Leader enters PLAN MODE (mandatory step)
   ↓
call plan_team()
   ↓
SYSTEM validates output
   ↓
next tools (spawn_teammate / send_message)

Step 1：Leader Planning（纯 LLM）
输入任务
↓
输出 Team Plan

例如：

{
  "need_team": true,
  "members": [
    {"role": "code_reader"},
    {"role": "doc_reader"},
    {"role": "issue_reader"}
  ],
  "execution_strategy": "parallel"
}
Step 2：System Execution（deterministic）
根据 plan 执行：
- spawn_teammate
- send_message
- collect_results

⭐ 1. Scaling behavior（非常重要）
task complexity ↑ → system scales via more teammates

你要证明：

简单任务 → 1 agent
中等任务 → 2-3 agents
复杂任务 → 5+ agents
⭐ 2. Parallel gain
multi-agent vs single-agent speedup

例如：

system	time
single agent	20s
your system	12s
⭐ 3. Coordination overhead

你必须诚实一点（这会加分）：

more agents ≠ always better

要展示：

小任务：multi-agent更慢（overhead）
大任务：multi-agent更快
1. 最关键的一点（很多人忽略）

你的系统不是“正确性系统”，是“组织策略系统”

所以你的 eval 应该回答：

❌ 不是：
模型答对了吗？
✅ 而是：
这种组织方式有没有提升复杂任务的完成效率？

1. Task Success Rate
成功率
2. Efficiency Gain
time / token / tool calls
3. Scalability vs complexity
任务复杂度 ↑ → agent数量 ↑ → performance变化

每轮 Agent Loop :
  → Micro-compact (无损)
  → should_autocompact()  ← 检查电路是否断开
      ├─ circuit_open ? → return False（跳过压缩，防止无限重试）
      └─ token > 80% ? → 触发 compress_context_full()
           ├─ 成功 → on_compress_success() → failures=0, circuit 闭合
           └─ 失败 → on_compress_failure() → failures++
                     → failures ≥ 3 → circuit_open=True
                     → 打印 "⚠️ Circuit breaker OPEN"
                     → 后续所有 should_autocompact() 返回 False
                     → 只有手动 /compact 成功才能闭合

最坏情况：连 90% 强压也失败 3 次 → circuit 再断开 → 但对话仍可以继续（只是不能再加新消息）→ 用户点 🗜️ Compact Context 手动触发 → 成功后电路闭合。
不会崩溃，最坏就是提示你该压缩了。

# 初始化
self.circuit_open = False          # 电路正常（通路）

# 3 次压缩失败后
self.circuit_open = True           # 电路断开（断路）
类比电闸：

状态	含义
False（通路）	自动压缩正常工作
True（断路）	跳闸了，不再自动压缩，防止无限重试浪费 API 额度
就像家里跳闸——不是房子塌了，只是保险丝熔断。手动点一次 Compact Context 按钮就是"合闸"，成功后 circuit_open = False 恢复正常。