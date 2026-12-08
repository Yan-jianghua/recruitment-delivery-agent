"""数据库会话：程序和数据库打交道的入口。

- 引擎（Engine）：整个程序只有一个。它管着一个连接池，池子里是和数据库连好的连接。
- 会话（Session）：每个请求一个。查数据、改数据都在会话里做，
  用完就关掉，关的时候把借来的连接还回连接池。
"""

# 标准库 collections.abc 的 Iterator：给"用 yield 交出值的函数"标注返回类型。
# tests/conftest.py 里的 client fixture 也是这样标注的。
from collections.abc import Iterator

# 标准库 functools 的 lru_cache：记住函数第一次的返回值，之后直接给出（app/config.py 用过）。
from functools import lru_cache

# sqlalchemy 是第三方库（W7 安装的）。
# Engine         引擎的类型，这里只用来写类型标注
# create_engine  创建引擎的函数（W7 在控制台里用过）
from sqlalchemy import Engine, create_engine

# Session：会话。在会话里查数据、改数据，最后提交（commit）或撤销（rollback）。
from sqlalchemy.orm import Session

# 我们自己的代码：读配置的函数，数据库地址就在配置里。
from app.config import get_settings


@lru_cache
def get_engine() -> Engine:
    """返回整个程序共用的引擎。第一次调用时才创建，之后一直返回同一个。

    为什么不在文件顶上直接写 engine = create_engine(...)？
    那样只要有代码 import 这个文件，就会马上去读 .env。
    CI 里没有 .env，测试也用不到数据库，一 import 就会报错。
    """
    return create_engine(get_settings().database_url)


def get_session() -> Iterator[Session]:
    """依赖：每个请求一个会话，请求处理完后自动关闭。

    FastAPI 先运行到 yield，把会话交给接口用；
    接口函数返回以后，FastAPI 再回来执行 yield 后面的部分，
    在这里就是离开 with 块：会话关闭，连接还回连接池。
    """
    # with ... as session：离开 with 块时自动调用 session.close()，
    # 中途出错也一样会关，借来的连接一定会还回去。
    with Session(get_engine()) as session:
        # yield：把会话"借"出去，函数停在这里，等请求处理完再接着往下走。
        yield session
