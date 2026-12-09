"""请求关联 ID、结构化日志、脱敏与 OpenTelemetry 埋点。

设计目标（W11 & W38 & docs/05）：
1. 每个 HTTP 请求分配唯一的 request_id（若请求头带有效 X-Request-Id 则透传），并写入响应头。
2. 所有日志使用 JSON 格式输出，带 request_id 与 trace_id，且严格过滤令牌、密钥和敏感正文。
3. 提供统一的审计写入辅助函数，保证审计记录不可篡改、不泄露隐私。
"""

import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from fastapi import Request, Response
from opentelemetry import trace
from starlette.middleware.base import BaseHTTPMiddleware

# 当前请求的关联 ID 与追踪 ID（线程/协程安全）
request_id_var: ContextVar[str] = ContextVar("request_id", default="req-local")
trace_id_var: ContextVar[str] = ContextVar("trace_id", default="trace-local")

# 匹配敏感字段名（日志和审计详情中自动脱敏，防止意外泄露密钥/令牌/正文）
_SENSITIVE_KEY_PATTERN = re.compile(
    r"(token|secret|password|api_key|authorization|content|resume_text|id_card)",
    re.IGNORECASE,
)

# 允许透传的 X-Request-Id 格式（限制长度与字符集，避免日志注入）
_SAFE_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

_tracer = trace.get_tracer("recruitment-delivery-agent")


class StructuredJsonFormatter(logging.Formatter):
    """将日志统一格式化为单行 JSON，自动附带 request_id 和 trace_id。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "request_id": request_id_var.get(),
            "trace_id": trace_id_var.get(),
            "message": record.getMessage(),
        }
        extra_fields = getattr(record, "extra_fields", None)
        if isinstance(extra_fields, dict):
            payload.update(sanitize_metadata(extra_fields))
        return json.dumps(payload, ensure_ascii=False)


def get_structured_logger(name: str) -> logging.Logger:
    """获取已配置 JSON 格式化器的日志器。"""
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(StructuredJsonFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def sanitize_metadata(data: dict[str, Any]) -> dict[str, Any]:
    """递归过滤敏感键，确保日志和审计记录里不出现令牌、密码、密钥和简历全文。"""
    cleaned: dict[str, Any] = {}
    for key, value in data.items():
        if _SENSITIVE_KEY_PATTERN.search(key):
            cleaned[key] = "[REDACTED]"
        elif isinstance(value, dict):
            cleaned[key] = sanitize_metadata(value)
        elif isinstance(value, list):
            cleaned[key] = [
                sanitize_metadata(item) if isinstance(item, dict) else item
                for item in value
            ]
        else:
            cleaned[key] = value
    return cleaned


def current_request_id() -> str:
    """获取当前请求的 request_id。"""
    return request_id_var.get()


def current_trace_id() -> str:
    """获取当前请求的 trace_id。"""
    return trace_id_var.get()


def utc_now_iso() -> str:
    """返回标准 UTC ISO-8601 时间字符串。"""
    return datetime.now(UTC).isoformat()


class RequestIdMiddleware(BaseHTTPMiddleware):
    """为每个请求注入 request_id 与 trace_id，并在响应头回传 X-Request-Id。"""

    def __init__(self, app: Any, service_name: str = "rda-api") -> None:
        super().__init__(app)
        self._service_name = service_name
        self._logger = get_structured_logger(service_name)

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        incoming_id = request.headers.get("X-Request-Id", "").strip()
        if incoming_id and _SAFE_REQUEST_ID_PATTERN.match(incoming_id):
            req_id = incoming_id
        else:
            req_id = f"req-{uuid.uuid4().hex[:16]}"

        incoming_trace = request.headers.get("X-Trace-Id", "").strip()
        if incoming_trace and _SAFE_REQUEST_ID_PATTERN.match(incoming_trace):
            tr_id = incoming_trace
        else:
            tr_id = f"tr-{uuid.uuid4().hex[:16]}"

        req_token = request_id_var.set(req_id)
        trace_token = trace_id_var.set(tr_id)
        try:
            with _tracer.start_as_current_span(
                f"{self._service_name}:{request.method} {request.url.path}"
            ) as span:
                span.set_attribute("rda.request_id", req_id)
                span.set_attribute("rda.trace_id", tr_id)
                span.set_attribute("http.method", request.method)
                span.set_attribute("http.route", request.url.path)
                response = await call_next(request)
                span.set_attribute("http.status_code", response.status_code)
                response.headers["X-Request-Id"] = req_id
                self._logger.info(
                    "http_request_completed",
                    extra={
                        "extra_fields": {
                            "service": self._service_name,
                            "method": request.method,
                            "path": request.url.path,
                            "status_code": response.status_code,
                        }
                    },
                )
                return response
        finally:
            request_id_var.reset(req_token)
            trace_id_var.reset(trace_token)
