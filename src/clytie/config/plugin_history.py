"""配置修改记录是有固定格式的私有数据，不能作为任意文件透传。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Value = str | bool | int | float | list[str] | list[int | float] | None
Source = Literal["default", "instance", "companion"] | None


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    min: int | float | None = None
    max: int | float | None = None
    earliest: str | None = None
    latest: str | None = None
    values: list[str] | None = None
    ask_first: bool | None = None


class _Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    path: str
    before: Value | _Rule
    after: Value | _Rule
    before_source: Source
    after_source: Source


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    at: str
    actor: Literal["webui", "cli", "companion"]
    requested_by: Literal["owner", "companion"] | None = None
    reason: str | None = Field(default=None, max_length=100)
    plugin_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]*$")
    plan_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    result: Literal["applied", "saved_not_applied", "saved", "restart_required"]
    changes: list[_Change] = Field(min_length=1)

    @model_validator(mode="after")
    def check_origin(self):
        if self.actor == "companion" and (
            len(self.changes) != 1 or self.requested_by is None or self.reason is None
        ):
            raise ValueError("invalid_companion_change")
        if self.actor != "companion" and {"requested_by", "reason"} & self.model_fields_set:
            raise ValueError("invalid_configuration_origin")
        for edit in self.changes:
            scope = edit.path.startswith(f"self_config.allow.{self.plugin_id}./")
            if not (edit.path.startswith("/") or (scope and self.actor == "webui")):
                raise ValueError("invalid_configuration_path")
            for value in (edit.before, edit.after):
                if value is not None and isinstance(value, _Rule) != scope:
                    raise ValueError("invalid_configuration_value")
        return self


def read_history(raw):
    rows = []
    for line in raw.splitlines():
        entry = _Entry.model_validate_json(line)
        if datetime.fromisoformat(entry.at).tzinfo is None or len(rows) >= 200:
            raise ValueError("invalid_configuration_history")
        rows.append(entry.model_dump(exclude_unset=True))
    return rows
