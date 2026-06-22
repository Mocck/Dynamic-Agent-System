"""
micro_compact.py - 细粒度上下文压缩
基于 Claude Code 的 microCompact 策略
"""

import json
import time
from typing import List, Dict, Set, Optional, Tuple
from dataclasses import dataclass
from datetime import datetime, timedelta

# 可压缩的工具类型
COMPACTABLE_TOOLS = {
    "read_file",
    "bash",
    "powershell", 
    "grep",
    "glob",
    "web_search",
    "web_fetch",
    "edit_file",
    "write_file",
}

# 清理后的占位符
CLEARED_MESSAGE = "[Old tool result content cleared]"

# 图片/文档的固定 token 估算
IMAGE_MAX_TOKEN_SIZE = 2000


@dataclass
class TimeBasedMCConfig:
    """时间触发的 micro-compact 配置"""
    enabled: bool = True
    gap_threshold_minutes: float = 5.0  # 5 分钟无活动后触发
    keep_recent: int = 3  # 保留最近 3 个工具结果


@dataclass
class CachedMCConfig:
    """基于计数的 micro-compact 配置"""
    enabled: bool = True
    trigger_threshold: int = 10  # 累积 10 个工具结果后触发
    keep_recent: int = 5  # 保留最近 5 个


class MicroCompactor:
    """细粒度上下文压缩器"""
    
    def __init__(self):
        self.time_config = TimeBasedMCConfig()
        self.cached_config = CachedMCConfig()
        
        # 跟踪已注册的工具结果
        self.registered_tools: Set[str] = set()
        self.tool_order: List[str] = []  # 按时间顺序
        self.deleted_tools: Set[str] = set()
        
    def reset(self):
        """重置状态（在完整压缩后调用）"""
        self.registered_tools.clear()
        self.tool_order.clear()
        self.deleted_tools.clear()
    
    def collect_compactable_tool_ids(self, messages: List[Dict]) -> List[str]:
        """收集所有可压缩的工具 ID"""
        tool_ids = []
        for msg in messages:
            if msg["role"] == "assistant":
                for block in msg.get("content", []):
                    if isinstance(block, dict):
                        block_type = block.get("type")
                        tool_name = block.get("name")
                    else:
                        block_type = getattr(block, "type", None)
                        tool_name = getattr(block, "name", None)
                    
                    if block_type == "tool_use" and tool_name in COMPACTABLE_TOOLS:
                        tool_id = block.get("id") if isinstance(block, dict) else getattr(block, "id")
                        tool_ids.append(tool_id)
        return tool_ids
    
    def calculate_tool_result_tokens(self, block: Dict) -> int:
        """计算工具结果的 token 数"""
        content = block.get("content")
        if not content:
            return 0
        
        if isinstance(content, str):
            return len(content) // 4  # 粗略估算：4 字符 ≈ 1 token
        
        if isinstance(content, list):
            total = 0
            for item in content:
                if isinstance(item, dict):
                    if item.get("type") == "text":
                        total += len(item.get("text", "")) // 4
                    elif item.get("type") in ["image", "document"]:
                        total += IMAGE_MAX_TOKEN_SIZE
            return total
        
        return 0
    
    def evaluate_time_based_trigger(
        self, 
        messages: List[Dict]
    ) -> Optional[Tuple[float, TimeBasedMCConfig]]:
        """
        评估是否应该触发基于时间的压缩
        返回：(距离上次响应的分钟数, 配置) 或 None
        """
        if not self.time_config.enabled:
            return None
        
        # 找到最后一条 assistant 消息
        last_assistant = None
        for msg in reversed(messages):
            if msg["role"] == "assistant":
                last_assistant = msg
                break
        
        if not last_assistant:
            return None
        
        # 计算时间差
        timestamp = last_assistant.get("timestamp")
        if not timestamp:
            return None
        
        try:
            if isinstance(timestamp, (int, float)):
                last_time = datetime.fromtimestamp(timestamp)
            else:
                last_time = datetime.fromisoformat(str(timestamp))
            
            gap_minutes = (datetime.now() - last_time).total_seconds() / 60
            
            if gap_minutes >= self.time_config.gap_threshold_minutes:
                return (gap_minutes, self.time_config)
        except Exception:
            pass
        
        return None
    
    def time_based_microcompact(
        self, 
        messages: List[Dict]
    ) -> Optional[Tuple[List[Dict], Dict]]:
        """
        基于时间的 micro-compact
        返回：(压缩后的消息, 统计信息) 或 None
        """
        trigger = self.evaluate_time_based_trigger(messages)
        if not trigger:
            return None
        
        gap_minutes, config = trigger
        
        # 收集可压缩的工具 ID
        compactable_ids = self.collect_compactable_tool_ids(messages)
        
        # 保留最近 N 个
        keep_recent = max(1, config.keep_recent)
        keep_set = set(compactable_ids[-keep_recent:])
        clear_set = set(compactable_ids) - keep_set
        
        if not clear_set:
            return None
        
        # 清理工具结果内容
        tokens_saved = 0
        result = []
        
        for msg in messages:
            if msg["role"] != "user":
                result.append(msg)
                continue
            
            content = msg.get("content", [])
            if not isinstance(content, list):
                result.append(msg)
                continue
            
            new_content = []
            touched = False
            
            for block in content:
                if isinstance(block, dict):
                    block_type = block.get("type")
                    tool_use_id = block.get("tool_use_id")
                    block_content = block.get("content")
                else:
                    block_type = getattr(block, "type", None)
                    tool_use_id = getattr(block, "tool_use_id", None)
                    block_content = getattr(block, "content", None)
                
                # 清理旧工具结果
                if (block_type == "tool_result" and 
                    tool_use_id in clear_set and 
                    block_content != CLEARED_MESSAGE):
                    
                    tokens_saved += self.calculate_tool_result_tokens(
                        block if isinstance(block, dict) else block.__dict__
                    )
                    
                    # 创建清理后的 block
                    if isinstance(block, dict):
                        new_block = {**block, "content": CLEARED_MESSAGE}
                    else:
                        new_block = type(block)(
                            **{**block.__dict__, "content": CLEARED_MESSAGE}
                        )
                    new_content.append(new_block)
                    touched = True
                else:
                    new_content.append(block)
            
            if touched:
                result.append({**msg, "content": new_content})
            else:
                result.append(msg)
        
        if tokens_saved == 0:
            return None
        
        stats = {
            "type": "time_based",
            "gap_minutes": round(gap_minutes, 1),
            "tools_cleared": len(clear_set),
            "tools_kept": len(keep_set),
            "tokens_saved": tokens_saved,
        }
        
        print(f"[TIME-BASED MC] Gap {stats['gap_minutes']}min, "
              f"cleared {stats['tools_cleared']} tools (~{tokens_saved} tokens), "
              f"kept last {stats['tools_kept']}")
        
        # 重置状态（因为我们修改了消息内容）
        self.reset()
        
        return (result, stats)
    
    def cached_microcompact(
        self, 
        messages: List[Dict]
    ) -> Optional[Tuple[List[str], Dict]]:
        """
        基于计数的 micro-compact（模拟 cache_edits）
        返回：(要删除的工具 ID 列表, 统计信息) 或 None
        
        注意：这个版本不修改消息内容，只返回要删除的 ID
        实际删除由调用者处理（模拟 API 层的 cache_edits）
        """
        if not self.cached_config.enabled:
            return None
        
        compactable_ids = self.collect_compactable_tool_ids(messages)
        
        # 注册新工具
        for tool_id in compactable_ids:
            if tool_id not in self.registered_tools:
                self.registered_tools.add(tool_id)
                self.tool_order.append(tool_id)
        
        # 计算活跃工具数
        active_count = len(self.tool_order) - len(self.deleted_tools)
        
        # 检查是否达到触发阈值
        if active_count < self.cached_config.trigger_threshold:
            return None
        
        # 计算要删除的工具
        keep_recent = self.cached_config.keep_recent
        tools_to_delete = []
        
        for tool_id in self.tool_order:
            if tool_id in self.deleted_tools:
                continue
            
            # 保留最近 N 个
            active_tools = [t for t in self.tool_order if t not in self.deleted_tools]
            if active_tools.index(tool_id) < len(active_tools) - keep_recent:
                tools_to_delete.append(tool_id)
                self.deleted_tools.add(tool_id)
        
        if not tools_to_delete:
            return None
        
        stats = {
            "type": "cached",
            "tools_deleted": len(tools_to_delete),
            "active_count": active_count - len(tools_to_delete),
            "trigger_threshold": self.cached_config.trigger_threshold,
            "keep_recent": keep_recent,
        }
        
        print(f"[CACHED MC] Deleting {len(tools_to_delete)} tools, "
              f"{stats['active_count']} remain active")
        
        return (tools_to_delete, stats)
    
    def apply_cached_deletions(
        self, 
        messages: List[Dict], 
        tools_to_delete: List[str]
    ) -> List[Dict]:
        """
        应用缓存删除（清理工具结果内容）
        这模拟了 API 层的 cache_edits 效果
        """
        delete_set = set(tools_to_delete)
        result = []
        
        for msg in messages:
            if msg["role"] != "user":
                result.append(msg)
                continue
            
            content = msg.get("content", [])
            if not isinstance(content, list):
                result.append(msg)
                continue
            
            new_content = []
            for block in content:
                if isinstance(block, dict):
                    block_type = block.get("type")
                    tool_use_id = block.get("tool_use_id")
                else:
                    block_type = getattr(block, "type", None)
                    tool_use_id = getattr(block, "tool_use_id", None)
                
                if block_type == "tool_result" and tool_use_id in delete_set:
                    # 清理内容
                    if isinstance(block, dict):
                        new_content.append({**block, "content": CLEARED_MESSAGE})
                    else:
                        new_content.append(
                            type(block)(**{**block.__dict__, "content": CLEARED_MESSAGE})
                        )
                else:
                    new_content.append(block)
            
            result.append({**msg, "content": new_content})
        
        return result
    
    def microcompact(
        self, 
        messages: List[Dict],
        query_source: Optional[str] = None
    ) -> Tuple[List[Dict], Optional[Dict]]:
        """
        主入口：执行 micro-compact
        返回：(压缩后的消息, 统计信息或None)
        """
        # 递归保护
        if query_source in ["compact", "compression", "session_memory"]:
            return (messages, None)
        
        # 第一优先级：时间触发（因为 cache 已经过期）
        time_result = self.time_based_microcompact(messages)
        if time_result:
            return time_result
        
        # 第二优先级：基于计数的缓存压缩
        cached_result = self.cached_microcompact(messages)
        if cached_result:
            tools_to_delete, stats = cached_result
            compressed = self.apply_cached_deletions(messages, tools_to_delete)
            return (compressed, stats)
        
        # 无需压缩
        return (messages, None)


# 全局实例
_micro_compactor = MicroCompactor()


def microcompact_messages(
    messages: List[Dict],
    query_source: Optional[str] = None
) -> Tuple[List[Dict], Optional[Dict]]:
    """便捷函数：执行 micro-compact"""
    return _micro_compactor.microcompact(messages, query_source)


def reset_microcompact_state():
    """重置 micro-compact 状态（在完整压缩后调用）"""
    _micro_compactor.reset()


def get_microcompact_stats() -> Dict:
    """获取当前 micro-compact 状态统计"""
    active_count = len(_micro_compactor.tool_order) - len(_micro_compactor.deleted_tools)
    return {
        "registered_tools": len(_micro_compactor.registered_tools),
        "active_tools": active_count,
        "deleted_tools": len(_micro_compactor.deleted_tools),
        "trigger_threshold": _micro_compactor.cached_config.trigger_threshold,
    }
