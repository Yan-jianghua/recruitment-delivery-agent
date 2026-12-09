"""结构化输出校验与重试辅助模块（W15）。

模型输出永远被视为不可信数据：
1. 去除可能包裹的 ```json 代码块；
2. 用 Pydantic schema 严格校验字段类型与约束；
3. 校验失败时，将错误摘要反馈给模型重试一次；
4. 仍失败则明确抛出 StructuredOutputError，绝不把残缺 JSON 当作正常结果。
"""

import re
from collections.abc import Callable
from typing import TypeVar

from pydantic import BaseModel, ValidationError

TModel = TypeVar("TModel", bound=BaseModel)

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class StructuredOutputError(Exception):
    """模型多次返回不符合 Pydantic Schema 的结构化输出。"""


def strip_json_fence(raw_text: str) -> str:
    """清理模型回复首尾可能带有的 Markdown JSON 代码围栏。"""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()
    return cleaned


def generate_structured_output(
    *,
    prompt: str,
    schema_cls: type[TModel],
    call_llm: Callable[[str], str],
    max_retries: int = 1,
) -> tuple[TModel, int]:
    """调用模型并按 Pydantic Schema 严格解析；失败自动带错误信息重试。

    返回值：(校验通过的 Pydantic 模型实例, 实际重试次数)。
    """
    current_prompt = prompt
    last_error: Exception | None = None

    for attempt in range(max_retries + 1):
        raw = call_llm(current_prompt)
        cleaned = strip_json_fence(raw)
        try:
            parsed = schema_cls.model_validate_json(cleaned)
            return parsed, attempt
        except ValidationError as exc:
            last_error = exc
            if attempt < max_retries:
                current_prompt = (
                    f"{prompt}\n\n"
                    f"上一次输出未通过 JSON Schema 校验，请仅输出合法 JSON，修正以下错误：\n"
                    f"{exc.error_count()} 个字段校验失败。"
                )

    raise StructuredOutputError(
        f"Model output failed {schema_cls.__name__} validation after {max_retries + 1} attempts"
    ) from last_error
