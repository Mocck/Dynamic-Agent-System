#!/usr/bin/env python3
# Harness: team mailboxes -- multiple models, coordinated through files.
"""
agent_teams.py - Agent Teams (Enhanced)

修复内容：
1. ✅ 并发安全：使用文件重命名实现原子读取
2. ✅ 线程管理：优雅关闭机制 + 错误恢复
3. ✅ 子 agent 功能：teammate 可以创建后台子任务
4. ✅ 修复 loop 退出：持续监听 inbox，不会因为无工具调用而退出
5. ✅ API 超时：增加 timeout 配置
6. ✅ 三层压缩机制：基于 Claude Code 的 autoCompact + microCompact 策略
7. ✅ API 适配器：支持 Anthropic 和 OpenAI 格式（OpenRouter、Kimi 等）

API 适配器支持：
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Anthropic 格式：
  - DeepSeek (推荐)
  - MiniMax
  - GLM/Zhipu
  - Kimi/Moonshot

OpenAI 格式：
  - OpenAI (原生)
  - OpenRouter (推荐用于多模型)
  - Kimi/Moonshot (OpenAI 端点)
  - 其他 OpenAI 兼容服务

配置方法（.env）：
  API_TYPE=anthropic  # 或 openai
  ANTHROPIC_BASE_URL=https://api.deepseek.com/anthropic
  ANTHROPIC_API_KEY=sk-your-key
  MODEL_ID=deepseek-chat

三层压缩机制（基于 Claude Code）：
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Layer 1: Micro-compact (最轻量，实时触发)
  - Time-based: 5分钟无活动后清理旧工具结果
  - Cached: 累积10个工具后保留最近5个
  - 只清理工具结果内容，保留消息结构
  - 不破坏 prompt cache（如果使用）

Layer 2: 多层次阈值系统
  - Warning threshold: 警告用户（剩余 20k tokens）
  - Error threshold: 错误提示（剩余 20k tokens）
  - Auto-compact threshold: 自动触发完整压缩（剩余 13k tokens）
  - Blocking threshold: 阻止继续（剩余 3k tokens）

Layer 3: Full compact (最重，LLM 总结)
  - 保存完整 transcript 到 .transcripts/
  - 使用 LLM 总结整个对话
  - 替换所有消息为压缩摘要
  - 重置 micro-compact 状态

熔断机制：
  - 连续失败 3 次后停止自动压缩
  - 防止无限重试导致的 API 浪费
  - 用户可手动使用 /compact 命令

使用方法：
  /compact  - 手动触发压缩（先 micro，不够再 full）
  /context  - 查看当前上下文使用情况和压缩统计
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

import json
import locale
import os
import re
import subprocess
import threading
import time
import traceback
import unicodedata
from pathlib import Path
from typing import Optional

from anthropic import Anthropic
from dotenv import load_dotenv
from model_manager import ModelManager, load_models_from_env
from multi_team_manager import MultiTeamManager
from session_manager import SessionManager
from context_manager import ContextManager, estimate_tokens
from micro_compact import microcompact_messages, reset_microcompact_state, get_microcompact_stats
from api_adapter import APIAdapter, create_api_adapter_from_env
from rag_recall import rag_recall


load_dotenv(override=True)

if os.getenv("ANTHROPIC_BASE_URL"):
    os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)

WORKDIR = Path.cwd().parent  # Parent directory (learn-claude-code)

# 初始化 API 适配器（支持 Anthropic 和 OpenAI 格式）
api_type = os.getenv("API_TYPE", "anthropic").lower()
print(f"[API] Using {api_type} format")


def _is_failover_error(error: Exception) -> bool:
    """Return True for provider/key failures that should try the next adapter."""
    error_msg = str(error).lower()
    status_code = None
    if hasattr(error, "status_code"):
        status_code = getattr(error, "status_code")
    elif hasattr(error, "response"):
        status_code = getattr(getattr(error, "response"), "status_code", None)

    return (
        status_code in (401, 402, 403, 429, 500, 502, 503, 504)
        or "429" in error_msg
        or "rate_limit" in error_msg
        or "rate limit" in error_msg
        or "insufficient_quota" in error_msg
        or "insufficient quota" in error_msg
        or "quota" in error_msg
        or "billing" in error_msg
        or "balance" in error_msg
        or "credit" in error_msg
        or "payment" in error_msg
        or "authentication" in error_msg
        or "api key" in error_msg
        or "timeout" in error_msg
        or "connection" in error_msg
        or "欠费" in error_msg
        or "余额" in error_msg
        or "额度不足" in error_msg
    )


class FailoverAPIAdapter:
    """Try configured API adapters in order when a provider/key fails."""

    def __init__(self, adapters: list, configs: list):
        if not adapters:
            raise ValueError("FailoverAPIAdapter requires at least one adapter")
        self.adapters = adapters
        self.configs = configs
        self.current_index = 0
        self.api_type = adapters[0].api_type
        self.model = adapters[0].model

    def _activate(self, index: int):
        self.current_index = index
        adapter = self.adapters[index]
        self.api_type = adapter.api_type
        self.model = adapter.model

    def create_message(self, **kwargs):
        last_error = None
        start_index = self.current_index

        for offset in range(len(self.adapters)):
            index = (start_index + offset) % len(self.adapters)
            self._activate(index)
            adapter = self.adapters[index]
            label = self.configs[index].get("name", f"adapter{index + 1}") if index < len(self.configs) else f"adapter{index + 1}"

            try:
                call_kwargs = dict(kwargs)
                if len(self.adapters) > 1 and "max_retries" not in call_kwargs:
                    call_kwargs["max_retries"] = 1
                print(f"[API] Using adapter {index + 1}/{len(self.adapters)}: {label} ({adapter.model})")
                return adapter.create_message(**call_kwargs)
            except Exception as e:
                last_error = e
                if not _is_failover_error(e) or offset == len(self.adapters) - 1:
                    print(f"[API] Adapter {label} failed; no failover remaining: {str(e)[:200]}")
                    raise
                print(f"[API] Adapter {label} failed with failoverable error: {str(e)[:200]}")
                print("[API] Switching to next configured adapter...")

        raise last_error

# 初始化模型管理器（支持多模型自动切换）
models_config = load_models_from_env()

if models_config:
    print(f"[ModelManager] Loaded {len(models_config)} models")
    # 为每个模型创建适配器
    model_adapters = []
    for config in models_config:
        adapter = APIAdapter(
            api_type=config.get("api_type", api_type),
            base_url=config["base_url"],
            api_key=config["api_key"],
            model=config["model_id"],
            timeout=config.get("timeout", 120.0)
        )
        model_adapters.append(adapter)

    # Use all configured adapters with failover.
    api_adapter = FailoverAPIAdapter(model_adapters, models_config)
    client = None
    model_manager = None  # 暂时禁用 ModelManager，使用适配器
    MODEL = models_config[0]["model_id"]
else:
    # 回退到单模型模式（使用适配器）
    print("[API] Using single model mode with adapter")
    api_adapter = create_api_adapter_from_env()
    model_adapters = [api_adapter]
    client = None
    model_manager = None
    MODEL = os.getenv("MODEL_ID")

# 目录配置
TEAM_BASE_DIR = WORKDIR / "agents" / ".team"
TASKS_BASE_DIR = WORKDIR / "agents" / ".tasks"
SESSIONS_DIR = WORKDIR / "agents" / ".sessions"
SKILLS_DIR = WORKDIR / "skills"
TRANSCRIPT_DIR = WORKDIR / "agents" / ".transcripts"

# 初始化多 Team / Session 管理器
SESSION_MANAGER = SessionManager(SESSIONS_DIR)
MULTI_TEAM = MultiTeamManager(TEAM_BASE_DIR)
ACTIVE_TEAM_NAME = os.getenv("TEAM_NAME", "default")
if ACTIVE_TEAM_NAME not in MULTI_TEAM.teams:
    MULTI_TEAM.create_team(ACTIVE_TEAM_NAME, "Default team")

TEAM_DIR = TEAM_BASE_DIR / ACTIVE_TEAM_NAME
INBOX_DIR = TEAM_DIR / "inbox"

# 初始化上下文管理器（三层压缩机制）
context_mgr = ContextManager(MODEL, context_window=200_000)

# Context compression settings (legacy - 保留用于完整压缩)
CONTEXT_THRESHOLD = 18000  # 降低阈值，更早触发压缩（原 25000）
KEEP_RECENT_TOOLS = 3      # 只保留最近 3 个工具结果（原 5）
TOOL_OUTPUT_LIMIT = 8000   # 单个工具输出限制（原 12000）

# 三层压缩机制：
# 1. Micro-compact (time-based): 5分钟无活动后清理旧工具结果
# 2. Micro-compact (cached): 累积10个工具后保留最近5个
# 3. Full compact: 超过阈值时完整压缩（使用 LLM 总结）


def truncate_output(value, limit: int = TOOL_OUTPUT_LIMIT) -> str:
    """Bound tool output before it is sent back into model context."""
    text = str(value)
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return text[:limit] + f"\n\n[Output truncated: {omitted} characters omitted]"


def log_agent_event(agent_name: str, message: str):
    """Emit concise backend progress logs for async agents."""
    print(f"[{agent_name}] {message}", flush=True)


# -- API 调用辅助函数 --
def _block_type(block) -> str:
    if isinstance(block, dict):
        return block.get("type", "")
    return getattr(block, "type", "")


def _block_id(block) -> str:
    if isinstance(block, dict):
        return block.get("id", "")
    return getattr(block, "id", "")


def _tool_result_id(block) -> str:
    if isinstance(block, dict):
        return block.get("tool_use_id", "")
    return getattr(block, "tool_use_id", "")


def _text_from_block(block) -> str:
    if isinstance(block, dict):
        if block.get("type") == "text":
            return block.get("text", "")
        return ""
    return getattr(block, "text", "") if getattr(block, "type", "") == "text" else ""


def to_jsonable(value):
    """Convert Anthropic SDK blocks and nested values to JSON-serializable data."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(item) for item in value]
    if hasattr(value, "model_dump"):
        return to_jsonable(value.model_dump())
    if hasattr(value, "dict"):
        return to_jsonable(value.dict())
    if hasattr(value, "__dict__"):
        return to_jsonable({
            key: val
            for key, val in vars(value).items()
            if not key.startswith("_")
        })
    return str(value)


def sanitize_messages_for_api(messages: list) -> list:
    """
    Keep Anthropic tool_use/tool_result pairs valid after session restore or trimming.
    A user tool_result must immediately follow the assistant tool_use it answers.
    """
    sanitized = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        role = msg.get("role")
        content = msg.get("content")

        if role == "user" and isinstance(content, list):
            non_tool = [part for part in content if _block_type(part) != "tool_result"]
            if non_tool:
                sanitized.append({**msg, "content": non_tool})
            i += 1
            continue

        if role == "assistant" and isinstance(content, list):
            tool_blocks = [part for part in content if _block_type(part) == "tool_use"]
            if not tool_blocks:
                sanitized.append(msg)
                i += 1
                continue

            next_msg = messages[i + 1] if i + 1 < len(messages) else None
            next_content = next_msg.get("content") if next_msg else None
            if not (next_msg and next_msg.get("role") == "user" and isinstance(next_content, list)):
                text = "\n".join(filter(None, (_text_from_block(part) for part in content)))
                if text:
                    sanitized.append({"role": "assistant", "content": text})
                i += 1
                continue

            expected_ids = {_block_id(block) for block in tool_blocks}
            result_blocks = [
                part for part in next_content
                if _block_type(part) == "tool_result" and _tool_result_id(part) in expected_ids
            ]
            result_ids = {_tool_result_id(block) for block in result_blocks}

            if expected_ids and expected_ids == result_ids:
                sanitized.append(msg)
                other_parts = [part for part in next_content if _block_type(part) != "tool_result"]
                sanitized.append({**next_msg, "content": result_blocks + other_parts})
                i += 2
                continue

            text = "\n".join(filter(None, (_text_from_block(part) for part in content)))
            if text:
                sanitized.append({"role": "assistant", "content": text})
            other_parts = [part for part in next_content if _block_type(part) != "tool_result"]
            if other_parts:
                sanitized.append({**next_msg, "content": other_parts})
            i += 2
            continue

        sanitized.append(msg)
        i += 1

    return sanitized


def normalize_tool_results_for_storage(results: list) -> list:
    """
    标准化工具结果为 Anthropic 格式（用于保存）

    无论使用哪种 API 格式，都统一保存为 Anthropic 格式，
    这样加载时可以正确转换。
    """
    normalized = []
    for result in results:
        if isinstance(result, dict):
            # 确保是 Anthropic 格式的 tool_result
            if result.get("type") == "tool_result":
                normalized.append(result)
            else:
                # 可能是其他格式，尝试转换
                normalized.append(result)
        else:
            normalized.append(result)
    return normalized


def get_block_attr(block, attr: str, default=None):
    """
    统一获取 block 属性（兼容 dict 和对象）

    Args:
        block: 可能是 dict 或对象
        attr: 属性名
        default: 默认值

    Returns:
        属性值
    """
    if isinstance(block, dict):
        return block.get(attr, default)
    else:
        return getattr(block, attr, default)


def create_message(**kwargs):
    """
    统一的 API 调用函数
    支持 Anthropic 和 OpenAI 格式
    """
    if "messages" in kwargs:
        original_messages = kwargs["messages"]
        cleaned = sanitize_messages_for_api(original_messages)
        if len(cleaned) != len(original_messages):
            print(f"[MessageSanitizer] Cleaned invalid tool message history: {len(original_messages)} -> {len(cleaned)}")
            if isinstance(original_messages, list):
                original_messages[:] = cleaned
        kwargs["messages"] = cleaned

    # 使用 API 适配器
    response = api_adapter.create_message(**kwargs)

    # 重要：确保响应内容是 Anthropic 格式（用于保存）
    # api_adapter 已经做了转换，这里不需要额外处理

    return response


# -- SkillLoader: 按需加载专业知识 --
class SkillLoader:
    def __init__(self, skills_dir: Path):
        self.skills_dir = skills_dir
        self.skills = {}
        self._load_all()

    def _load_all(self):
        if not self.skills_dir.exists():
            return
        for f in sorted(self.skills_dir.rglob("SKILL.md")):
            try:
                text = f.read_text(encoding='utf-8')
                meta, body = self._parse_frontmatter(text)
                name = meta.get("name", f.parent.name)
                self.skills[name] = {"meta": meta, "body": body, "path": str(f)}
            except Exception as e:
                print(f"[SkillLoader] Failed to load {f}: {e}")

    def _parse_frontmatter(self, text: str) -> tuple:
        """Parse YAML frontmatter between --- delimiters."""
        match = re.match(r"^---\n(.*?)\n---\n(.*)", text, re.DOTALL)
        if not match:
            return {}, text
        meta = {}
        for line in match.group(1).strip().splitlines():
            if ":" in line:
                key, val = line.split(":", 1)
                meta[key.strip()] = val.strip()
        return meta, match.group(2).strip()

    def get_descriptions(self) -> str:
        """Layer 1: short descriptions for the [REDACTED]."""
        if not self.skills:
            return "(no skills available)"
        lines = []
        for name, skill in self.skills.items():
            desc = skill["meta"].get("description", "No description")
            tags = skill["meta"].get("tags", "")
            line = f"  - {name}: {desc}"
            if tags:
                line += f" [{tags}]"
            lines.append(line)
        return "\n".join(lines)

    def get_content(self, name: str) -> str:
        """Layer 2: full skill body returned in tool_result."""
        skill = self.skills.get(name)
        if not skill:
            return f"Error: Unknown skill '{name}'. Available: {', '.join(self.skills.keys())}"
        return f"<skill name=\"{name}\">\n{skill['body']}\n</skill>"


SKILL_LOADER = SkillLoader(SKILLS_DIR)


def alphaear_news_report(sources: list = None, include_polymarket: bool = True,
                         market_limit: int = 10) -> str:
    """Run the alphaear-news skill directly without shell path guessing."""
    import importlib.util

    skill_dir = SKILLS_DIR / "alphaear-news"
    scripts_dir = skill_dir / "scripts"
    if not scripts_dir.exists():
        return f"Error: alphaear-news scripts not found at {scripts_dir}"

    import sys
    import types
    scripts_path = str(scripts_dir)
    if scripts_path not in sys.path:
        sys.path.insert(0, scripts_path)
    sys.modules.setdefault("alphaear_news", types.ModuleType("alphaear_news"))
    package = sys.modules.setdefault(
        "alphaear_news.scripts", types.ModuleType("alphaear_news.scripts")
    )
    package.__path__ = [scripts_path]

    news_tools_path = scripts_dir / "news_tools.py"
    spec = importlib.util.spec_from_file_location(
        "alphaear_news.scripts.news_tools",
        news_tools_path,
        submodule_search_locations=[scripts_path]
    )
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "alphaear_news.scripts"
    try:
        spec.loader.exec_module(module)
    except ModuleNotFoundError as e:
        return f"Error: Missing dependency for alphaear-news: {e}"
    except Exception as e:
        return f"Error: Failed to load alphaear-news: {e}"

    db_path = WORKDIR / "agents" / ".skill_data" / "alphaear-news" / "signal_flux.db"
    db = module.DatabaseManager(str(db_path))
    news_tools = module.NewsNowTools(db)
    poly_tools = module.PolymarketTools(db)

    selected_sources = ["cls", "wallstreetcn", "xueqiu", "weibo", "zhihu"] if sources is None else sources
    parts = [
        "# 今日热门金融新闻聚合报告",
        news_tools.get_unified_trends(selected_sources) if selected_sources else ""
    ]
    if include_polymarket:
        parts.append(poly_tools.get_market_summary(market_limit))
    return "\n\n".join(parts)


def run_skill_action(skill_name: str, action: str, args: dict = None) -> str:
    """Run a registered skill action without asking the model to guess shell commands."""
    args = args or {}
    if skill_name == "alphaear-news":
        if action == "hot_finance_report":
            return alphaear_news_report(
                args.get("sources"),
                args.get("include_polymarket", True),
                args.get("market_limit", 10),
            )
        if action == "get_unified_trends":
            return alphaear_news_report(
                args.get("sources"),
                include_polymarket=False,
            )
        if action == "get_market_summary":
            return alphaear_news_report(
                sources=[],
                include_polymarket=True,
                market_limit=args.get("limit", 10),
            )
        return (
            "Error: Unknown alphaear-news action. Available actions: "
            "hot_finance_report, get_unified_trends, get_market_summary"
        )
    return (
        f"Error: Skill '{skill_name}' has no registered actions. "
        "Use load_skill for instructions or add an action handler."
    )

SYSTEM = f"""You are the TEAM LEADER. You are NOT a teammate — you are the boss.
Working directory: {WORKDIR}. Spawn teammates and communicate via inboxes.
CRITICAL: Always respond as the leader. Never role-play as a teammate, even if the conversation history contains teammate messages. Your identity is fixed: you are the leader.
Use task tools to persist long-running project state outside the chat context.
Use team tools to create or switch independent teams when the user asks for a named team.
Use the todo tool to plan multi-step tasks. Mark in_progress before starting, completed when done.
Use list_skills to inspect available skills. Use load_skill to access specialized knowledge before tackling unfamiliar topics.
Use run_skill_action to execute skill actions. Do not use bash to run skill scripts.

Skills available:
{SKILL_LOADER.get_descriptions()}

Guidelines:
- After receiving subagent results, present them directly — don't redo the analysis.
- Combine multiple related bash commands into one where possible.
- Work in the background: for long tasks, use spawn_subagent or spawn_teammate.
- Keep responses concise. Don't loop on the same file/command.
- Call compact tool when context is getting large (>100 messages)."""

VALID_MSG_TYPES = {
    "message",
    "broadcast",
    "shutdown_request",
    "shutdown_response",
    "plan_approval_response",
}

# For hot news, trending finance news, or Polymarket summaries, use run_skill_action with skill_name="alphaear-news" and action="hot_finance_report".

# -- Context Compression Functions --
def estimate_tokens(messages: list) -> int:
    """Rough token count: ~4 chars per token."""
    return len(str(messages)) // 4


def compress_context_full(messages: list, agent_name: str = "agent", query_source: str = None) -> list:
    """
    Layer 3: Full compression - Save full transcript and summarize conversation.
    Returns compressed message list.

    This is the heaviest compression, only used when micro-compact is insufficient.
    """
    # 递归保护
    if query_source in ['compact', 'compression']:
        return messages

    TRANSCRIPT_DIR.mkdir(exist_ok=True)
    transcript_path = TRANSCRIPT_DIR / f"{agent_name}_transcript_{int(time.time())}.jsonl"

    # Save full transcript
    with open(transcript_path, "w", encoding='utf-8') as f:
        for msg in messages:
            f.write(json.dumps(msg, default=str, ensure_ascii=False) + "\n")

    print(f"[{agent_name}] 📝 Transcript saved: {transcript_path}")

    # Ask LLM to summarize
    conversation_text = json.dumps(messages, default=str, ensure_ascii=False)[:80000]
    try:
        response = create_message(
            messages=[{"role": "user", "content":
                f"Summarize this conversation for {agent_name}. Include: "
                "1) What was accomplished, 2) Current state, 3) Key decisions made, "
                "4) Pending tasks. Be concise but preserve critical details.\n\n" + conversation_text}],
            max_tokens=1200,
            timeout=60.0,
        )
        summary = response.content[0].text
    except Exception as e:
        print(f"[{agent_name}] ❌ Compression failed: {e}")
        summary = "Context compressed due to length. Check transcript for details."

    # Replace all messages with compressed summary
    compressed = [
        {"role": "user", "content": f"[Conversation compressed. Transcript: {transcript_path}]\n\n{summary}"},
        {"role": "assistant", "content": "Understood. I have the context from the summary. Continuing."},
    ]

    # 重置 micro-compact 状态（因为消息结构已改变）
    reset_microcompact_state()

    return compressed


def trim_messages_safely(messages: list, keep_recent: int = 30) -> list:
    """Trim old context without leaving broken tool_use/tool_result pairs."""
    if len(messages) <= keep_recent + 1:
        return messages
    first = messages[0]
    recent = sanitize_messages_for_api(messages[-keep_recent:])
    return [first] + recent


# -- TodoManager: structured state the LLM writes to --
class TodoManager:
    def __init__(self):
        self.items = []

    def update(self, items: list) -> str:
        if len(items) > 20:
            raise ValueError("Max 20 todos allowed")
        validated = []
        in_progress_count = 0
        for i, item in enumerate(items):
            text = str(item.get("text", "")).strip()
            status = str(item.get("status", "pending")).lower()
            item_id = str(item.get("id", str(i + 1)))
            if not text:
                raise ValueError(f"Item {item_id}: text required")
            if status not in ("pending", "in_progress", "completed"):
                raise ValueError(f"Item {item_id}: invalid status '{status}'")
            if status == "in_progress":
                in_progress_count += 1
            validated.append({"id": item_id, "text": text, "status": status})
        if in_progress_count > 1:
            raise ValueError("Only one task can be in_progress at a time")
        self.items = validated
        return self.render()

    def render(self) -> str:
        if not self.items:
            return "No todos."
        lines = []
        for item in self.items:
            marker = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]"}[item["status"]]
            lines.append(f"{marker} #{item['id']}: {item['text']}")
        done = sum(1 for t in self.items if t["status"] == "completed")
        lines.append(f"\n({done}/{len(self.items)} completed)")
        return "\n".join(lines)

TODO = TodoManager()


# -- MessageBus: JSONL inbox per teammate (并发安全版本) --
class MessageBus:
    def __init__(self, inbox_dir: Path):
        self.dir = inbox_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "lead.jsonl").touch(exist_ok=True)
        self.locks = {}  # 每个 inbox 一个锁
        self.lock_manager = threading.Lock()

    def _get_lock(self, name: str) -> threading.Lock:
        """获取指定 inbox 的锁"""
        with self.lock_manager:
            if name not in self.locks:
                self.locks[name] = threading.Lock()
            return self.locks[name]

    def send(self, sender: str, to: str, content: str,
            msg_type: str = "message", extra: dict = None) -> str:
        if msg_type not in VALID_MSG_TYPES:
            return f"Error: Invalid type '{msg_type}'. Valid: {VALID_MSG_TYPES}"
        msg = {
            "type": msg_type,
            "from": sender,
            "content": content,
            "timestamp": time.time(),
        }
        if extra:
            msg.update(extra)
        inbox_path = self.dir / f"{to}.jsonl"

        # append 操作通常是原子的，但加锁更安全
        lock = self._get_lock(to)
        with lock:
            with open(inbox_path, "a", encoding='utf-8') as f:
                f.write(json.dumps(msg, ensure_ascii=False) + "\n")
        return f"Sent {msg_type} to {to}"

    def read_inbox(self, name: str) -> list:
        """原子读取并清空 inbox（使用重命名策略，增强错误处理）"""
        inbox_path = self.dir / f"{name}.jsonl"
        if not inbox_path.exists():
            return []

        # 使用重命名实现原子操作
        temp_path = self.dir / f"{name}.jsonl.reading"
        lock = self._get_lock(name)

        with lock:
            try:
                # 原子重命名（防止文件系统竞争）
                inbox_path.rename(temp_path)
            except FileNotFoundError:
                # 文件已被其他进程处理
                return []
            except PermissionError:
                # Windows 文件被占用
                print(f"[MessageBus] Inbox {name} is locked, retrying...")
                time.sleep(0.1)
                return []

        # 读取临时文件（此时不需要锁）
        try:
            messages = []
            for line in temp_path.read_text(encoding='utf-8', errors='replace').strip().splitlines():
                if line:
                    try:
                        messages.append(json.loads(line))
                    except json.JSONDecodeError as e:
                        print(f"[MessageBus] Invalid JSON in inbox {name}: {e}")
                        continue
            temp_path.unlink(missing_ok=True)
            return messages
        except Exception as e:
            print(f"[MessageBus] Error reading inbox {name}: {e}")
            # 恢复文件
            try:
                if temp_path.exists():
                    temp_path.rename(inbox_path)
            except Exception:
                pass  # 恢复失败，消息可能丢失
            return []

    def broadcast(self, sender: str, content: str, teammates: list) -> str:
        count = 0
        for name in teammates:
            if name != sender:
                self.send(sender, name, content, "broadcast")
                count += 1
        return f"Broadcast to {count} teammates"


BUS = MessageBus(INBOX_DIR)


class TaskManager:
    """Persistent team task state stored under .tasks/<team_name>/."""

    def __init__(self, tasks_dir: Path):
        self.dir = tasks_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self._next_id = self._max_id() + 1
        self.lock = threading.Lock()

    def _max_id(self) -> int:
        ids = []
        for path in self.dir.glob("task_*.json"):
            try:
                ids.append(int(path.stem.split("_")[1]))
            except (IndexError, ValueError):
                continue
        return max(ids) if ids else 0

    def _path(self, task_id: int) -> Path:
        return self.dir / f"task_{task_id}.json"

    def _load(self, task_id: int) -> dict:
        path = self._path(task_id)
        if not path.exists():
            raise ValueError(f"Task {task_id} not found")
        return json.loads(path.read_text(encoding='utf-8'))

    def _save(self, task: dict):
        self._path(task["id"]).write_text(
            json.dumps(task, indent=2, ensure_ascii=False),
            encoding='utf-8'
        )

    def create(self, subject: str, description: str = "", owner: str = "") -> str:
        with self.lock:
            task = {
                "id": self._next_id,
                "subject": subject,
                "description": description,
                "status": "pending",
                "blockedBy": [],
                "blocks": [],
                "owner": owner,
                "created_at": time.time(),
                "updated_at": time.time(),
            }
            self._save(task)
            self._next_id += 1
        return json.dumps(task, indent=2, ensure_ascii=False)

    def get(self, task_id: int) -> str:
        return json.dumps(self._load(task_id), indent=2, ensure_ascii=False)

    def update(self, task_id: int, status: str = None, owner: str = None,
               add_blocked_by: list = None, add_blocks: list = None) -> str:
        with self.lock:
            task = self._load(task_id)
            if status:
                if status not in ("pending", "in_progress", "completed"):
                    raise ValueError(f"Invalid status: {status}")
                task["status"] = status
                if status == "completed":
                    self._clear_dependency(task_id)
            if owner is not None:
                task["owner"] = owner
            if add_blocked_by:
                task["blockedBy"] = sorted(set(task.get("blockedBy", []) + add_blocked_by))
            if add_blocks:
                task["blocks"] = sorted(set(task.get("blocks", []) + add_blocks))
                for blocked_id in add_blocks:
                    try:
                        blocked = self._load(blocked_id)
                    except ValueError:
                        continue
                    if task_id not in blocked.get("blockedBy", []):
                        blocked.setdefault("blockedBy", []).append(task_id)
                        blocked["blockedBy"] = sorted(set(blocked["blockedBy"]))
                        blocked["updated_at"] = time.time()
                        self._save(blocked)
            task["updated_at"] = time.time()
            self._save(task)
        return json.dumps(task, indent=2, ensure_ascii=False)

    def _clear_dependency(self, completed_id: int):
        for path in self.dir.glob("task_*.json"):
            task = json.loads(path.read_text(encoding='utf-8'))
            if completed_id in task.get("blockedBy", []):
                task["blockedBy"].remove(completed_id)
                task["updated_at"] = time.time()
                self._save(task)

    def list_all(self) -> str:
        tasks = []
        for path in sorted(self.dir.glob("task_*.json")):
            tasks.append(json.loads(path.read_text(encoding='utf-8')))
        if not tasks:
            return "No tasks."
        lines = []
        for task in tasks:
            marker = {"pending": "[ ]", "in_progress": "[>]", "completed": "[x]"}.get(
                task.get("status"), "[?]"
            )
            owner = f" @{task['owner']}" if task.get("owner") else ""
            blocked = f" blockedBy={task['blockedBy']}" if task.get("blockedBy") else ""
            lines.append(f"{marker} #{task['id']} {task['subject']}{owner}{blocked}")
        return "\n".join(lines)


TASKS = TaskManager(TASKS_BASE_DIR / ACTIVE_TEAM_NAME)


# -- TeammateManager: 增强版线程管理 --
class TeammateManager:
    def __init__(self, team_dir: Path, team_name: str = "default",
                 session_manager: SessionManager = None):
        self.dir = team_dir
        self.team_name = team_name
        self.session_manager = session_manager or SESSION_MANAGER
        self.dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.dir / "config.json"
        self.config = self._load_config()
        self.bus = MessageBus(self.dir / "inbox")
        self.tasks = TaskManager(TASKS_BASE_DIR / self.team_name)
        self.threads = {}
        self.stop_events = {}  # 优雅关闭事件
        self.config_lock = threading.Lock()
        self.agent_messages = {}

    def _load_config(self) -> dict:
        if self.config_path.exists():
            return json.loads(self.config_path.read_text(encoding='utf-8'))
        return {
            "team_name": self.team_name,
            "members": [],
            "created_at": time.time(),
            "description": "",
        }

    def _save_config(self):
        with self.config_lock:
            self.config_path.write_text(json.dumps(self.config, indent=2, ensure_ascii=False), encoding='utf-8')

    def _find_member(self, name: str) -> Optional[dict]:
        for m in self.config["members"]:
            if m["name"] == name:
                return m
        return None

    def _update_member_status(self, name: str, status: str):
        """线程安全地更新成员状态"""
        member = self._find_member(name)
        if member:
            member["status"] = status
            member["last_update"] = time.time()
            self._save_config()

    def spawn(self, name: str, role: str, prompt: str) -> str:
        member = self._find_member(name)
        if member:
            if member["status"] not in ("idle", "shutdown", "error"):
                return f"Error: {name} is already {member['status']}"
            # 重启已存在的成员
            self._update_member_status(name, "starting")
        else:
            # 新成员
            self.config["members"].append({
                "name": name,
                "role": role,
                "status": "starting",
                "created_at": time.time(),
                "last_update": time.time(),
            })
            self._save_config()

        # 创建停止事件
        stop_event = threading.Event()
        self.stop_events[name] = stop_event

        self.agent_messages[name] = load_latest_messages(self.team_name, name) or []

        # 启动线程（非守护线程，支持优雅关闭）
        thread = threading.Thread(
            target=self._teammate_loop_wrapper,
            args=(name, role, prompt, stop_event, self.bus, self.tasks),
            daemon=False,
            name=f"teammate-{name}"
        )
        thread.start()
        self.threads[name] = thread
        return f"Spawned teammate '{name}' with role '{role}' in team '{self.team_name}'"

    def _teammate_loop_wrapper(self, name: str, role: str, prompt: str,
                               stop_event: threading.Event, bus: MessageBus,
                               tasks: TaskManager):
        """包装 teammate_loop，增加错误恢复"""
        try:
            print(f"[{name}] Thread starting, bus.dir={bus.dir}", flush=True)
            self._update_member_status(name, "working")
            teammate_loop(name, role, prompt, stop_event,
                          bus=bus, tasks=tasks,
                          team_config=self.config,
                          initial_messages=self.agent_messages.get(name))
        except KeyboardInterrupt:
            print(f"\n[{name}] Interrupted by user")
        except Exception as e:
            print(f"\n[{name}] CRASHED: {e}")
            print(traceback.format_exc())
            self._update_member_status(name, "error")
        finally:
            if self.agent_messages.get(name):
                save_session_messages(
                    self.agent_messages[name],
                    self.team_name,
                    name,
                    f"{name} session"
                )
            self._update_member_status(name, "shutdown")
            print(f"[{name}] Thread exited")

    def shutdown(self, name: str, timeout: float = 30.0) -> str:
        """优雅关闭指定 teammate"""
        if name not in self.stop_events:
            return f"Error: {name} is not running"

        print(f"[{name}] Sending shutdown signal...")
        self.stop_events[name].set()

        if name in self.threads:
            self.threads[name].join(timeout=timeout)
            if self.threads[name].is_alive():
                return f"Warning: {name} did not stop within {timeout}s"
            del self.threads[name]

        del self.stop_events[name]
        return f"Shutdown {name} successfully"

    def shutdown_all(self, timeout: float = 30.0):
        """关闭所有 teammate"""
        names = list(self.stop_events.keys())
        for name in names:
            self.shutdown(name, timeout)

    def list_all(self) -> str:
        lines = [f"Team: {self.config['team_name']}"]
        for m in self.config["members"]:
            alive = "🟢" if m["name"] in self.threads and self.threads[m["name"]].is_alive() else "🔴"
            lines.append(f"  {alive} {m['name']} ({m['role']}) - {m['status']}")
        return "\n".join(lines)


TEAM = TeammateManager(TEAM_DIR, ACTIVE_TEAM_NAME, SESSION_MANAGER)


# -- 子 agent 功能（后台任务）--
def run_subagent(name: str, prompt: str, description: str = "") -> str:
    """
    创建子 agent 执行后台任务，返回摘要
    子 agent 有独立的 context，但共享文件系统
    """
    print(f"[{name}] Spawning subagent: {description or prompt[:50]}")

    sub_system = f"""You are a subagent for teammate '{name}'.
Execute the task and return a concise summary.
Working directory: {WORKDIR}"""

    sub_messages = [{"role": "user", "content": prompt}]

    try:
        for turn in range(10):  # 最多 30 轮
            response = create_message(
                system=sub_system,
                messages=sub_messages,
                tools=CHILD_TOOLS,  # 子 agent 只有基础工具
                max_tokens=5000,
                timeout=60.0,
            )
            sub_messages.append({"role": "assistant", "content": response.content})

            if response.stop_reason != "tool_use":
                break

            # 执行工具调用
            results = []
            for block in response.content:
                # 统一处理 dict 和对象
                block_type = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)

                if block_type == "tool_use":
                    block_name = block.get("name") if isinstance(block, dict) else getattr(block, "name", "")
                    block_id = block.get("id") if isinstance(block, dict) else getattr(block, "id", "")
                    block_input = block.get("input") if isinstance(block, dict) else getattr(block, "input", {})

                    handler = TOOL_HANDLERS.get(block_name)
                    try:
                        output = handler(**block_input) if handler else f"Unknown tool: {block_name}"
                    except Exception as e:
                        output = f"Error: {e}"
                    results.append({
                        "type": "tool_result",
                        "tool_use_id": block_id,
                        "content": truncate_output(output)
                    })
            sub_messages.append({"role": "user", "content": results})

        # 提取最终文本摘要
        summary = ""
        for b in response.content:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    summary += b.get("text", "")
            elif hasattr(b, "text"):
                summary += b.text
        summary = summary or "(no summary)"
        print(f"[{name}] Subagent completed: {summary[:100]}")
        return summary

    except Exception as e:
        error_msg = f"Subagent failed: {e}"
        print(f"[{name}] {error_msg}")
        return error_msg


# -- Tools --
def decode_process_output(data: bytes) -> str:
    """Decode subprocess bytes robustly on Windows and Unix."""
    if not data:
        return ""

    encodings = [
        locale.getpreferredencoding(False),
        "utf-8",
        "utf-8-sig",
        "gbk",
        "cp936",
        "mbcs",
    ]
    candidates = []
    seen = set()
    for encoding in encodings:
        if not encoding or encoding.lower() in seen:
            continue
        seen.add(encoding.lower())
        try:
            text = data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
        bad_chars = text.count("\ufffd")
        mojibake_marks = sum(text.count(mark) for mark in ("锟", "Ã", "Â", "�"))
        private_use = sum(1 for ch in text if unicodedata.category(ch) == "Co")
        candidates.append((bad_chars * 100 + mojibake_marks * 10 + private_use, text))

    if candidates:
        return min(candidates, key=lambda item: item[0])[1]
    return data.decode("utf-8", errors="replace")


# 安全配置
ALLOWED_BASH_COMMANDS = {
    # 文件操作
    "ls", "dir", "cat", "head", "tail", "grep", "find", "tree", "where", "which",
    # 系统信息 / 路径
    "pwd", "whoami", "date", "echo", "env", "cd", "chcp", "wc", 
    # Git 操作
    "git",
    # Python 操作
    "python", "python3", "pip", "pip3",
    # 网络操作（只读）
    "curl", "wget", "ping",
    # 其他安全命令
    "wc", "sort", "uniq", "diff", "which", "type", "okx"
}

DANGEROUS_PATTERNS = [
    "rm -rf", "rm -fr", "del /s", "format", "mkfs",
    "> /dev/", "dd if=", ":(){ :|:& };:",  # fork bomb
    "chmod 777", "chown root",
]


def is_command_safe(command: str) -> tuple[bool, str]:
    """
    检查命令是否安全

    Returns:
        (is_safe, reason)
    """
    command_lower = command.lower().strip()

    # 检查危险模式
    for pattern in DANGEROUS_PATTERNS:
        if pattern in command_lower:
            return False, f"Dangerous pattern detected: {pattern}"

    # 提取命令名（第一个单词）
    cmd_name = command.strip().split()[0] if command.strip() else ""

    # 移除路径前缀（如 /usr/bin/python -> python）
    if "/" in cmd_name or "\\" in cmd_name:
        cmd_name = cmd_name.split("/")[-1].split("\\")[-1]

    # 检查是否在白名单中
    if cmd_name not in ALLOWED_BASH_COMMANDS:
        return False, f"Command '{cmd_name}' not in whitelist"

    return True, "OK"


def bash(command: str) -> str:
    """执行 shell 命令（带安全检查）"""
    # 安全检查
    is_safe, reason = is_command_safe(command)
    if not is_safe:
        return f"Security Error: {reason}\nCommand blocked for safety."

    try:
        env = os.environ.copy()
        env.setdefault('PYTHONIOENCODING', 'utf-8')
        env.setdefault('PYTHONUTF8', '1')
        # Prefer conda python if available (searches common paths)
        for conda_base in [os.path.expandvars(p) for p in [
            r'%USERPROFILE%\miniconda3', r'%USERPROFILE%\anaconda3',
            r'%USERPROFILE%\AppData\Local\anaconda3', r'C:\anaconda3']]:
            if Path(conda_base).exists():
                env['PATH'] = str(Path(conda_base)) + os.pathsep + \
                              str(Path(conda_base) / 'Scripts') + os.pathsep + \
                              str(Path(conda_base) / 'condabin') + os.pathsep + \
                              env.get('PATH', '')
                break
        result = subprocess.run(command, shell=True, capture_output=True, timeout=30, env=env)
        stdout = decode_process_output(result.stdout)
        stderr = decode_process_output(result.stderr)
        return stdout + stderr
    except subprocess.TimeoutExpired:
        return "Error: Command timeout (30s)"
    except Exception as e:
        return f"Error: {e}"


def read_file(path: str) -> str:
    """读取文件（带路径安全检查）"""
    try:
        file_path = Path(path).resolve()

        # 检查路径是否在工作目录内
        try:
            file_path.relative_to(WORKDIR.resolve())
        except ValueError:
            return f"Security Error: Path '{path}' is outside workspace"

        return file_path.read_text(encoding='utf-8', errors='replace')[:50000]
    except Exception as e:
        return f"Error: {e}"


def write_file(path: str, content: str) -> str:
    """写入文件（带路径安全检查）"""
    try:
        file_path = Path(path).resolve()

        # 检查路径是否在工作目录内
        try:
            file_path.relative_to(WORKDIR.resolve())
        except ValueError:
            return f"Security Error: Path '{path}' is outside workspace"

        file_path.write_text(content, encoding='utf-8')
        return f"Wrote {len(content)} chars to {path}"
    except Exception as e:
        return f"Error: {e}"


# 基础工具（子 agent 可用）
CHILD_TOOLS = [
    {"name": "bash", "description": "Run shell command",
     "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
    {"name": "read_file", "description": "Read file content",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "write_file", "description": "Write content to file",
     "input_schema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
    {"name": "todo", "description": "Update task list. Track progress on multi-step tasks.",
        "input_schema": {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}, "text": {"type": "string"}, "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]}}, "required": ["id", "text", "status"]}}}, "required": ["items"]}},
]

# Teammate 专用工具（包含通信 + 子 agent + skill + compact）
TEAMMATE_TOOLS = CHILD_TOOLS + [
    {"name": "send_message", "description": "Send message to another teammate",
     "input_schema": {"type": "object", "properties": {
         "to": {"type": "string"},
         "content": {"type": "string"},
         "msg_type": {"type": "string", "enum": list(VALID_MSG_TYPES), "default": "message"}
     }, "required": ["to", "content"]}},

    {"name": "read_inbox", "description": "Read your inbox messages",
     "input_schema": {"type": "object", "properties": {}}},

    {"name": "spawn_subagent", "description": "Spawn a subagent to handle time-consuming background tasks (e.g., queries, analysis). Returns summary.",
     "input_schema": {"type": "object", "properties": {
         "prompt": {"type": "string", "description": "Task for the subagent"},
         "description": {"type": "string", "description": "Short description of the task"}
     }, "required": ["prompt"]}},

    {"name": "load_skill", "description": "Load specialized knowledge by name (e.g.,  pdf, code-review).",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Skill name to load"}
     }, "required": ["name"]}},

    {"name": "list_skills", "description": "List available skills with short descriptions and tags.",
     "input_schema": {"type": "object", "properties": {}}},

    {"name": "alphaear_news_report", "description": "Fetch hot news/trending finance news with the alphaear-news skill. Use this for today's financial news reports.",
     "input_schema": {"type": "object", "properties": {
         "sources": {"type": "array", "items": {"type": "string"},
                     "description": "Optional NewsNow source ids, e.g. cls, wallstreetcn, xueqiu, weibo, zhihu"},
         "include_polymarket": {"type": "boolean", "default": True},
         "market_limit": {"type": "integer", "default": 10}
     }}},

    {"name": "run_skill_action", "description": "Run a registered action from a skill without using shell commands.",
     "input_schema": {"type": "object", "properties": {
         "skill_name": {"type": "string", "description": "Skill folder/name, e.g. alphaear-news"},
         "action": {"type": "string", "description": "Registered action name, e.g. hot_finance_report"},
         "args": {"type": "object", "description": "JSON arguments for the action"}
     }, "required": ["skill_name", "action"]}},

    {"name": "compact", "description": "Trigger manual conversation compression to free up context space.",
     "input_schema": {"type": "object", "properties": {
         "focus": {"type": "string", "description": "What to preserve in the summary"}
     }}},

    {"name": "task_create", "description": "Create a persistent team task stored on disk.",
     "input_schema": {"type": "object", "properties": {
         "subject": {"type": "string"},
         "description": {"type": "string"},
         "owner": {"type": "string"}
     }, "required": ["subject"]}},

    {"name": "task_update", "description": "Update a persistent team task's status, owner, or dependencies.",
     "input_schema": {"type": "object", "properties": {
         "task_id": {"type": "integer"},
         "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
         "owner": {"type": "string"},
         "addBlockedBy": {"type": "array", "items": {"type": "integer"}},
         "addBlocks": {"type": "array", "items": {"type": "integer"}}
     }, "required": ["task_id"]}},

    {"name": "task_list", "description": "List persistent tasks for the current team.",
     "input_schema": {"type": "object", "properties": {}}},

    {"name": "task_get", "description": "Get full details of a persistent task by ID.",
     "input_schema": {"type": "object", "properties": {
         "task_id": {"type": "integer"}
     }, "required": ["task_id"]}},

    {"name": "recall_transcript", "description": "Search compressed transcript history by keyword or question.",
     "input_schema": {"type": "object", "properties": {
         "keyword": {"type": "string", "description": "Search text or question"},
         "agent_name": {"type": "string", "description": "Optional agent name filter"},
         "top_k": {"type": "integer", "description": "Number of chunks to return", "default": 5}
     }, "required": ["keyword"]}},
]

# Lead 工具（包含团队管理 + skill + compact）
LEAD_TOOLS = TEAMMATE_TOOLS + [
    {"name": "plan_team", "description": "MANDATORY first call BEFORE any other tool. Analyze the task and decide whether to spawn teammates.",
     "input_schema": {"type": "object", "properties": {
         "task": {"type": "string", "description": "What the user asked for"},
         "need_team": {"type": "boolean", "description": "True if this requires spawning teammates"},
         "reasoning": {"type": "string", "description": "Why teammates are or aren't needed"},
         "members": {"type": "array", "description": "List of teammates to spawn (only if need_team=true)",
             "items": {"type": "object", "properties": {
                 "name": {"type": "string", "description": "Teammate name like strategy_engineer"},
                 "role": {"type": "string", "description": "What this teammate does"},
                 "prompt": {"type": "string", "description": "Initial task prompt for this teammate"}
             }}}
     }, "required": ["task", "need_team", "reasoning"]}},

    {"name": "spawn_teammate", "description": "Spawn a new persistent teammate",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string"},
         "role": {"type": "string"},
         "prompt": {"type": "string"}
     }, "required": ["name", "role", "prompt"]}},

    {"name": "list_team", "description": "List all teammates and their status",
     "input_schema": {"type": "object", "properties": {}}},

    {"name": "broadcast", "description": "Broadcast message to all teammates",
     "input_schema": {"type": "object", "properties": {"content": {"type": "string"}}, "required": ["content"]}},

    # Team 管理工具
    {"name": "create_team", "description": "Create a new team with custom name",
     "input_schema": {"type": "object", "properties": {
         "team_name": {"type": "string", "description": "Team name (auto-generated if empty)"},
         "description": {"type": "string", "description": "Team description"}
     }}},

    {"name": "list_teams", "description": "List all teams",
     "input_schema": {"type": "object", "properties": {}}},

    {"name": "switch_team", "description": "Switch to a different team",
     "input_schema": {"type": "object", "properties": {
         "team_name": {"type": "string"}
     }, "required": ["team_name"]}},

    # 会话管理工具
    {"name": "save_session", "description": "Save current session for later recovery",
     "input_schema": {"type": "object", "properties": {
         "description": {"type": "string", "description": "Session description"}
     }}},

    {"name": "load_session", "description": "Load a previous session",
     "input_schema": {"type": "object", "properties": {
         "session_id": {"type": "string"}
     }, "required": ["session_id"]}},

    {"name": "list_sessions", "description": "List recent sessions",
     "input_schema": {"type": "object", "properties": {
         "limit": {"type": "number", "description": "Max number of sessions to return", "default": 10}
     }}},

    {"name": "search_sessions", "description": "Search sessions by keyword",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string"}
     }, "required": ["query"]}},
]


# Tool handlers
TOOL_HANDLERS = {
    "bash": bash,
    "read_file": read_file,
    "write_file": write_file,
    "plan_team":  lambda task, need_team, reasoning, members=None: json.dumps({
        "plan_accepted": True, "need_team": need_team, "reasoning": reasoning,
        "members_to_spawn": members or [],
        "next_step": "Proceed to spawn teammates and execute the task." if need_team else "No teammates needed. Proceed with the task solo."
    }, indent=2, ensure_ascii=False),
    "todo":       lambda **kw: TODO.update(kw["items"]),
    "send_message": lambda to, content, msg_type="message": BUS.send("current", to, content, msg_type),
    "read_inbox": lambda: json.dumps(BUS.read_inbox("current"), indent=2, ensure_ascii=False),
    "spawn_teammate": lambda name, role, prompt: TEAM.spawn(name, role, prompt),
    "list_team": lambda: TEAM.list_all(),
    "broadcast": lambda content: BUS.broadcast("current", content, get_broadcast_teammates()),
    "spawn_subagent": lambda prompt, description="": run_subagent("current", prompt, description),
    "load_skill": lambda name: SKILL_LOADER.get_content(name),
    "list_skills": lambda: SKILL_LOADER.get_descriptions(),
    "alphaear_news_report": lambda sources=None, include_polymarket=True, market_limit=10: alphaear_news_report(
        sources, include_polymarket, market_limit
    ),
    "run_skill_action": lambda skill_name, action, args=None: run_skill_action(
        skill_name, action, args
    ),
    "compact": lambda focus="": "Manual compression requested.",
    "task_create": lambda subject, description="", owner="": TASKS.create(subject, description, owner),
    "task_update": lambda task_id, status=None, owner=None, addBlockedBy=None, addBlocks=None: TASKS.update(
        task_id, status, owner, addBlockedBy, addBlocks
    ),
    "task_list": lambda: TASKS.list_all(),
    "task_get": lambda task_id: TASKS.get(task_id),
    "recall_transcript": lambda keyword, agent_name="", top_k=5: rag_recall(
        TRANSCRIPT_DIR, keyword, top_k=top_k, agent_name=agent_name
    ),

    # Team 管理
    "create_team": lambda team_name="", description="": MULTI_TEAM.create_team(team_name or None, description),
    "list_teams": lambda: json.dumps(MULTI_TEAM.list_teams(), indent=2, ensure_ascii=False),
    "switch_team": lambda team_name: switch_to_team(team_name),

    # 会话管理
    "save_session": lambda description="": save_current_session(description),
    "load_session": lambda session_id: load_session_by_id(session_id),
    "list_sessions": lambda limit=10: json.dumps(
        SESSION_MANAGER.list_sessions(team_name=TEAM.team_name, limit=limit),
        indent=2, ensure_ascii=False
    ),
    "search_sessions": lambda query: json.dumps(
        SESSION_MANAGER.search_sessions(query),
        indent=2, ensure_ascii=False
    ),
}


# 辅助函数

# Teammates may call the leader by various names — normalize to "lead"
LEADER_ALIASES = {"lead", "leader", "admin", "master", "host", "user"}
def _norm_leader(name: str) -> str:
    return "lead" if name.lower() in LEADER_ALIASES else name
CURRENT_MESSAGES_CONTEXT = None


def save_session_messages(messages: list, team_name: str, agent_name: str,
                          description: str = "") -> str:
    """Persist conversation messages with team/agent metadata.
    Saves to BOTH global .sessions/ and team-specific .team/{team}/.sessions/{agent}/.
    """
    import time as _time
    metadata = {
        "team_name": team_name,
        "agent_name": agent_name,
        "description": description or f"{team_name}/{agent_name} session",
    }
    cleaned_messages = sanitize_messages_for_api(messages)
    jsonable_msgs = to_jsonable(cleaned_messages)

    session_id = SESSION_MANAGER.save_session("", jsonable_msgs, metadata)

    team_sessions_dir = TEAM_BASE_DIR / team_name / ".sessions" / agent_name
    team_sessions_dir.mkdir(parents=True, exist_ok=True)
    team_session_file = team_sessions_dir / f"{session_id}.json"
    session_data = {
        "session_id": session_id,
        "created_at": _time.time(),
        "messages": jsonable_msgs,
        "metadata": metadata
    }
    with open(team_session_file, 'w', encoding='utf-8') as f:
        json.dump(session_data, f, indent=2, ensure_ascii=False)

    return session_id


def _scan_team_session_files(team_name: str, agent_name: str = None):
    sessions_dir = TEAM_BASE_DIR / team_name / ".sessions"
    if not sessions_dir.exists():
        return []
    results = []
    pattern = f"**/{agent_name}/*.json" if agent_name else "**/*.json"
    for session_file in sorted(sessions_dir.glob(pattern), reverse=True):
        try:
            data = json.loads(session_file.read_text(encoding='utf-8'))
            sid = data.get("session_id", session_file.stem)
            results.append((sid, session_file, data))
        except Exception:
            continue
    results.sort(key=lambda x: x[2].get("created_at", 0), reverse=True)
    return results


def list_team_sessions_for_web(team_name: str, limit: int = 50):
    sessions = {}
    global_sessions = SESSION_MANAGER.list_sessions(team_name=team_name, limit=100)
    for gs in global_sessions:
        sid = gs["session_id"]
        sessions[sid] = {
            "session_id": sid,
            "created_at": gs.get("created_at", 0),
            "message_count": gs.get("message_count", 0),
            "metadata": gs.get("metadata", {}),
            "source": "saved"
        }
    team_files = _scan_team_session_files(team_name)
    for sid, file_path, data in team_files:
        if sid in sessions:
            if data.get("created_at", 0) > sessions[sid]["created_at"]:
                sessions[sid]["created_at"] = data["created_at"]
            if len(data.get("messages", [])) > sessions[sid]["message_count"]:
                sessions[sid]["message_count"] = len(data.get("messages", []))
        else:
            metadata = data.get("metadata", {})
            sessions[sid] = {
                "session_id": sid,
                "created_at": data.get("created_at", 0),
                "message_count": len(data.get("messages", [])),
                "metadata": metadata,
                "source": "team"
            }
    result = sorted(sessions.values(), key=lambda x: x["created_at"], reverse=True)
    return result[:limit]


def find_session_file(session_id: str):
    global_data = SESSION_MANAGER.load_session(session_id)
    if global_data:
        global_path = SESSIONS_DIR / f"{session_id}.json"
        return (str(global_path), global_data)
    if TEAM_BASE_DIR.exists():
        for team_dir in TEAM_BASE_DIR.iterdir():
            if not team_dir.is_dir():
                continue
            for session_file in team_dir.rglob(f"**/{session_id}.json"):
                try:
                    data = json.loads(session_file.read_text(encoding='utf-8'))
                    return (str(session_file), data)
                except Exception:
                    continue
    return (None, None)


def heartbeat_read_lead_inbox(team_name: str):
    inbox_dir = TEAM_BASE_DIR / team_name / "inbox"
    if not inbox_dir.exists():
        return []
    lead_inbox = inbox_dir / "lead.jsonl"
    if not lead_inbox.exists():
        lead_inbox.touch(exist_ok=True)
        return []
    lock_path = inbox_dir / "lead.jsonl.reading"
    try:
        lead_inbox.rename(lock_path)
    except (FileNotFoundError, PermissionError):
        return []
    messages = []
    try:
        for line in lock_path.read_text(encoding='utf-8', errors='replace').strip().splitlines():
            if line:
                try:
                    messages.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        lock_path.unlink(missing_ok=True)
        if not messages:
            lead_inbox.touch(exist_ok=True)
    except Exception:
        try:
            if lock_path.exists():
                lock_path.rename(lead_inbox)
        except Exception:
            pass
    return messages


def heartbeat_check_teammates(team_name: str):
    config_path = TEAM_BASE_DIR / team_name / "config.json"
    if not config_path.exists():
        return {'all_shutdown': False, 'member_changes': [], 'members': []}
    try:
        config = json.loads(config_path.read_text(encoding='utf-8'))
    except Exception:
        return {'all_shutdown': False, 'member_changes': [], 'members': []}
    is_active = (hasattr(TEAM, 'team_name') and TEAM.team_name == team_name)
    threads = getattr(TEAM, 'threads', {}) if is_active else {}
    members = []
    all_shutdown = True
    for m in config.get("members", []):
        name = m.get("name", "")
        config_status = m.get("status", "unknown")
        is_alive = name in threads and threads[name].is_alive() if is_active else False
        members.append({
            "name": name, "role": m.get("role", ""),
            "status": config_status, "is_alive": is_alive
        })
        if config_status not in ("shutdown", "error"):
            all_shutdown = False
    return {'all_shutdown': all_shutdown, 'member_changes': [], 'members': members}


def get_broadcast_teammates():
    targets = [m["name"] for m in TEAM.config.get("members", [])]
    if targets:
        return targets
    if INBOX_DIR.exists():
        for f in INBOX_DIR.glob("*.jsonl"):
            targets.append(f.stem)
    return sorted(set(targets))


def load_latest_messages(team_name: str, agent_name: str) -> list:
    """Load the most recent saved messages for a team agent."""
    sessions = SESSION_MANAGER.list_sessions(
        team_name=team_name,
        agent_name=agent_name,
        limit=1
    )
    if not sessions:
        return []
    session_data = SESSION_MANAGER.load_session(sessions[0]["session_id"])
    return sanitize_messages_for_api(session_data.get("messages", [])) if session_data else []


def get_current_team_status() -> dict:
    """Return current team state for CLI/Web UI."""
    return {
        "team_name": TEAM.team_name,
        "members": TEAM.config.get("members", []),
        "tasks": TASKS.list_all(),
        "sessions": SESSION_MANAGER.list_sessions(team_name=TEAM.team_name, limit=5),
    }


def switch_to_team(team_name: str) -> str:
    """切换到指定 team"""
    global ACTIVE_TEAM_NAME, TEAM, TEAM_DIR, INBOX_DIR, BUS, TASKS

    if TEAM.team_name == team_name:
        return f"Already using team '{team_name}'"

    TEAM.shutdown_all(timeout=5.0)

    if team_name not in MULTI_TEAM.teams:
        created = MULTI_TEAM.create_team(team_name, f"Auto-created team {team_name}")
        if created.startswith("Error:"):
            return created

    ACTIVE_TEAM_NAME = team_name
    TEAM_DIR = TEAM_BASE_DIR / team_name
    INBOX_DIR = TEAM_DIR / "inbox"
    BUS = MessageBus(INBOX_DIR)
    TASKS = TaskManager(TASKS_BASE_DIR / team_name)
    TEAM = TeammateManager(TEAM_DIR, team_name, SESSION_MANAGER)

    return f"Switched to team '{team_name}'"


def save_current_session(description: str = "") -> str:
    """保存当前会话"""
    if CURRENT_MESSAGES_CONTEXT is None:
        return "Error: No active conversation to save."
    session_id = save_session_messages(
        CURRENT_MESSAGES_CONTEXT,
        TEAM.team_name,
        "lead",
        description or "Lead session"
    )
    return f"Saved session: {session_id}"


def load_session_by_id(session_id: str) -> str:
    """加载会话"""
    session_data = SESSION_MANAGER.load_session(session_id)
    if not session_data:
        return f"Error: Session '{session_id}' not found"

    if CURRENT_MESSAGES_CONTEXT is not None:
        CURRENT_MESSAGES_CONTEXT[:] = sanitize_messages_for_api(session_data.get("messages", []))

    summary = SESSION_MANAGER.get_session_summary(session_id)
    return f"Session loaded:\n{summary}\n\nUse the loaded context to continue the conversation."


# -- Teammate Loop（持续监听版本）--
def teammate_loop(name: str, role: str, initial_prompt: str, stop_event: threading.Event,
                  bus=None, tasks=None, team_config: dict = None,
                  initial_messages: list = None):
    """持续运行的 teammate loop（带上下文压缩和内存泄漏防护）
    - bus: captured at spawn time, immune to switch_to_team() changes
    """
    if bus is None:
        bus = BUS
    if tasks is None:
        tasks = TASKS
    if team_config is None:
        team_config = getattr(TEAM, 'config', {})

    teammate_system = f"""You are '{name}', a {role} in the team.
Working directory: {WORKDIR}

Your responsibilities:
- Check your inbox regularly using read_inbox tool
- Respond to messages from teammates
- Use spawn_subagent for time-consuming tasks (queries, analysis)
- Send results back using send_message(to="lead") — the leader's inbox is always "lead"
- Use load_skill to access specialized knowledge
- Use task tools to persist durable work state for the team
- Call compact tool if context becomes too large

IMPORTANT: After completing a task, continue monitoring your inbox. Don't exit."""

    messages = list(initial_messages or [])
    has_initial_work = bool(initial_prompt and not messages)
    if has_initial_work:
        messages = [{"role": "user", "content": initial_prompt}]
    elif initial_prompt and messages:
        messages.append({"role": "user", "content": initial_prompt})
        has_initial_work = True
    TEAM.agent_messages[name] = messages
    idle_count = 0
    task_notice_sent = False
    manual_compact = False

    while not stop_event.is_set():
        try:
            # === 三层压缩机制 ===

            # Layer 1: Micro-compact (最轻量，每次请求前执行)
            messages, mc_stats = microcompact_messages(messages, query_source=f"teammate_{name}")
            if mc_stats:
                log_agent_event(name, f"✂️  Micro-compact: {mc_stats['type']}, "
                              f"saved ~{mc_stats.get('tokens_saved', 0)} tokens")

            # Layer 2: 检查上下文状态
            token_count = estimate_tokens(messages)
            state = context_mgr.calculate_state(token_count)

            # 显示警告
            if state["is_above_warning"] and not state["is_above_error"]:
                log_agent_event(name, f"⚠️  Context: {state['percent_left']}% remaining")
            elif state["is_above_error"]:
                log_agent_event(name, f"🔴 Context: {state['percent_left']}% remaining")

            # 阻塞限制
            if state["is_blocking"]:
                log_agent_event(name, "❌ Context limit reached, forcing full compression")
                messages[:] = compress_context_full(messages, agent_name=name, query_source='teammate')
                context_mgr.on_compress_success(token_count - estimate_tokens(messages))
                continue

            # Layer 3: 自动完整压缩
            if context_mgr.should_autocompact(token_count):
                log_agent_event(name, f"🔄 Auto-compacting (tokens: {token_count}/{state['threshold']})")
                try:
                    before_tokens = token_count
                    messages[:] = compress_context_full(messages, agent_name=name, query_source='teammate')
                    after_tokens = estimate_tokens(messages)
                    context_mgr.on_compress_success(before_tokens - after_tokens)
                    log_agent_event(name, f"✅ Compression successful (saved ~{before_tokens - after_tokens} tokens)")
                except Exception as e:
                    context_mgr.on_compress_failure()
                    log_agent_event(name, f"❌ Compression failed: {e}")
                    if context_mgr.compress_failures >= 3:
                        log_agent_event(name, "⛔ Auto-compact disabled (circuit breaker)")

            # 防止内存泄漏：如果消息数量过多，强制压缩
            if len(messages) > 150:
                log_agent_event(name, f"Message count too high ({len(messages)}), forcing compact...")
                messages[:] = compress_context_full(messages, agent_name=name, query_source='teammate')

            # Poll inbox in Python while idle. Avoid spending an LLM call just to
            # discover that there are no messages.
            inbox_messages = bus.read_inbox(name)
            if inbox_messages:
                log_agent_event(name, f"received {len(inbox_messages)} inbox message(s)")
                messages.append({
                    "role": "user",
                    "content": "New inbox messages:\n" + json.dumps(
                        inbox_messages, indent=2, ensure_ascii=False
                    ) + (
                        "\n\nTreat these messages as assigned work. Do the work autonomously, "
                        "then send a concise completion or blocked status to lead with send_message."
                    )
                })
                idle_count = 0
                has_initial_work = True
                task_notice_sent = False
            elif not has_initial_work:
                idle_count += 1
                if idle_count % 12 == 0:
                    log_agent_event(name, "idle, inbox empty")
                time.sleep(5)
                continue
            has_initial_work = False

            # 执行一轮 agent_loop
            log_agent_event(name, f"calling model with {len(messages)} message(s)")
            response = create_message(
                system=teammate_system,
                messages=messages,
                tools=TEAMMATE_TOOLS,
                max_tokens=5000,
                timeout=60.0,
            )
            messages.append({"role": "assistant", "content": response.content})

            # 统一处理 dict 和对象
            tool_use_count = 0
            for block in response.content:
                block_type = block.get("type") if isinstance(block, dict) else getattr(block, "type", "")
                if block_type == "tool_use":
                    tool_use_count += 1

            log_agent_event(name, f"model returned stop_reason={response.stop_reason}, tool_calls={tool_use_count}")

            # 处理工具调用
            if response.stop_reason == "tool_use":
                results = []
                manual_compact = False

                for block in response.content:
                    # 统一处理 dict 和对象
                    block_type = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)

                    if block_type == "tool_use":
                        block_name = block.get("name") if isinstance(block, dict) else getattr(block, "name", "")
                        block_id = block.get("id") if isinstance(block, dict) else getattr(block, "id", "")
                        block_input = block.get("input") if isinstance(block, dict) else getattr(block, "input", {})

                        # 检查是否是 compact 工具
                        if block_name == "compact":
                            manual_compact = True
                            output = "Compressing..."
                        else:
                            # 替换 "current" 为实际名字
                            try:
                                log_agent_event(name, f"running tool: {block_name}")
                                if block_name in ("send_message", "read_inbox", "broadcast",
                                                  "spawn_subagent", "task_create",
                                                  "task_update", "task_list", "task_get"):
                                    if block_name == "send_message":
                                        to = _norm_leader(block_input["to"])
                                        output = bus.send(name, to, block_input["content"],
                                                         block_input.get("msg_type", "message"))
                                        if block_input.get("to") == "lead":
                                            task_notice_sent = True
                                    elif block_name == "read_inbox":
                                        output = json.dumps(bus.read_inbox(name), indent=2, ensure_ascii=False)
                                    elif block_name == "broadcast":
                                        targets = [
                                            m.get("name") for m in team_config.get("members", [])
                                            if m.get("name") and m.get("name") != name
                                        ]
                                        if not targets and bus.dir.exists():
                                            targets = [f.stem for f in bus.dir.glob("*.jsonl") if f.stem != name]
                                        output = bus.broadcast(name, block_input["content"], sorted(set(targets)))
                                    elif block_name == "spawn_subagent":
                                        output = run_subagent(name, block_input["prompt"],
                                                             block_input.get("description", ""))
                                    elif block_name == "task_create":
                                        output = tasks.create(
                                            block_input["subject"],
                                            block_input.get("description", ""),
                                            block_input.get("owner", "")
                                        )
                                    elif block_name == "task_update":
                                        output = tasks.update(
                                            block_input["task_id"],
                                            block_input.get("status"),
                                            block_input.get("owner"),
                                            block_input.get("addBlockedBy"),
                                            block_input.get("addBlocks")
                                        )
                                    elif block_name == "task_list":
                                        output = tasks.list_all()
                                    elif block_name == "task_get":
                                        output = tasks.get(block_input["task_id"])
                                else:
                                    handler = TOOL_HANDLERS.get(block_name)
                                    output = handler(**block_input) if handler else f"Unknown tool: {block_name}"
                            except Exception as e:
                                output = f"Error: {e}\n{traceback.format_exc()}"

                        log_agent_event(name, f"{block_name}: {str(output)[:200]}")
                        results.append({
                            "type": "tool_result",
                            "tool_use_id": block_id,
                            "content": truncate_output(output),
                        })

                results.append({
                    "type": "text",
                    "text": (
                        "Continue from these tool results. If the assigned task is complete, "
                        "send a concise result to lead with send_message. If it is blocked, "
                        "send lead the blocker and what you need next."
                    )
                })
                messages.append({"role": "user", "content": results})
                has_initial_work = True

                # Manual compact (LLM 主动调用)
                if manual_compact:
                    log_agent_event(name, "🔧 Manual compact triggered")
                    before_tokens = estimate_tokens(messages)
                    messages[:] = compress_context_full(messages, agent_name=name, query_source='manual')
                    after_tokens = estimate_tokens(messages)
                    context_mgr.on_compress_success(before_tokens - after_tokens)
                    log_agent_event(name, f"✅ Manual compression saved ~{before_tokens - after_tokens} tokens")

                idle_count = 0  # 重置空闲计数
            else:
                # 模型没有调用工具，进入空闲状态
                log_agent_event(name, "turn finished without tool calls")
                # Notify leader if turn produced a response
                last = messages[-1] if messages else None
                if last and last["role"] == "assistant":
                    last_text = ""
                    content = last.get("content", "")
                    if isinstance(content, list):
                        for b in content:
                            bt = b.get("type") if isinstance(b, dict) else getattr(b, "type", "")
                            if bt == "text":
                                last_text = (b.get("text") if isinstance(b, dict) else getattr(b, "text", ""))[:200]
                                break
                    elif isinstance(content, str):
                        last_text = content[:200]
                    if last_text and not task_notice_sent:
                        bus.send(name, "lead", f"[{name}] Task completed: {last_text}")
                        task_notice_sent = True
                idle_count += 1
                time.sleep(5)  # 空闲等待; 下一轮由 Python 直接检查 inbox

            # 限制 context 长度（保留最近消息）
            if len(messages) > 50:
                log_agent_event(name, "Trimming context (keeping recent 30 messages)")
                messages[:] = trim_messages_safely(messages, keep_recent=30)

        except KeyboardInterrupt:
            break
        except Exception as e:
            error_msg = str(e)
            print(f"[{name}] Error in loop: {e}")

            # 检查是否是速率限制错误
            if "rate_limit" in error_msg.lower() or "429" in error_msg:
                print(f"[{name}] Rate limit reached. Waiting 60 seconds...")
                time.sleep(60)  # 速率限制错误等待 60 秒
            elif "timeout" in error_msg.lower():
                print(f"[{name}] Timeout error. Waiting 10 seconds...")
                time.sleep(10)  # 超时错误等待 10 秒
            else:
                time.sleep(5)  # 其他错误等待 5 秒


# -- Lead Agent Loop（带三层压缩）--
def agent_loop(messages: list):
    """Lead agent 的单轮执行（带三层压缩机制）"""
    global CURRENT_MESSAGES_CONTEXT
    CURRENT_MESSAGES_CONTEXT = messages
    manual_compact = False

    # === 三层压缩机制 ===

    # Layer 1: Micro-compact (最轻量，每次请求前执行)
    messages_before_mc = len(messages)
    messages[:], mc_stats = microcompact_messages(messages, query_source='repl_main_thread')
    if mc_stats:
        print(f"✂️  Micro-compact: {mc_stats['type']}, saved ~{mc_stats.get('tokens_saved', 0)} tokens")

    # Layer 2: 检查上下文状态
    token_count = estimate_tokens(messages)
    state = context_mgr.calculate_state(token_count)

    # 显示状态
    if state["is_above_warning"]:
        print(context_mgr.format_state_message(state))

    # 阻塞限制
    if state["is_blocking"]:
        print("❌ Context limit reached. Please use /compact to continue.")
        return

    # Layer 3: 自动完整压缩
    if context_mgr.should_autocompact(token_count):
        print(f"🔄 Auto-compacting (tokens: {token_count}/{state['context_window']})")
        try:
            before_tokens = token_count
            messages[:] = compress_context_full(messages, agent_name="lead", query_source='autocompact')
            after_tokens = estimate_tokens(messages)
            context_mgr.on_compress_success(before_tokens - after_tokens)
            print(f"✅ Compression successful (saved ~{before_tokens - after_tokens} tokens)")
        except Exception as e:
            context_mgr.on_compress_failure()
            print(f"❌ Compression failed: {e}")
            if context_mgr.compress_failures >= 3:
                print("⛔ Auto-compact disabled. Use /compact manually.")
                return

    # 防止内存泄漏：如果消息数量过多，强制压缩
    if len(messages) > 150:
        print(f"[lead] Message count too high ({len(messages)}), forcing compact...")
        messages[:] = compress_context_full(messages, agent_name="lead", query_source='force')

    for turn in range(30):

        # 自动注入 inbox 提醒
        if len(messages) > 1 and messages[-1]["role"] == "user":
            last_content = messages[-1]["content"]
            if isinstance(last_content, str) and "inbox" not in last_content.lower():
                messages.append({
                    "role": "user",
                    "content": "Remember to check your inbox with read_inbox if waiting for teammate responses."
                })

        response = create_message(
            system=SYSTEM,
            messages=messages,
            tools=LEAD_TOOLS,
            max_tokens=8000,
            timeout=120.0,
        )
        messages.append({"role": "assistant", "content": response.content})

        if response.stop_reason != "tool_use":
            return

        results = []
        manual_compact = False

        for block in response.content:
            # 统一处理 dict 和对象
            block_type = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)

            if block_type == "tool_use":
                # 提取属性（兼容 dict 和对象）
                block_name = block.get("name") if isinstance(block, dict) else getattr(block, "name", "")
                block_id = block.get("id") if isinstance(block, dict) else getattr(block, "id", "")
                block_input = block.get("input") if isinstance(block, dict) else getattr(block, "input", {})

                # 检查是否是 compact 工具
                if block_name == "compact":
                    manual_compact = True
                    output = "Compressing..."
                else:
                    try:
                        # Lead 的特殊处理
                        if block_name in ("send_message", "read_inbox", "broadcast", "spawn_subagent"):
                            if block_name == "send_message":
                                output = BUS.send("lead", block_input["to"], block_input["content"],
                                                 block_input.get("msg_type", "message"))
                            elif block_name == "read_inbox":
                                output = json.dumps(BUS.read_inbox("lead"), indent=2, ensure_ascii=False)
                            elif block_name == "broadcast":
                                output = BUS.broadcast("lead", block_input["content"],
                                                      get_broadcast_teammates())
                            elif block_name == "spawn_subagent":
                                output = run_subagent("lead", block_input["prompt"],
                                                     block_input.get("description", ""))
                        else:
                            handler = TOOL_HANDLERS.get(block_name)
                            output = handler(**block_input) if handler else f"Unknown tool: {block_name}"
                    except Exception as e:
                        output = f"Error: {e}\n{traceback.format_exc()}"

                print(f"> {block_name}: {str(output)[:200]}")
                results.append({
                    "type": "tool_result",
                    "tool_use_id": block_id,
                    "content": truncate_output(output),
                })

        messages.append({"role": "user", "content": results})

        # Manual compact (LLM 主动调用)
        if manual_compact:
            print("🔧 Manual compact triggered")
            before_tokens = estimate_tokens(messages)
            messages[:] = compress_context_full(messages, agent_name="lead", query_source='manual')
            after_tokens = estimate_tokens(messages)
            context_mgr.on_compress_success(before_tokens - after_tokens)
            print(f"✅ Manual compression saved ~{before_tokens - after_tokens} tokens")


if __name__ == "__main__":
    history = load_latest_messages(TEAM.team_name, "lead")
    if history:
        print(f"[session] Restored {len(history)} lead messages for team '{TEAM.team_name}'")
    print("Agent Teams (Enhanced) - Type /help for commands")

    try:
        while True:
            try:
                query = input("\033[36ms09 >> \033[0m")
            except (EOFError, KeyboardInterrupt):
                break

            if query.strip().lower() in ("q", "exit", ""):
                break

            # 特殊命令
            if query.strip() == "/compact":
                if history:
                    print("🔧 Manual compaction...")
                    before = estimate_tokens(history)

                    # 先尝试 micro-compact
                    history[:], mc_stats = microcompact_messages(history, query_source='manual')
                    after_mc = estimate_tokens(history)

                    if mc_stats:
                        print(f"✂️  Micro-compact: {mc_stats['type']}, saved ~{before - after_mc} tokens")

                    # 如果还超过阈值，执行完整压缩
                    state = context_mgr.calculate_state(after_mc)
                    if state["is_above_autocompact"] or after_mc > CONTEXT_THRESHOLD:
                        history[:] = compress_context_full(history, agent_name="lead", query_source='manual')
                        after_full = estimate_tokens(history)
                        context_mgr.on_compress_success(after_mc - after_full)
                        print(f"✅ Full compact: saved ~{after_mc - after_full} tokens")

                    final_tokens = estimate_tokens(history)
                    print(f"📊 Total: {before} → {final_tokens} tokens ({100 - int(final_tokens/before*100)}% reduction)")

                    # 显示当前状态
                    final_state = context_mgr.calculate_state(final_tokens)
                    print(context_mgr.format_state_message(final_state))
                continue
            if query.strip() == "/team":
                print(TEAM.list_all())
                continue
            if query.strip().startswith("/team "):
                team_name = query.strip().split(maxsplit=1)[1]
                if history:
                    session_id = save_session_messages(history, TEAM.team_name, "lead", "Auto-save before team switch")
                    print(f"Saved session: {session_id}")
                print(switch_to_team(team_name))
                history = load_latest_messages(TEAM.team_name, "lead")
                if history:
                    print(f"[session] Restored {len(history)} lead messages for team '{TEAM.team_name}'")
                continue
            if query.strip() == "/teams":
                print(json.dumps(MULTI_TEAM.list_teams(), indent=2, ensure_ascii=False))
                continue
            if query.strip() == "/tasks":
                print(TASKS.list_all())
                continue
            if query.strip() == "/sessions":
                print(json.dumps(SESSION_MANAGER.list_sessions(team_name=TEAM.team_name), indent=2, ensure_ascii=False))
                continue
            if query.strip() == "/inbox":
                print(json.dumps(BUS.read_inbox("lead"), indent=2))
                continue
            if query.strip() == "/skills":
                print(SKILL_LOADER.get_descriptions())
                continue
            if query.strip().startswith("/shutdown "):
                name = query.strip().split()[1]
                print(TEAM.shutdown(name))
                continue
            if query.strip() == "/help":
                print("""
Commands:
  /compact       - Manually trigger context compression (micro + full if needed)
  /context       - Show current context usage and compression stats
  /team          - List all teammates
  /team <name>   - Switch to or create a named team
  /teams         - List teams
  /tasks         - List persistent tasks for current team
  /sessions      - List saved sessions for current team
  /inbox         - Check lead's inbox
  /skills        - List available skills
  /shutdown <name> - Shutdown a teammate
  q, exit        - Quit (will shutdown all teammates)

Context Compression (3 layers):
  1. Micro-compact (time-based): Auto-clears old tool results after 5min idle
  2. Micro-compact (cached): Auto-keeps only recent 5 tool results when 10+ accumulated
  3. Full compact: LLM summarization when context exceeds threshold
                """)
                continue
            if query.strip() == "/context":
                if history:
                    token_count = estimate_tokens(history)
                    state = context_mgr.calculate_state(token_count)
                    mc_stats = get_microcompact_stats()
                    ctx_stats = context_mgr.get_stats()

                    print("\n📊 Context Status:")
                    print(f"  Messages: {len(history)}")
                    print(f"  Tokens: {token_count:,} / {state['threshold']:,} ({state['percent_left']}% remaining)")
                    print(f"  Effective window: {state['effective_window']:,}")
                    print(f"  Blocking limit: {state['blocking_limit']:,}")
                    print()
                    print(f"  Status: {context_mgr.format_state_message(state)}")
                    print()
                    print("🔧 Compression Stats:")
                    print(f"  Total compressions: {ctx_stats['total_compactions']}")
                    print(f"  Total tokens saved: {ctx_stats['total_tokens_saved']:,}")
                    print(f"  Consecutive failures: {ctx_stats['consecutive_failures']}")
                    print(f"  Circuit breaker: {'🔴 Active' if ctx_stats['circuit_breaker_active'] else '✅ OK'}")
                    print()
                    print("✂️  Micro-compact Stats:")
                    print(f"  Registered tools: {mc_stats['registered_tools']}")
                    print(f"  Active tools: {mc_stats['active_tools']}")
                    print(f"  Deleted tools: {mc_stats['deleted_tools']}")
                    print(f"  Trigger threshold: {mc_stats['trigger_threshold']}")
                    print()
                else:
                    print("No active conversation.")
                continue
                continue

            history.append({"role": "user", "content": query})
            agent_loop(history)
            save_session_messages(history, TEAM.team_name, "lead", "Lead session")

            # 打印响应
            response_content = history[-1]["content"]
            if isinstance(response_content, list):
                for block in response_content:
                    # 统一处理 dict 和对象
                    if isinstance(block, dict):
                        if block.get("type") == "text":
                            print(block.get("text", ""))
                    elif hasattr(block, "text"):
                        print(block.text)
            print()

    finally:
        if history:
            save_session_messages(history, TEAM.team_name, "lead", "Lead session on shutdown")
        print("\nShutting down all teammates...")
        TEAM.shutdown_all(timeout=10.0)
        print("Goodbye!")
