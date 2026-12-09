"""多个测试文件共用的 fixture。

包含两套夹具：
1. client：轻量内存仓库夹具（延续 W1~W8 快速接口测试）；
2. db_session / db_client：真实关系型数据库夹具（W9）：
   - 环境变量 RDA_TEST_DATABASE_URL 存在时，连接真实 PostgreSQL（如 CI 或本地 Docker）；
   - 未设置时，使用带外键约束的隔离 SQLite 事务数据库，零外部依赖也可完整运行；
   - 每个测试在独立事务/回滚边界内运行，连续跑两次结果完全一致，测试互不影响。
"""

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session

from app.auth import get_token_table
from app.db.models import Base
from app.db.repository import SqlRepository
from app.db.seed import seed
from app.db.session import get_session
from app.domain.models import Principal, Role
from app.main import app
from app.repository import DEMO_REPOSITORY, get_repository

# 测试专用的假用户和假令牌表（仅用于测试，不含真实密钥）
EMPLOYEE_A = Principal(
    user_id="user-a",
    tenant_id="tenant-1",
    role=Role.RECRUITER,
    project_ids=frozenset(["project-1"]),
)
EMPLOYEE_B = Principal(
    user_id="user-b",
    tenant_id="tenant-1",
    role=Role.RECRUITER,
    project_ids=frozenset(["project-2"]),
)
ADMIN = Principal(
    user_id="admin-1",
    tenant_id="tenant-1",
    role=Role.PROJECT_ADMIN,
    project_ids=frozenset(["project-1"]),
)
TENANT2_USER = Principal(
    user_id="user-a",
    tenant_id="tenant-2",
    role=Role.RECRUITER,
    project_ids=frozenset(["project-9"]),
)
TEST_TOKEN_TABLE = {
    "test-token-a": EMPLOYEE_A,
    "test-token-b": EMPLOYEE_B,
    "test-token-admin": ADMIN,
    "test-token-tenant2": TENANT2_USER,
}


def _enable_sqlite_foreign_keys(dbapi_connection: Any, _connection_record: Any) -> None:
    """在 SQLite 上强制开启外键约束，使测试与 PostgreSQL 的外键检查行为一致。"""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


@pytest.fixture
def client() -> Iterator[TestClient]:
    """轻量内存仓库测试客户端（保留 W1~W8 的全部既有测试行为）。"""
    DEMO_REPOSITORY.audit_events.clear()
    app.dependency_overrides[get_token_table] = lambda: TEST_TOKEN_TABLE
    app.dependency_overrides[get_repository] = lambda: DEMO_REPOSITORY
    yield TestClient(app)
    app.dependency_overrides.pop(get_token_table, None)
    app.dependency_overrides.pop(get_repository, None)


@pytest.fixture
def db_engine(tmp_path: Path) -> Iterator[Engine]:
    """创建隔离测试引擎：优先使用 RDA_TEST_DATABASE_URL（PostgreSQL），否则用隔离 SQLite。"""
    test_db_url = os.environ.get("RDA_TEST_DATABASE_URL")
    if test_db_url:
        engine = create_engine(test_db_url)
    else:
        db_file = tmp_path / "test_rda.db"
        engine = create_engine(f"sqlite:///{db_file}")
        event.listen(engine, "connect", _enable_sqlite_foreign_keys)
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def db_session(db_engine: Engine) -> Iterator[Session]:
    """每个测试独立开启外层事务，写入演示数据，测试结束后自动回滚，保证测试隔离。"""
    connection = db_engine.connect()
    transaction = connection.begin()
    # join_transaction_mode="create_savepoint" 让业务代码里的 session.commit()
    # 只提交到保存点，最终仍会被外层 transaction.rollback() 彻底撤销。
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    seed(session)
    session.flush()
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()


@pytest.fixture
def db_client(db_session: Session) -> Iterator[TestClient]:
    """绑定真实数据库会话的 TestClient，供 W9+ 集成与安全测试使用。"""

    def _override_session() -> Iterator[Session]:
        yield db_session

    def _override_repo() -> SqlRepository:
        return SqlRepository(db_session)

    app.dependency_overrides[get_token_table] = lambda: TEST_TOKEN_TABLE
    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[get_repository] = _override_repo
    yield TestClient(app)
    app.dependency_overrides.pop(get_token_table, None)
    app.dependency_overrides.pop(get_session, None)
    app.dependency_overrides.pop(get_repository, None)
