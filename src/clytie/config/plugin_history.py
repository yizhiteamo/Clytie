"""配置修改记录是有固定格式的私有数据，不能作为任意文件透传。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Value = str | bool | int | float | list[str] | None
Source = Literal["default", "instance", "companion"] | None


class _Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    path: str = Field(pattern=r"^/")
    before: Value
    after: Value
    before_source: Source
    after_source: Source


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    at: str
    actor: Literal["webui", "cli"]
    plugin_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]*$")
    plan_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    result: Literal["applied", "saved_not_applied", "saved", "restart_required"]
    changes: list[_Change] = Field(min_length=1)


def read_history(raw):
    rows = []
    for line in raw.splitlines():
        entry = _Entry.model_validate_json(line)
        if datetime.fromisoformat(entry.at).tzinfo is None or len(rows) >= 200:
            raise ValueError("invalid_configuration_history")
        rows.append(entry.model_dump())
    return rows
