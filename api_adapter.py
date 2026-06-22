"""
api_adapter.py - 统一 API 适配器
支持 Anthropic 和 OpenAI 格式的 API
"""

import os
import time
from typing import List, Dict, Any, Optional
from anthropic import Anthropic
from anthropic.types import Message


class APIAdapter:
    """统一的 API 适配器"""

    def __init__(
        self,
        api_type: str,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        timeout: float = 120.0
    ):
        """
        初始化 API 适配器

        Args:
            api_type: "anthropic" 或 "openai"
            base_url: API 基础 URL
            api_key: API 密钥
            model: 模型 ID
            timeout: 超时时间（秒）
        """
        self.api_type = api_type.lower()
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

        # 初始化客户端
        if self.api_type == "anthropic":
            self.client = Anthropic(
                base_url=base_url,
                api_key=api_key,
                timeout=timeout
            )
        elif self.api_type == "openai":
            try:
                from openai import OpenAI
                self.client = OpenAI(
                    base_url=base_url,
                    api_key=api_key,
                    timeout=timeout
                )
            except ImportError:
                raise ImportError(
                    "OpenAI package not installed. "
                    "Install with: pip install openai"
                )
        else:
            raise ValueError(f"Unsupported API type: {api_type}")

    def create_message(
        self,
        messages: List[Dict],
        system: Optional[str] = None,
        tools: Optional[List[Dict]] = None,
        max_tokens: int = 8000,
        temperature: float = 1.0,
        max_retries: int = 3,
        **kwargs
    ) -> Any:
        """
        统一的消息创建接口（带重试机制）

        Args:
            messages: 消息列表
            system: 系统提示（Anthropic 格式）
            tools: 工具列表
            max_tokens: 最大 token 数
            temperature: 温度参数
            max_retries: 最大重试次数（默认 3 次）
            **kwargs: 其他参数

        Returns:
            响应对象（格式取决于 API 类型）
        """
        last_error = None

        for attempt in range(max_retries):
            try:
                if self.api_type == "anthropic":
                    return self._create_anthropic_message(
                        messages, system, tools, max_tokens, temperature, **kwargs
                    )
                elif self.api_type == "openai":
                    return self._create_openai_message(
                        messages, system, tools, max_tokens, temperature, **kwargs
                    )
            except Exception as e:
                last_error = e
                error_str = str(e)

                # 检查是否是可重试的错误
                is_retryable = (
                    "500" in error_str or  # Internal Server Error
                    "502" in error_str or  # Bad Gateway
                    "503" in error_str or  # Service Unavailable
                    "504" in error_str or  # Gateway Timeout
                    "429" in error_str or  # Rate Limit
                    "timeout" in error_str.lower() or
                    "connection" in error_str.lower()
                )

                print(f"[API] Attempt {attempt + 1}/{max_retries} failed: {error_str[:100]}")
                print(f"[API] Is retryable: {is_retryable}")

                if not is_retryable or attempt == max_retries - 1:
                    # 不可重试的错误或最后一次尝试，直接抛出
                    print(f"[API] Not retrying (retryable={is_retryable}, last_attempt={attempt == max_retries - 1})")
                    raise

                # 计算退避时间
                wait_time = (2 ** attempt) * 1  # 1s, 2s, 4s
                print(f"[API] Retrying in {wait_time}s...")
                time.sleep(wait_time)

        # 如果所有重试都失败了
        raise last_error

    def _create_anthropic_message(
        self,
        messages: List[Dict],
        system: Optional[str] = None,
        tools: Optional[List[Dict]] = None,
        max_tokens: int = 8000,
        temperature: float = 1.0,
        **kwargs
    ) -> Message:
        """创建 Anthropic 格式的消息"""
        params = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }

        if system:
            params["system"] = system

        if tools:
            params["tools"] = tools

        # 添加其他参数
        params.update(kwargs)

        return self.client.messages.create(**params)

    def _create_openai_message(
        self,
        messages: List[Dict],
        system: Optional[str] = None,
        tools: Optional[List[Dict]] = None,
        max_tokens: int = 8000,
        temperature: float = 1.0,
        **kwargs
    ) -> Any:
        """创建 OpenAI 格式的消息"""
        # 转换消息格式
        openai_messages = []

        # 添加系统消息
        if system:
            openai_messages.append({"role": "system", "content": system})

        # 转换消息
        for msg in messages:
            openai_messages.append(self._convert_message_to_openai(msg))

        params = {
            "model": self.model,
            "messages": openai_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }

        # 转换工具
        if tools:
            params["tools"] = self._convert_tools_to_openai(tools)

        # 添加其他参数
        params.update(kwargs)

        response = self.client.chat.completions.create(**params)

        # 转换响应为 Anthropic 格式
        return self._convert_openai_response(response)

    def _convert_message_to_openai(self, msg: Dict) -> Dict:
        """将 Anthropic 消息转换为 OpenAI 格式"""
        # 简化版本 - 只处理基本情况
        return {
            "role": msg["role"],
            "content": str(msg.get("content", ""))
        }

    def _convert_tools_to_openai(self, tools: List[Dict]) -> List[Dict]:
        """将 Anthropic 工具转换为 OpenAI 格式"""
        openai_tools = []
        for tool in tools:
            openai_tools.append({
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema", {})
                }
            })
        return openai_tools

    def _convert_openai_response(self, response: Any) -> Any:
        """将 OpenAI 响应转换为 Anthropic 格式"""
        # 简化版本 - 创建一个类似 Anthropic 响应的对象
        class AnthropicLikeResponse:
            def __init__(self, openai_response):
                self.id = openai_response.id
                self.model = openai_response.model
                self.stop_reason = self._convert_finish_reason(openai_response.choices[0].finish_reason)

                # 转换内容
                message = openai_response.choices[0].message
                self.content = []

                if message.content:
                    self.content.append({
                        "type": "text",
                        "text": message.content
                    })

                # 处理工具调用
                if hasattr(message, 'tool_calls') and message.tool_calls:
                    for tool_call in message.tool_calls:
                        self.content.append({
                            "type": "tool_use",
                            "id": tool_call.id,
                            "name": tool_call.function.name,
                            "input": eval(tool_call.function.arguments)
                        })

            def _convert_finish_reason(self, reason: str) -> str:
                mapping = {
                    "stop": "end_turn",
                    "tool_calls": "tool_use",
                    "length": "max_tokens"
                }
                return mapping.get(reason, reason)

        return AnthropicLikeResponse(response)


def create_api_adapter_from_env() -> APIAdapter:
    """从环境变量创建 API 适配器"""
    api_type = os.getenv("API_TYPE", "anthropic").lower()
    base_url = os.getenv("ANTHROPIC_BASE_URL") or os.getenv("OPENAI_BASE_URL")
    api_key = os.getenv("ANTHROPIC_API_KEY") or os.getenv("OPENAI_API_KEY")
    model = os.getenv("MODEL_ID")
    timeout = float(os.getenv("API_TIMEOUT", "120.0"))

    return APIAdapter(
        api_type=api_type,
        base_url=base_url,
        api_key=api_key,
        model=model,
        timeout=timeout
    )
