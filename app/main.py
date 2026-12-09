"""业务与认证服务入口：创建 FastAPI 应用、挂载中间件、CORS 与全部 B0~B3 业务路由。

启动命令：uvicorn app.main:app --port 8000
"""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import (
    agent,
    approvals,
    audit,
    candidates,
    connectors,
    documents,
    ingestion,
    jobs,
    me,
)
from app.observability import RequestIdMiddleware

app = FastAPI(
    title="Recruitment Delivery Agent",
    version="1.0.0",
    description="企业级招聘职位交付与候选人证据 Agent（先授权后检索、默认只读、人工审批写入）",
)

# 仅允许本地前端开发地址跨域访问（W40 安全基线）
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "X-Request-Id",
        "X-Trace-Id",
        "X-Document-Title",
    ],
    expose_headers=["X-Request-Id"],
)

# 为每个请求注入 request_id 与 trace_id，响应头返回 X-Request-Id
app.add_middleware(RequestIdMiddleware, service_name="rda-api")

app.include_router(me.router, prefix="/api/v1", tags=["Identity"])
app.include_router(candidates.router, prefix="/api/v1", tags=["Candidates & Consent"])
app.include_router(jobs.router, prefix="/api/v1", tags=["Job Parsing"])
app.include_router(documents.router, prefix="/api/v1", tags=["Permission RAG"])
app.include_router(ingestion.router, prefix="/api/v1", tags=["Async Ingestion"])
app.include_router(connectors.router, prefix="/api/v1", tags=["B1 Connectors"])
app.include_router(agent.router, prefix="/api/v1", tags=["B2 Recruitment Agent"])
app.include_router(approvals.router, prefix="/api/v1", tags=["B3 Controlled Writes"])
app.include_router(audit.router, prefix="/api/v1", tags=["Audit"])


@app.get("/health")
def health() -> dict[str, str]:
    """健康检查：容器编排与监控定时探测。"""
    return {"status": "ok"}
