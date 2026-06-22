#!/usr/bin/env python3
"""
多模型管理器 - 自动切换和错误恢复
支持多个 API 提供商和模型的自动切换
"""

import os
import time
from typing import List, Dict, Optional
from anthropic import Anthropic


class ModelManager:
    """
    多模型管理器
    - 支持多个模型配置
    - 自动切换失败的模型
    - 速率限制智能等待
    - 错误恢复机制
    """

    def __init__(self, models_config: List[Dict]):
        """
        初始化模型管理器

        models_config 格式:
        [
            {
                "name": "claude-sonnet",
                "model_id": "claude-3-5-sonnet-20241022",
                "api_key": "sk-ant-...",
                "base_url": None,  # 可选
                "priority": 1,  # 优先级，数字越小越优先
                "max_tokens": 3500,
                "timeout": 90.0
            },
            {
                "name": "claude-haiku",
                "model_id": "claude-3-5-haiku-20241022",
                "api_key": "sk-ant-...",
                "base_url": None,
                "priority": 2,
                "max_tokens": 3000,
                "timeout": 90.0
            }
        ]
        """
        self.models = sorted(models_config, key=lambda x: x.get("priority", 999))
        self.current_index = 0
        self.clients = {}
        self.error_counts = {}  # 记录每个模型的错误次数
        self.last_error_time = {}  # 记录最后一次错误时间
        self.base_cooldown_time = 5  # 基础冷却时间（秒）
        self.max_cooldown_time = 120  # 最大冷却时间（秒）
        self.success_counts = {}  # 记录成功次数，用于错误计数衰减

        # 初始化所有客户端
        for model in self.models:
            name = model["name"]
            self.clients[name] = Anthropic(
                api_key=model.get("api_key", os.getenv("ANTHROPIC_API_KEY")),
                base_url=model.get("base_url"),
                timeout=model.get("timeout", 120.0)
            )
            self.error_counts[name] = 0
            self.last_error_time[name] = 0
            self.success_counts[name] = 0

    def get_current_model(self) -> Dict:
        """获取当前模型配置"""
        return self.models[self.current_index]

    def get_current_client(self) -> Anthropic:
        """获取当前客户端"""
        model = self.get_current_model()
        return self.clients[model["name"]]

    def switch_to_next_model(self) -> bool:
        """
        切换到下一个可用模型
        返回 True 如果成功切换，False 如果没有可用模型
        """
        original_index = self.current_index
        attempts = 0

        while attempts < len(self.models):
            self.current_index = (self.current_index + 1) % len(self.models)
            attempts += 1

            model = self.get_current_model()
            name = model["name"]

            # 计算动态冷却时间（指数退避）
            cooldown = min(
                self.base_cooldown_time * (2 ** self.error_counts[name]),
                self.max_cooldown_time
            )

            # 检查是否在冷却期
            if time.time() - self.last_error_time[name] < cooldown:
                print(f"[ModelManager] {name} is in cooldown ({cooldown}s), trying next...")
                continue

            # 检查错误次数
            if self.error_counts[name] >= 5:
                print(f"[ModelManager] {name} has too many errors, trying next...")
                continue

            print(f"[ModelManager] Switched to model: {name} ({model['model_id']})")
            return True

        # 所有模型都不可用
        self.current_index = original_index
        print(f"[ModelManager] No available models, staying with {self.get_current_model()['name']}")
        return False

    def handle_error(self, error: Exception) -> tuple[bool, int]:
        """
        处理错误并决定是否切换模型

        返回: (should_switch, wait_time)
        - should_switch: 是否应该切换模型
        - wait_time: 建议等待时间（秒）
        """
        import traceback

        error_msg = str(error)
        model = self.get_current_model()
        name = model["name"]

        # 记录错误
        self.error_counts[name] += 1
        self.last_error_time[name] = time.time()

        # 输出完整错误信息
        print(f"\n{'='*80}")
        print(f"[ModelManager] ERROR with model: {name} ({model['model_id']})")
        print(f"{'='*80}")
        print(f"Error Type: {type(error).__name__}")
        print(f"Error Message: {error_msg}")

        # 如果有 response 属性（HTTP 错误），输出更多信息
        if hasattr(error, 'response'):
            response = error.response
            print(f"HTTP Status: {getattr(response, 'status_code', 'N/A')}")
            print(f"Response Headers: {getattr(response, 'headers', {})}")
            try:
                print(f"Response Body: {response.text[:1000]}")
            except:
                pass

        # 输出完整堆栈跟踪
        print(f"\nFull Traceback:")
        print(traceback.format_exc())
        print(f"{'='*80}\n")

        # JSON 解析错误（空响应或非 JSON 响应）
        if "Expecting value" in error_msg or "JSONDecodeError" in error_msg:
            print(f"[ModelManager] → Diagnosis: JSON parsing error - likely empty or invalid response")
            return True, 5  # 切换模型，短暂等待

        # 速率限制错误 (429)
        elif "rate_limit" in error_msg.lower() or "429" in error_msg:
            print(f"[ModelManager] → Diagnosis: Rate limit reached")
            return True, 60  # 切换模型，等待 60 秒

        # 超时错误
        elif "timeout" in error_msg.lower() or "timed out" in error_msg.lower():
            print(f"[ModelManager] → Diagnosis: Timeout error")
            return True, 10  # 切换模型，避免长请求一直卡在同一个提供商

        # 认证错误
        elif "authentication" in error_msg.lower() or "401" in error_msg:
            print(f"[ModelManager] → Diagnosis: Authentication error")
            return True, 0  # 立即切换

        # 服务不可用 (503)
        elif "503" in error_msg or "service unavailable" in error_msg.lower():
            print(f"[ModelManager] → Diagnosis: Service unavailable")
            return True, 30  # 切换模型，等待 30 秒

        # 连接错误
        elif "connection" in error_msg.lower() or "ConnectionError" in error_msg:
            print(f"[ModelManager] → Diagnosis: Connection error")
            return True, 10  # 切换模型，等待 10 秒

        # 其他错误
        else:
            print(f"[ModelManager] → Diagnosis: Unknown error type")
            return False, 5  # 不切换，等待 5 秒

    def reset_error_count(self, model_name: Optional[str] = None):
        """重置错误计数（成功调用后衰减）"""
        if model_name:
            # 成功调用后，错误计数衰减而不是完全重置
            self.success_counts[model_name] += 1
            if self.error_counts[model_name] > 0:
                self.error_counts[model_name] = max(0, self.error_counts[model_name] - 1)
            # 每 5 次成功调用，额外衰减一次
            if self.success_counts[model_name] % 5 == 0:
                self.error_counts[model_name] = max(0, self.error_counts[model_name] - 1)
        else:
            # 重置所有
            for name in self.error_counts:
                self.error_counts[name] = 0
                self.last_error_time[name] = 0
                self.success_counts[name] = 0

    def create_message(self, **kwargs):
        """
        创建消息，带自动重试和模型切换

        参数与 client.messages.create() 相同
        """
        max_retries = len(self.models) * 3  # 每个模型最多尝试 3 次
        retry_count = 0

        while retry_count < max_retries:
            try:
                model = self.get_current_model()
                client = self.get_current_client()

                # 使用当前模型的配置
                kwargs["model"] = model["model_id"]

                # max_tokens 优先级：调用时传入 > 模型配置 > 默认值
                if "max_tokens" not in kwargs:
                    kwargs["max_tokens"] = model.get("max_tokens", 4096)
                else:
                    # 如果调用时指定了 max_tokens，但模型有更严格的限制，取较小值
                    model_max = model.get("max_tokens")
                    if model_max and kwargs["max_tokens"] > model_max:
                        print(f"[ModelManager] Reducing max_tokens from {kwargs['max_tokens']} to {model_max} for {model['name']}")
                        kwargs["max_tokens"] = model_max

                print(f"[ModelManager] Using {model['name']} ({model['model_id']})")
                print(f"[ModelManager] Request params: max_tokens={kwargs.get('max_tokens')}, timeout={model.get('timeout')}s")
                print(f"[ModelManager] ⏳ Waiting for response (this may take up to {model.get('timeout')}s)...")

                # 调用 API
                import time
                start_time = time.time()
                response = client.messages.create(**kwargs)
                elapsed = time.time() - start_time

                # 验证响应
                if not response:
                    raise ValueError("Empty response from API")

                if not hasattr(response, 'content') or not response.content:
                    raise ValueError("Response has no content")

                # 输出成功信息
                print(f"[ModelManager] ✓ Success in {elapsed:.1f}s: stop_reason={response.stop_reason}, "
                      f"usage={getattr(response, 'usage', 'N/A')}")

                # 成功后衰减错误计数
                self.reset_error_count(model["name"])

                return response

            except ValueError as e:
                # 响应验证错误
                retry_count += 1
                print(f"\n[ModelManager] ✗ Response validation error: {e}")
                print(f"[ModelManager] Retry {retry_count}/{max_retries}\n")
                should_switch, wait_time = True, 5

                if should_switch:
                    self.switch_to_next_model()
                time.sleep(wait_time)

            except Exception as e:
                retry_count += 1

                # 处理错误（会输出完整错误信息）
                should_switch, wait_time = self.handle_error(e)

                print(f"[ModelManager] Retry {retry_count}/{max_retries}")

                # 如果应该切换模型
                if should_switch:
                    switched = self.switch_to_next_model()
                    if not switched:
                        # 没有可用模型，等待后重试当前模型
                        print(f"[ModelManager] No available models, waiting {wait_time}s...")
                        time.sleep(wait_time)
                else:
                    # 不切换，等待后重试
                    print(f"[ModelManager] Retrying with same model after {wait_time}s...")
                    time.sleep(wait_time)

                # 最后一次重试
                if retry_count >= max_retries:
                    print(f"\n[ModelManager] ✗✗✗ FATAL: Max retries ({max_retries}) reached, giving up ✗✗✗\n")
                    raise

        raise Exception("Failed to create message after all retries")

    def get_status(self) -> Dict:
        """获取管理器状态"""
        return {
            "current_model": self.get_current_model()["name"],
            "models": [
                {
                    "name": m["name"],
                    "model_id": m["model_id"],
                    "error_count": self.error_counts[m["name"]],
                    "last_error": self.last_error_time[m["name"]],
                    "available": (
                        self.error_counts[m["name"]] < 3 and
                        time.time() - self.last_error_time[m["name"]] >= self.cooldown_time
                    )
                }
                for m in self.models
            ]
        }


# 从环境变量加载模型配置
def load_models_from_env() -> List[Dict]:
    """
    从环境变量加载模型配置

    支持的环境变量:
    - MODEL_ID: 主模型 ID
    - MODEL_ID_BACKUP: 备用模型 ID
    - MODEL_ID_BACKUP2: 第二备用模型 ID
    - ANTHROPIC_API_KEY: 主 API Key
    - ANTHROPIC_API_KEY_BACKUP: 备用 API Key
    - ANTHROPIC_BASE_URL: 可选的 base URL
    """
    models = []

    # 主模型
    if os.getenv("MODEL_ID"):
        models.append({
            "name": "primary",
            "model_id": os.getenv("MODEL_ID"),
            "api_key": os.getenv("ANTHROPIC_API_KEY"),
            "base_url": os.getenv("ANTHROPIC_BASE_URL"),
            "priority": 1,
            "max_tokens": 8192,  # 提高到 8192，支持大多数模型
            "timeout": 180.0  # 增加到 3 分钟，处理复杂任务
        })

    # 备用模型 1
    if os.getenv("MODEL_ID_BACKUP"):
        # DeepSeek 的实际限制是 8192，但为了避免边界问题，设置为 8000
        backup_max_tokens = 8000
        if "deepseek" in os.getenv("MODEL_ID_BACKUP", "").lower():
            backup_max_tokens = 8000  # DeepSeek 实际支持 8192，保守设置 8000

        models.append({
            "name": "backup1",
            "model_id": os.getenv("MODEL_ID_BACKUP"),
            "api_key": os.getenv("ANTHROPIC_API_KEY_BACKUP"),
            "base_url": os.getenv("ANTHROPIC_BASE_URL_BACKUP"),
            "priority": 2,
            "max_tokens": backup_max_tokens,
            "timeout": 180.0  # 增加到 3 分钟，避免频繁超时
        })

    # 备用模型 2
    if os.getenv("MODEL_ID_BACKUP2"):
        models.append({
            "name": "backup2",
            "model_id": os.getenv("MODEL_ID_BACKUP2"),
            "api_key": os.getenv("ANTHROPIC_API_KEY_BACKUP2"),
            "base_url": os.getenv("ANTHROPIC_BASE_URL_BACKUP2"),
            "priority": 3,
            "max_tokens": 4096,  # 保守设置，适配更多模型
            "timeout": 90.0
        })

    return models


# 示例使用
if __name__ == "__main__":
    models_config = [
        {
            "name": "claude-sonnet",
            "model_id": "claude-3-5-sonnet-20241022",
            "api_key": os.getenv("ANTHROPIC_API_KEY"),
            "priority": 1,
            "max_tokens": 3500,
            "timeout": 90.0
        },
        {
            "name": "claude-haiku",
            "model_id": "claude-3-5-haiku-20241022",
            "api_key": os.getenv("ANTHROPIC_API_KEY"),
            "priority": 2,
            "max_tokens": 2500,
            "timeout": 60.0
        }
    ]

    manager = ModelManager(models_config)

    # 测试调用
    try:
        response = manager.create_message(
            system="You are a helpful assistant.",
            messages=[{"role": "user", "content": "Hello!"}]
        )
        print(f"Response: {response.content[0].text}")
    except Exception as e:
        print(f"Error: {e}")

    # 查看状态
    print("\nManager Status:")
    print(manager.get_status())
