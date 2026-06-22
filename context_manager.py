"""
context_manager.py - 上下文管理器
管理多层次的上下文阈值和熔断机制
"""

from typing import Dict, Optional


def estimate_tokens(messages: list) -> int:
    """
    估算消息列表的 token 数量

    Args:
        messages: 消息列表

    Returns:
        估算的 token 数
    """
    import json

    # 将消息转换为 JSON 字符串
    try:
        json_str = json.dumps(messages, ensure_ascii=False)
        # 粗略估算：4 字符 ≈ 1 token
        return len(json_str) // 4
    except Exception:
        # 如果序列化失败，使用更简单的估算
        total = 0
        for msg in messages:
            if isinstance(msg, dict):
                content = msg.get("content", "")
                if isinstance(content, str):
                    total += len(content) // 4
                elif isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict):
                            text = block.get("text", "") or block.get("content", "")
                            if isinstance(text, str):
                                total += len(text) // 4
        return total


class ContextManager:
    """
    上下文管理器 - 多层次阈值和熔断机制

    Layer 1: Micro-compact (细粒度压缩)
    Layer 2: 阈值检查 (warning/error/auto/blocking)
    Layer 3: 完整压缩 (LLM 总结 + 熔断保护)
    """

    def __init__(
        self,
        model: str,
        context_window: int = 200_000,
        warning_threshold: float = 0.6,
        error_threshold: float = 0.75,
        auto_compact_threshold: float = 0.8,
        blocking_threshold: float = 0.9
    ):
        """
        初始化上下文管理器

        Args:
            model: 模型名称
            context_window: 上下文窗口大小
            warning_threshold: 警告阈值（60%）
            error_threshold: 错误阈值（75%）
            auto_compact_threshold: 自动压缩阈值（80%）
            blocking_threshold: 阻塞阈值（90%）
        """
        self.model = model
        self.context_window = context_window
        self.warning_threshold = warning_threshold
        self.error_threshold = error_threshold
        self.auto_compact_threshold = auto_compact_threshold
        self.blocking_threshold = blocking_threshold

        # 熔断保护
        self.compress_failures = 0
        self.max_compress_failures = 3
        self.circuit_open = False

    def calculate_state(self, token_count: int) -> Dict:
        """
        计算当前上下文状态

        Args:
            token_count: 当前 token 数量

        Returns:
            状态字典
        """
        usage_ratio = token_count / self.context_window
        percent_left = int((1 - usage_ratio) * 100)

        return {
            "token_count": token_count,
            "context_window": self.context_window,
            "usage_ratio": usage_ratio,
            "percent_left": percent_left,
            "is_above_warning": usage_ratio >= self.warning_threshold,
            "is_above_error": usage_ratio >= self.error_threshold,
            "is_above_auto": usage_ratio >= self.auto_compact_threshold,
            "is_blocking": usage_ratio >= self.blocking_threshold,
            "circuit_open": self.circuit_open,
        }

    def should_autocompact(self, token_count: int) -> bool:
        """
        判断是否应该触发自动压缩

        Args:
            token_count: 当前 token 数量

        Returns:
            是否应该压缩
        """
        if self.circuit_open:
            return False

        usage_ratio = token_count / self.context_window
        return usage_ratio >= self.auto_compact_threshold

    def on_compress_success(self, tokens_saved: int):
        """
        压缩成功回调

        Args:
            tokens_saved: 节省的 token 数
        """
        self.compress_failures = 0
        if self.circuit_open:
            print("[ContextManager] Circuit breaker closed - compression working again")
            self.circuit_open = False

    def on_compress_failure(self):
        """压缩失败回调"""
        self.compress_failures += 1

        if self.compress_failures >= self.max_compress_failures:
            self.circuit_open = True
            print(f"[ContextManager] ⚠️  Circuit breaker OPEN - {self.compress_failures} consecutive failures")
            print("[ContextManager] Auto-compression disabled to prevent infinite loops")

    def reset_circuit(self):
        """重置熔断器"""
        self.compress_failures = 0
        self.circuit_open = False
        print("[ContextManager] Circuit breaker manually reset")
