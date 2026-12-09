"""模型网关配置：唯一读取厂商 API Key（阿里云百炼 DashScope、DeepSeek）的模块。

业务服务、检索服务和 Agent 服务都不读取这些密钥，统一通过内部令牌调用本网关。
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class GatewaySettings(BaseSettings):
    """模型网关环境变量配置（所有密钥仅存于本机 .env 或部署密钥管理服务）。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
    )

    # 内部服务间认证令牌（业务/检索/Agent 服务调用网关必须携带）
    mgw_internal_token: str = "dev-internal-service-token"

    # 是否启用本地确定性模拟模式（CI、单元测试、无外部密钥演示时自动启用）
    mgw_mock_mode: bool = True

    # 主模型厂商：阿里云百炼（对话 + Embedding + Rerank，OpenAI 兼容协议）
    dashscope_api_key: str = ""
    dashscope_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    dashscope_chat_model: str = "qwen-plus"
    dashscope_embedding_model: str = "text-embedding-v3"

    # 备用模型厂商：DeepSeek（仅对话，OpenAI 兼容协议）
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com/v1"
    deepseek_chat_model: str = "deepseek-chat"

    # 超时、重试与每租户每日预算上限（美元）
    mgw_timeout_seconds: float = 15.0
    mgw_max_retries: int = 2
    mgw_backoff_base_seconds: float = 0.05
    mgw_daily_budget_usd: float = 5.0


@lru_cache
def get_gateway_settings() -> GatewaySettings:
    """读取并缓存网关配置。"""
    return GatewaySettings()
