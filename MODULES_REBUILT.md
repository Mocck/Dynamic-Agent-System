# 模块重建完成

## 创建的模块

### 1. context_manager.py ✅
**功能**：上下文管理器 - 多层次阈值和熔断机制

**主要类**：
- `ContextManager` - 管理上下文状态和压缩触发

**主要功能**：
- `estimate_tokens(messages)` - 估算消息 token 数
- `calculate_state(token_count)` - 计算上下文状态
- `should_autocompact(token_count)` - 判断是否触发自动压缩
- `on_compress_success()` / `on_compress_failure()` - 熔断保护

**阈值**：
- Warning: 60%
- Error: 75%
- Auto-compact: 80%
- Blocking: 90%

### 2. api_adapter.py ✅
**功能**：统一 API 适配器 - 支持 Anthropic 和 OpenAI 格式

**主要类**：
- `APIAdapter` - 统一的 API 接口

**主要功能**：
- `create_message()` - 创建消息（带重试机制）
- `_create_anthropic_message()` - Anthropic 格式
- `_create_openai_message()` - OpenAI 格式
- `create_api_adapter_from_env()` - 从环境变量创建

**特性**：
- 自动重试（最多 3 次）
- 指数退避（1s, 2s, 4s）
- 格式自动转换

### 3. session_manager.py ✅
**功能**：会话管理器 - 管理对话历史

**主要类**：
- `SessionManager` - 会话管理

**主要功能**：
- `save_session()` - 保存会话
- `load_session()` - 加载会话
- `list_sessions()` - 列出会话
- `search_sessions()` - 搜索会话
- `delete_session()` - 删除会话

**存储格式**：
```json
{
  "session_id": "session_1778571975_d6471967",
  "created_at": 1778571975.123,
  "messages": [...],
  "metadata": {...}
}
```

### 4. multi_team_manager.py ✅
**功能**：多团队管理器 - 管理多个团队

**主要类**：
- `MultiTeamManager` - 团队管理

**主要功能**：
- `create_team()` - 创建团队
- `get_team()` - 获取团队配置
- `list_teams()` - 列出所有团队
- `update_team_config()` - 更新配置
- `delete_team()` - 删除团队
- `get_team_dir()` / `get_inbox_dir()` / `get_sessions_dir()` - 获取目录

**团队结构**：
```
.team/
  ├── team_name/
  │   ├── config.json
  │   ├── inbox/
  │   └── .sessions/
```

### 5. micro_compact.py ✅ (已存在)
**功能**：细粒度上下文压缩

**主要类**：
- `MicroCompactor` - 微压缩器

**主要功能**：
- `microcompact_messages()` - 执行微压缩
- `time_based_microcompact()` - 基于时间的压缩
- `cached_microcompact()` - 基于计数的压缩

## 使用示例

### 1. 上下文管理

```python
from context_manager import ContextManager, estimate_tokens

context_mgr = ContextManager("[REDACTED]", context_window=200_000)

# 估算 token
token_count = estimate_tokens(messages)

# 检查状态
state = context_mgr.calculate_state(token_count)
if state["is_above_auto"]:
    print("需要压缩！")

# 判断是否自动压缩
if context_mgr.should_autocompact(token_count):
    # 执行压缩
    pass
```

### 2. API 适配器

```python
from api_adapter import create_api_adapter_from_env

# 从环境变量创建
adapter = create_api_adapter_from_env()

# 创建消息
response = adapter.create_message(
    messages=messages,
    system="You are a helpful assistant",
    tools=tools,
    max_tokens=8000,
    max_retries=3  # 可选
)
```

### 3. 会话管理

```python
from session_manager import SessionManager
from pathlib import Path

session_mgr = SessionManager(Path(".sessions"))

# 保存会话
session_id = session_mgr.save_session("", messages, {"team": "default"})

# 加载会话
session_data = session_mgr.load_session(session_id)

# 列出会话
sessions = session_mgr.list_sessions(team_name="default", limit=10)

# 搜索会话
results = session_mgr.search_sessions("crypto")
```

### 4. 多团队管理

```python
from multi_team_manager import MultiTeamManager
from pathlib import Path

team_mgr = MultiTeamManager(Path(".team"))

# 创建团队
team_name = team_mgr.create_team("crypto_team", "Crypto trading team")

# 列出团队
teams = team_mgr.list_teams()

# 获取团队配置
config = team_mgr.get_team("crypto_team")

# 获取团队目录
team_dir = team_mgr.get_team_dir("crypto_team")
inbox_dir = team_mgr.get_inbox_dir("crypto_team")
```

## 环境变量配置

### Anthropic 格式

```bash
API_TYPE=anthropic
ANTHROPIC_BASE_URL=https://api.moonshot.cn/anthropic
ANTHROPIC_API_KEY=sk-xxx
MODEL_ID=kimi-k2.5
```

### OpenAI 格式

```bash
API_TYPE=openai
OPENAI_BASE_URL=https://api.moonshot.cn/v1
OPENAI_API_KEY=sk-xxx
MODEL_ID=moonshot-v1-8k
```

## 验证

运行以下命令验证模块是否正常：

```bash
cd agents

# 测试导入
python -c "
from context_manager import ContextManager, estimate_tokens
from api_adapter import create_api_adapter_from_env
from session_manager import SessionManager
from multi_team_manager import MultiTeamManager
from micro_compact import microcompact_messages
print('✅ All modules imported successfully!')
"

# 测试 s09
python s09_agent_teams_fixed.py
```

## 总结

✅ **context_manager.py** - 上下文管理和熔断保护  
✅ **api_adapter.py** - 统一 API 接口和重试机制  
✅ **session_manager.py** - 会话保存和加载  
✅ **multi_team_manager.py** - 多团队管理  
✅ **micro_compact.py** - 细粒度压缩（已存在）  

所有模块已重建完成！
