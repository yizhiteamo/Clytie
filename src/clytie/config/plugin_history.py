"""配置修改记录是有固定格式的私有数据，不能作为任意文件透传。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

Value = str | bool | int | float | list[str] | list[int | float] | None
Source = Literal["default", "instance", "companion", "bound"] | None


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


Outcome = Literal["applied", "saved_not_applied", "saved", "restart_required"]


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    at: str
    actor: Literal["webui", "cli", "companion"]
    requested_by: Literal["owner", "companion"] | None = None
    reason: str | None = Field(default=None, max_length=100)
    plugin_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]*$")
    plan_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    result: Outcome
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


class _PageChange(_Change):
    before: str | int | None
    after: str | int | None

    @model_validator(mode="after")
    def check_page_value(self):
        for value in (self.before, self.after):
            if self.path == "/video/daily_minutes":
                if type(value) is not int or value < 0:
                    raise ValueError("invalid_daily_minutes")
            elif value is not None and not isinstance(value, str):
                raise ValueError("invalid_configuration_value")
        return self


class _PageItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    target: Literal["core", "plugin"]
    id: str | None = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]*$")
    result: Outcome
    changes: list[_PageChange] = Field(min_length=1)

    @model_validator(mode="after")
    def check_target(self):
        if (self.target == "core") != (self.id is None):
            raise ValueError("invalid_configuration_target")
        for change in self.changes:
            if self.target == "plugin":
                if not change.path.startswith(f"/plugins/{self.id}/config/"):
                    raise ValueError("invalid_configuration_path")
            elif not change.path.startswith("/") or change.path.startswith("/plugins/"):
                raise ValueError("invalid_configuration_path")
            if change.path in ("/replies/network_wait_private", "/replies/fallback_private"):
                if change.before is not None or change.after is not None:
                    raise ValueError("private_reply_in_history")
        return self


class _PageEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    at: str
    actor: Literal["webui", "cli"]
    plan_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    result: Outcome
    items: list[_PageItem] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_targets(self):
        if len({(item.target, item.id) for item in self.items}) != len(self.items):
            raise ValueError("duplicate_configuration_target")
        return self


_ENTRIES = TypeAdapter(_Entry | _PageEntry)


def plugin_entry(row, pid):
    """Project one history entry to the plugin detail API's relative pointers."""
    if "items" not in row:
        return row if row["plugin_id"] == pid else None
    item = next(
        (item for item in row["items"] if item["target"] == "plugin" and item["id"] == pid), None
    )
    if item is None:
        return None
    prefix = f"/plugins/{pid}/config"
    return {
        **{key: row[key] for key in ("at", "actor", "plan_id")},
        "plugin_id": pid,
        "result": item["result"],
        "changes": [{**edit, "path": edit["path"][len(prefix) :]} for edit in item["changes"]],
    }


def read_history(raw):
    rows = []
    for line in raw.splitlines():
        entry = _ENTRIES.validate_json(line)
        if datetime.fromisoformat(entry.at).tzinfo is None or len(rows) >= 200:
            raise ValueError("invalid_configuration_history")
        rows.append(entry.model_dump(exclude_unset=True))
    return rows
