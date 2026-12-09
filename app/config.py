"""程序的配置：从环境变量和 .env 文件里读取。

数据库密码、模型厂商 API Key 等敏感配置不能写进代码，
统一放在本机 .env 或部署环境变量里，程序运行时读取。
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """业务与认证服务配置。字段名加上前缀 RDA_ 并转成大写即为环境变量名。"""

    model_config = SettingsConfigDict(
        env_prefix="RDA_",
        env_file=".env",
        extra="ignore",
    )

    # 数据库地址，格式：postgresql+psycopg://用户名:密码@主机:端口/数据库名
    database_url: str

    # 策略版本：写入审计事件与审批单，便于追踪每次决策依据的规则版本
    policy_version: str = "policy-v1.0.0"

    # 私有资料存储目录：存放导入的原始 TXT 文档，不直接对外暴露
    storage_dir: str = "data/private_storage"

    # 内部微服务地址与服务间认证令牌（本地测试可直接调用进程内实现，容器部署走 HTTP）
    model_gateway_url: str = "http://127.0.0.1:8001"
    retrieval_service_url: str = "http://127.0.0.1:8002"
    mcp_service_url: str = "http://127.0.0.1:8003"
    agent_service_url: str = "http://127.0.0.1:8004"
    internal_service_token: str = "dev-internal-service-token"

    # B1 JWT / OIDC 认证配置（留空时不启用 HS256 本地验证，支持 Keycloak OIDC 扩展）
    jwt_secret: str = ""
    jwt_issuer: str = "https://idp.rda.local/realms/rda"
    jwt_audience: str = "rda-api"
    jwt_algorithms: str = "HS256"

    # CORS 允许来源（逗号分隔），仅允许本地前端开发地址
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # 异步导入任务与可观测性配置
    redis_url: str = ""
    langfuse_enabled: bool = False
    langfuse_host: str = ""


@lru_cache
def get_settings() -> Settings:
    """读一次配置，之后一直用同一份。没配 RDA_DATABASE_URL 时会报错提示。"""
    return Settings()
