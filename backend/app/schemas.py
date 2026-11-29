"""通用接口契约；模块字段由领域服务持有，不再为每个模块复制一份模型类。"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class PageResult(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int = 1
    size: int = 20


class ActionResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None


class EntryPayload(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)
    remark: str | None = None


class ActionPayload(BaseModel):
    action: str
    remark: str | None = None


class ClosureReviewPayload(BaseModel):
    """闭坑审核请求：可附前置核验回执编号。"""

    receipt_id: int | None = None


class EnvCorrectPayload(BaseModel):
    """环评更正/归属补正请求：只传需要更正的字段。"""

    影响因子: str | None = None
    监测频率: str | None = None
    达标状况: str | None = None
    治理措施: str | None = None
    备注说明: str | None = None
    mine_id: int | None = None
    reason: str | None = None
    corrected_by: str | None = None

    def changes(self) -> dict[str, Any]:
        return self.model_dump(exclude={"reason", "corrected_by"}, exclude_none=True)
