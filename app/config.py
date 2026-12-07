"""程序的配置：从环境变量和 .env 文件里读取。

数据库密码这类东西不能写进代码（代码会提交到 GitHub），
所以放在 .env 文件里（.gitignore 已经排除了它），程序用到时再读进来。
"""

# functools 是标准库里放"函数工具"的模块。lru_cache 能记住函数第一次的返回值，
# 之后再调用就直接给出记住的结果，不再重新计算。
from functools import lru_cache

# pydantic_settings 是第三方库 pydantic-settings，版本固定在 requirements.txt 里。
# BaseSettings       和 pydantic 的 BaseModel 很像，区别是字段的值会自动从环境变量和 .env 里找
# SettingsConfigDict 给 BaseSettings 写设置用的字典类型（前缀、.env 文件名等）
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """全部配置项。字段名加上前缀 RDA_ 并转成大写，就是要找的变量名。"""

    model_config = SettingsConfigDict(
        # 只认 RDA_ 开头的变量：database_url 对应 RDA_DATABASE_URL
        env_prefix="RDA_",
        # 也读 .env 文件：在哪个文件夹运行命令，就读那里的 .env（我们总在项目根目录运行）。
        # 环境变量和 .env 里都有同一项时，环境变量优先
        env_file=".env",
        # .env 里还有 POSTGRES_USER 这些给 docker compose 用的变量，不认识的直接忽略
        extra="ignore",
    )

    # 数据库地址，格式：postgresql+psycopg://用户名:密码@主机:端口/数据库名
    database_url: str


@lru_cache
def get_settings() -> Settings:
    """读一次配置，之后一直用同一份。没配 RDA_DATABASE_URL 时，这里会报错说缺了哪一项。"""
    return Settings()
