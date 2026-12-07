"""Alembic 的运行入口：每次执行 alembic 命令，Alembic 都会先运行这个文件。

这个文件做三件事：
1. 从 .env 读数据库地址（通过 app/config.py），不写进 alembic.ini，密码就不会被提交；
2. 告诉 Alembic 我们的表应该长什么样（Base.metadata，也就是 models.py 里的 9 张表）；
3. 连上数据库，执行迁移。
"""

# logging.config 是标准库里配置日志的模块。fileConfig 按 alembic.ini 里的设置配置日志，
# 以后命令行里看到的 INFO  [alembic.runtime.migration] …… 就是这样打印出来的。
from logging.config import fileConfig

# context：Alembic 的"运行现场"，里面有配置、当前是离线还是在线模式等信息
from alembic import context

# create_engine：创建引擎（W7 学过）；pool：连接池的几种做法
from sqlalchemy import create_engine, pool

# 我们自己的代码：读配置的函数，以及登记了 9 张表的 Base
from app.config import get_settings
from app.db.models import Base

# Alembic 的配置对象，内容来自 alembic.ini
config = context.config

# 按 alembic.ini 里 [loggers] 那几段设置日志
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 生成迁移（autogenerate）时，Alembic 拿它和数据库的现状对比，找出差别
target_metadata = Base.metadata

# 数据库地址：从 .env 的 RDA_DATABASE_URL 读（app/config.py 负责读）
DATABASE_URL = get_settings().database_url


def run_migrations_offline() -> None:
    """离线模式（命令里加 --sql）：不连数据库，只把要执行的 SQL 打印出来。"""
    context.configure(
        url=DATABASE_URL,
        target_metadata=target_metadata,
        # 把参数的值直接写进 SQL 语句里，打印出来的 SQL 才能原样拿去执行
        literal_binds=True,
        # 参数占位符用 :名字 的写法（Alembic 模板自带的设置，照抄即可）
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """在线模式（平时用的就是它）：连上数据库，真正执行迁移。"""
    # NullPool：不留备用连接，用完就断开。迁移是一次性的活，用不着连接池
    engine = create_engine(DATABASE_URL, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        # 整个迁移放在一个事务里：中途出错就全部撤销，不会只建了一半的表
        with context.begin_transaction():
            context.run_migrations()


# Alembic 运行这个文件时从上往下执行：上面只是定义函数，真正开始干活的是下面这几行。
# 命令里带 --sql 就是离线模式，否则是在线模式
if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
