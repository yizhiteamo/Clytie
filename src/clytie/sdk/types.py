"""SDK 0.2 的不可变、可序列化数据契约。"""

from __future__ import annotations

import base64
import re
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    PlainSerializer,
    StringConstraints,
    model_serializer,
    model_validator,
)

from .immutable import FrozenDict, FrozenList, freeze, thaw
from .schedule import duration_seconds


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must include a timezone")
    return value.astimezone(timezone.utc)


UTCDateTime = Annotated[datetime, AfterValidator(_utc)]
TraceId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
TaskId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{8}$")]
AssetId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
JsonObject = FrozenDict[JsonValue]
FrozenJson = Annotated[JsonValue, AfterValidator(freeze), PlainSerializer(thaw)]


def _decode_bytes(value, info):
    if info.mode == "json":
        if not isinstance(value, str):
            raise ValueError("JSON bytes must be a standard Base64 string")
        return base64.b64decode(value, validate=True)
    return value


JsonBytes = Annotated[
    bytes,
    BeforeValidator(_decode_bytes),
    PlainSerializer(
        lambda value: base64.b64encode(value).decode("ascii"), return_type=str, when_used="json"
    ),
]
QUOTA_UNKNOWN: Literal["unknown"] = "unknown"


class SDKModel(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        validate_default=True,
        allow_inf_nan=False,
    )

    def model_copy(self, *, update=None, deep=False):
        """拷贝仍经过校验，防止 Pydantic 的未校验更新引入可变字段。"""
        values = self.model_dump(mode="python")
        values.update(update or {})
        return type(self).model_validate(values)

    @classmethod
    def model_construct(cls, _fields_set=None, **values):
        """SDK 不提供跳过校验的构造入口。"""
        return cls.model_validate(values)


class ProactiveSubmission(SDKModel):
    status: Literal["accepted", "paused", "busy", "not_admitted"]
    trace_id: TraceId | None = None

    @model_validator(mode="after")
    def accepted_has_trace(self):
        if (self.status == "accepted") != (self.trace_id is not None):
            raise ValueError("only an accepted submission has a trace_id")
        return self


class ProactiveOutcome(SDKModel):
    status: Literal[
        "pending", "sent", "unknown", "declined", "superseded", "failed", "interrupted", "not_found"
    ]
    sent_at: UTCDateTime | None = None

    @model_validator(mode="after")
    def sent_has_time(self):
        if (self.status == "sent") != (self.sent_at is not None):
            raise ValueError("only a sent outcome has a sent_at timestamp")
        return self


class Visibility(str, Enum):
    PRIVATE = "private"
    PUBLIC = "public"
    RELATIONSHIP = "relationship"


class Actor(SDKModel):
    actor_id: str
    role: Literal["owner", "peer", "member", "stranger"]
    display_name: str | None = None
    channel_id: str


class Conversation(SDKModel):
    conversation_id: str
    kind: Literal["private", "group"]
    scene: str
    channel_id: str


class MessageRef(SDKModel):
    channel_id: str
    conversation_id: str
    platform_message_id: str


class AssetRef(SDKModel):
    asset_id: AssetId
    media_type: str
    size: int = Field(ge=0)
    origin: str


class CurrentAppearance(SDKModel):
    description: str
    references: FrozenList[AssetRef]


class TextPart(SDKModel):
    type: Literal["text"] = "text"
    text: str


class MentionPart(SDKModel):
    type: Literal["mention"] = "mention"
    actor_id: str
    is_self: bool
    display_name: str | None = None
    everyone: bool = False


class MediaContent(SDKModel):
    data: JsonBytes
    media_type: str


class Transcript(SDKModel):
    text: str
    language: str | None = None
    duration_s: float | None = Field(default=None, ge=0)
    no_speech: bool = False


class MediaPart(SDKModel):
    asset: AssetRef | None = None
    raw_ref: str | None = None


class ImagePart(MediaPart):
    type: Literal["image"] = "image"


class AudioPart(MediaPart):
    type: Literal["audio"] = "audio"


class VideoPart(MediaPart):
    duration_s: float | None = Field(default=None, ge=0)
    type: Literal["video"] = "video"


class FilePart(MediaPart):
    type: Literal["file"] = "file"


class LinkPart(SDKModel):
    type: Literal["link"] = "link"
    url: str
    title: str | None = None


class QuotePart(SDKModel):
    type: Literal["quote"] = "quote"
    message_ref: MessageRef


class StickerPart(SDKModel):
    type: Literal["sticker"] = "sticker"
    sticker_id: str
    asset: AssetRef | None = None
    raw_ref: str | None = None
    summary: str | None = Field(default=None, max_length=100)


class CardPart(SDKModel):
    type: Literal["card"] = "card"
    title: str
    body: str


class UnknownPart(SDKModel):
    type: Literal["unknown"] = "unknown"
    raw_type: str


class ForwardedMessage(SDKModel):
    sender_name: str | None = Field(default=None, max_length=64)
    sent_at: UTCDateTime | None = None
    parts: FrozenList[MessagePart]


class ForwardPart(SDKModel):
    type: Literal["forward"] = "forward"
    status: Literal["ok", "unavailable"]
    messages: FrozenList[ForwardedMessage] = Field(default_factory=FrozenList)
    total: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def validate_forward(self):
        if self.status == "unavailable" and self.messages:
            raise ValueError("unavailable forward cannot contain messages")
        if self.total is not None and self.total < len(self.messages):
            raise ValueError("forward total smaller than visible message count")
        for message in self.messages:
            for nested in message.parts:
                if isinstance(nested, ForwardPart) and any(
                    isinstance(part, ForwardPart) and part.messages
                    for row in nested.messages
                    for part in row.parts
                ):
                    raise ValueError("only two levels of forwarded messages can be expanded")
        return self


MessagePart = Annotated[
    TextPart
    | MentionPart
    | ImagePart
    | AudioPart
    | VideoPart
    | FilePart
    | LinkPart
    | QuotePart
    | StickerPart
    | CardPart
    | ForwardPart
    | UnknownPart,
    Field(discriminator="type"),
]
ForwardedMessage.model_rebuild()
ForwardPart.model_rebuild()


class Message(SDKModel):
    ref: MessageRef
    sender: Actor
    parts: FrozenList[MessagePart] = Field(default_factory=FrozenList)
    sent_at: UTCDateTime
    reply_to: MessageRef | None = None


class ConversationNotice(SDKModel):
    kind: Literal["recall", "member_join", "member_leave", "poke", "other"]
    actor_id: str | None = None
    target: MessageRef | None = None
    detail: str | None = None


class ConversationRequest(SDKModel):
    kind: Literal["friend", "group_invite"]
    actor_id: str
    comment: str | None = None
    request_ref: str


class Addressed(SDKModel):
    mention: bool = False
    reply_to_self: bool = False
    name: Literal["internal", "external"] | None = None


class EventEnvelope(SDKModel):
    addressed: Addressed | None = None
    event_id: str
    dedupable: bool = True
    type: str
    companion_id: str
    channel_id: str
    conversation: Conversation
    message: Message | None = None
    notice: ConversationNotice | ConversationRequest | None = None
    received_at: UTCDateTime
    raw_ref: str | None = None

    @model_validator(mode="after")
    def check_message(self):
        notice_type = {
            "conversation.notice": ConversationNotice,
            "conversation.request": ConversationRequest,
        }.get(self.type)
        if notice_type is not None and not isinstance(self.notice, notice_type):
            raise ValueError(f"{self.type} requires {notice_type.__name__}")
        if not self.event_id.startswith(f"{self.channel_id}:"):
            raise ValueError("event_id must start with channel_id and a colon")
        if self.type == "conversation.message":
            if self.message is None:
                raise ValueError("conversation.message requires message")
            expected = f"{self.channel_id}:{self.message.ref.platform_message_id}"
            if self.event_id != expected:
                raise ValueError("event_id must match the platform message reference")
        return self


class DeliverySplit(SDKModel):
    group_id: str
    index: int
    total: int


class DeliveryIntent(SDKModel):
    intent_id: TraceId
    companion_id: str
    conversation_id: str
    channel_id: str
    kind: Literal["reply", "proactive", "react"]
    parts: FrozenList[MessagePart] = Field(default_factory=FrozenList)
    emoji: str | None = None
    replaces_emoji: str | None = None
    target: MessageRef | None = None
    task_id: TaskId | None = None
    trace_id: TraceId
    split: DeliverySplit | None = None
    not_before: UTCDateTime | None = None

    @model_validator(mode="after")
    def check_reaction(self):
        if self.kind == "react" and (self.emoji is None or self.parts):
            raise ValueError("react requires emoji and empty parts")
        if self.replaces_emoji is not None and self.kind != "react":
            raise ValueError("replaces_emoji belongs to react intents")
        return self


class ErrorInfo(SDKModel):
    code: str
    message: str


class Receipt(SDKModel):
    intent_id: str
    status: Literal["sent", "failed", "unknown"]
    platform_message_id: str | None = None
    at: UTCDateTime
    error: ErrorInfo | None = None


class ToolCall(SDKModel):
    call_id: str
    tool: str
    arguments: JsonObject


class ChatMessage(SDKModel):
    cache_breakpoint: bool = False
    role: Literal["system", "user", "assistant", "tool"]
    parts: FrozenList[MessagePart] = Field(default_factory=FrozenList)
    tool_calls: FrozenList[ToolCall] = Field(default_factory=FrozenList)
    tool_call_id: str | None = None

    @model_validator(mode="after")
    def check_tool_fields(self):
        if self.tool_calls and self.role != "assistant":
            raise ValueError("tool_calls are only allowed for assistant messages")
        if self.tool_call_id is not None and self.role != "tool":
            raise ValueError("tool_call_id is only allowed for tool messages")
        return self


class ToolExample(SDKModel):
    input: str
    call: bool
    note: str | None = None


class ToolSpec(SDKModel):
    name: str
    description: str
    when_not_to_use: str
    examples: FrozenList[ToolExample] = Field(default_factory=FrozenList)
    parameters: JsonObject


class Budget(SDKModel):
    deadline: UTCDateTime
    max_output_tokens: int | None = None
    max_tool_rounds: int = 4


class ModelSession(SDKModel):
    """Opaque conversation and visibility scope, with prefix lengths in messages."""

    key: str = Field(min_length=1)
    epoch: str = Field(min_length=1)
    head_count: int = Field(ge=0, strict=True)
    stable_count: int = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def check_prefix(self):
        if self.head_count > self.stable_count:
            raise ValueError("head_count exceeds stable_count")
        return self


ImageNumber = Annotated[int, Field(gt=0, strict=True)]


class ReplyImageCandidate(SDKModel):
    number: ImageNumber
    image_index: ImageNumber


class ModelRequest(SDKModel):
    reply_image_candidates: FrozenList[ReplyImageCandidate] = Field(default_factory=FrozenList)
    session: ModelSession | None = None
    callable_tools: FrozenList[str] | None = None
    messages: FrozenList[ChatMessage] = Field(default_factory=FrozenList)
    tools: FrozenList[ToolSpec] = Field(default_factory=FrozenList)
    budget: Budget
    trace_id: TraceId

    @model_validator(mode="after")
    def check_session(self):
        candidates = self.reply_image_candidates
        if candidates:
            indices = {c.image_index for c in candidates}
            if len(indices) != len(candidates) or len({c.number for c in candidates}) != len(
                candidates
            ):
                raise ValueError("duplicate image candidate")
            if max(indices) > sum(isinstance(p, ImagePart) for m in self.messages for p in m.parts):
                raise ValueError("missing image part")
        if self.session and self.session.stable_count > len(self.messages):
            raise ValueError("stable_count exceeds messages")
        return self


class TokenUsage(SDKModel):
    cache_write_input_tokens: int | None = Field(default=None, ge=0, strict=True)
    cached_input_tokens: int | None = Field(default=None, ge=0, strict=True)
    input_tokens: int | None = None
    output_tokens: int | None = None


class LinkVideoInfo(SDKModel):
    url: str = Field(min_length=1)
    title: str | None = Field(default=None, max_length=100)
    uploader: str | None = Field(default=None, max_length=50)
    duration_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    is_live: bool = False
    entries: int = Field(default=1, ge=1)


class FetchedVideo(SDKModel):
    name: str = Field(min_length=1)
    media_type: str = Field(min_length=1)
    size_bytes: int = Field(ge=0)


class VideoFile(SDKModel):
    """仅在当前观看期间可读，不得修改或保留副本。"""

    path: Path
    media_type: str
    size_bytes: int = Field(ge=0)


class VideoInfo(SDKModel):
    duration_s: float = Field(gt=0)
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    has_audio: bool | None = None


class VideoReading(SDKModel):
    text: str = Field(min_length=1, max_length=2000)
    watched_s: float = Field(gt=0)
    usage: TokenUsage | None = None
    rounds: int = Field(default=0, ge=0)
    frames: int = Field(default=0, ge=0)


class QuotaWindow(SDKModel):
    name: str
    remaining_ratio: float = Field(ge=0, le=1)
    resets_at: UTCDateTime | None = None


class QuotaSnapshot(SDKModel):
    windows: FrozenList[QuotaWindow] = Field(default_factory=FrozenList)
    observed_at: UTCDateTime
    source: str


class ModelTurn(SDKModel):
    """SDK 0.38 adds error.code=unavailable for a backend that cannot run."""

    reply_images: FrozenList[ImageNumber] = Field(default_factory=FrozenList)

    @model_validator(mode="after")
    def check_selection(self):
        if self.reply_images and (
            self.finish != "stop"
            or self.error is not None
            or self.tool_calls
            or len(self.reply_images) > 4
            or len(set(self.reply_images)) != len(self.reply_images)
        ):
            raise ValueError("invalid final image selection")
        return self

    text: str | None = None
    tool_calls: FrozenList[ToolCall] = Field(default_factory=FrozenList)
    finish: Literal["stop", "tool_calls", "cancelled", "error", "deadline"]
    usage: TokenUsage
    quota: QuotaSnapshot | None = None
    error: ErrorInfo | None = None


TaskOrigin = Literal["message", "proactive", "feed"]


class Invocation(SDKModel):
    companion_id: str
    actor: Actor | None
    origin: TaskOrigin = "message"
    conversation: Conversation
    trace_id: TraceId
    task_id: TaskId | None = None
    images: FrozenList[AssetRef] = Field(default_factory=FrozenList)


class Plan(SDKModel):
    summary: str
    heavy: bool
    data: JsonObject


class Denial(SDKModel):
    reason_code: str
    message_for_model: str


class MaterialSource(SDKModel):
    title: str
    url: str = Field(min_length=1)
    published_at: str | None = None


class Material(SDKModel):
    title: str
    text: str
    url: str | None = Field(default=None, min_length=1)
    published_at: str | None = None
    sources: FrozenList[MaterialSource] | None = Field(default=None, min_length=1, max_length=10)
    images: FrozenList[AssetRef] = Field(default_factory=FrozenList, max_length=20)

    @model_validator(mode="after")
    def check_sources(self):
        if (self.url is None) == (self.sources is None):
            raise ValueError("material requires exactly one of url and sources")
        if self.images and self.url is None:
            raise ValueError("material images require a single source URL")
        return self


class ToolResult(SDKModel):
    call_id: str
    status: Literal["ok", "error", "denied", "cancelled"]
    content: str
    assets: FrozenList[AssetRef] = Field(default_factory=FrozenList)
    data: JsonObject
    error: ErrorInfo | None = None
    material: Material | None = None


class MemoryDecay(SDKModel):
    weight: float = Field(ge=0, le=1)
    frozen: bool


class MemoryRecord(SDKModel):
    record_id: TraceId
    revision: int = Field(ge=1)
    kind: Literal["fact", "preference", "event", "episode", "profile", "jargon"]
    content: str
    subject: str | None = None
    visibility: Visibility
    write_mode: Literal["auto", "confirmed"]
    basis: Literal["owner_confirmed", "owner_stated", "observed"] = "observed"
    origin_conversation_id: str | None = None
    source_type: Literal["private", "group", "owner_group_interaction"]
    source_ref: str | None = None
    scope: str | None = None
    created_at: UTCDateTime
    updated_at: UTCDateTime
    decay: MemoryDecay
    tags: FrozenList[str] = Field(default_factory=FrozenList)
    retracted: bool

    @model_validator(mode="before")
    @classmethod
    def legacy_basis(cls, value):
        if isinstance(value, dict) and "basis" not in value:
            value = dict(value)
            value["basis"] = (
                "owner_confirmed" if value.get("write_mode") == "confirmed" else "observed"
            )
        return value


class ImportAccount(SDKModel):
    channel: str
    account: str


class ImportConversation(SDKModel):
    channel: str
    kind: Literal["private", "group"]
    platform_id: str


class ImportCandidate(SDKModel):
    """导入器不可信候选；身份映射与可信程度由本体确认。"""

    record_id: TraceId
    kind: Literal["fact", "preference", "event", "episode", "profile", "jargon"]
    content: str
    visibility: Visibility
    created_at: UTCDateTime
    updated_at: UTCDateTime
    retracted: bool = False
    tags: FrozenList[str] = Field(default_factory=FrozenList)
    source_ref: str | None = None
    subject_account: ImportAccount | None = None
    origin_conversation: ImportConversation | None = None
    proposed_basis: Literal["owner_confirmed", "owner_stated", "observed"] = "observed"


class MemoryQuery(SDKModel):
    text: str
    scene: str
    allowed_visibility: FrozenList[Visibility] = Field(default_factory=FrozenList)
    scope: str | None = None
    limit: int


class MemoryHit(SDKModel):
    record_id: str
    score: float
    source: str


class BusEvent(SDKModel):
    name: str
    payload: JsonObject
    at: UTCDateTime
    source: str

    @model_validator(mode="after")
    def check_core_payload(self):
        payload_type = CORE_PAYLOAD_TYPES.get(self.name)
        if payload_type is not None:
            payload_type.model_validate(thaw(self.payload))
        return self


class Notice(SDKModel):
    level: Literal["info", "warn", "error"]
    title: str
    body: str
    dedupe_key: str


class Tick(SDKModel):
    schedule_id: str
    scheduled_at: UTCDateTime
    now: UTCDateTime
    missed: int


FeedVisibility = Literal["public", "friends", "self"]


class FeedFeatures(SDKModel):
    max_chars: int = Field(ge=1, strict=True)
    max_images: int = Field(ge=0, strict=True)
    visibilities: FrozenList[FeedVisibility] = Field(min_length=1)


class FeedStats(SDKModel):
    sent_today: int = Field(ge=0, strict=True)
    last_sent_at: UTCDateTime | None = None


class ChannelFeatures(SDKModel):
    feed: FeedFeatures | None = None
    supports_history: bool = False
    supports_media_fetch: bool = False
    supports_audio_fetch: bool = False
    supports_video_fetch: bool = False
    max_text_chars: int
    max_images_per_message: int = Field(default=1, ge=1, strict=True)
    supports_react: bool
    react_kinds: FrozenList[Literal["private", "group"]] | None = None
    supports_react_remove: bool = False
    supports_membership: bool = False
    supports_quote: bool
    supports_card: bool
    media_limits: JsonObject

    @model_validator(mode="after")
    def check_media_limits(self):
        for kind, value in self.media_limits.items():
            if kind not in {"image", "audio", "video", "file"} or not isinstance(value, FrozenDict):
                raise ValueError("media_limits requires image/audio/video/file objects")
            if set(value) != {"max_bytes", "formats"} or type(value["max_bytes"]) is not int:
                raise ValueError("media limit requires integer max_bytes and formats")
            if not isinstance(value["formats"], (list, tuple)) or not all(
                isinstance(v, str) for v in value["formats"]
            ):
                raise ValueError("media formats must be a string list")
        return self


class ModelFeatures(SDKModel):
    supports_image_reply: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def check_image_reply(self):
        if self.supports_image_reply and not self.supports_images:
            raise ValueError("image replies require vision")
        return self

    warnings: FrozenList[str] = Field(default_factory=FrozenList)
    supports_tools: bool
    supports_images: bool
    context_chars: int
    agent_type: bool


class ReplyDraft(SDKModel):
    kind: Literal["reply", "proactive"] = "reply"
    focus: MessageRef | None = None
    interleaved: int = Field(default=0, ge=0)
    parts: FrozenList[MessagePart] = Field(default_factory=FrozenList)
    conversation: Conversation
    task_id: TaskId | None = None
    trace_id: TraceId
    form: Literal["plain", "split", "card"]
    quote: MessageRef | None = None


class CompanionState(SDKModel):
    companion_id: str
    states: FrozenDict[JsonObject]


class ContextRequest(SDKModel):
    has_appearance: bool = False
    conversation: Conversation | None = None
    scene: str
    actor: Actor | None = None
    budget_chars: int


class ContextSection(SDKModel):
    title: str
    text: str
    priority: int


class ApiRouteDeclaration(SDKModel):
    method: str
    path: Annotated[str, StringConstraints(pattern=r"^/plugins/[a-z][a-z0-9]*(?:-[a-z0-9]+)*/")]
    audit: bool | None = None
    confirm: bool = False
    admin_password: bool = False
    handler: str

    @model_validator(mode="after")
    def check_audit(self):
        if self.admin_password and not self.confirm:
            raise ValueError("admin_password requires confirm=true")
        if self.method != "GET" and self.audit is not True:
            raise ValueError("non-GET plugin routes require audit=true")
        if any(part in {".", ".."} for part in self.path.split("/")):
            raise ValueError("plugin routes cannot contain relative path segments")
        return self


class WebuiPanelDeclaration(SDKModel):
    id: str
    title: str
    kind: Literal["kv", "table", "text", "gallery", "cards", "schedule"]
    data_route: str
    placement: Literal["plugin", "works", "overview"] = "plugin"

    @model_validator(mode="after")
    def check_placement(self):
        allowed = {
            "overview": {"schedule"},
            "works": {"gallery", "cards", "table", "text"},
            "plugin": {"kv", "table", "text"},
        }
        if self.kind not in allowed[self.placement]:
            raise ValueError(f"panel {self.id}: placement={self.placement}, kind={self.kind}")
        return self


class ServiceDeclaration(SDKModel):
    name: str
    version: str
    methods: FrozenList[str] = Field(default_factory=FrozenList)
    handler: str
    context: bool = False
    scope_as: str | None = None


class ScheduleDeclaration(SDKModel):
    id: str
    every: str | None = None
    at: str | None = None
    days: FrozenList[Annotated[int, Field(strict=True, ge=1, le=7)]] = Field(
        default_factory=FrozenList
    )
    handler: str

    @model_validator(mode="after")
    def check_schedule(self):
        if (self.every is None) == (self.at is None):
            raise ValueError("schedule requires exactly one of every or at")
        if self.at is not None and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", self.at):
            raise ValueError("at must be HH:MM")
        if self.every is not None:
            duration_seconds(self.every)
            if "days" in self.model_fields_set:
                raise ValueError("days belongs to an at schedule")
        return self

    @model_serializer(mode="wrap")
    def serialize_schedule(self, handler):
        result = handler(self)
        if self.every is not None:
            result.pop("days", None)
            result.pop("at", None)
        else:
            result.pop("every", None)
        return result


class ApiResponse(SDKModel):
    model_config = ConfigDict(serialize_by_alias=True)
    status: int
    json_value: FrozenJson | None = Field(default=None, alias="json")

    @property
    def json(self) -> FrozenJson | None:
        return self.json_value


class HttpResponse(SDKModel):
    status: int
    headers: FrozenDict[str]
    body: JsonBytes


class ProcessResult(SDKModel):
    returncode: int
    stdout: JsonBytes
    stderr: JsonBytes
    truncated: bool


class MemoryDraft(SDKModel):
    kind: Literal["fact", "preference", "event", "episode", "profile", "jargon"]
    content: str
    subject: str | None = None
    visibility: Visibility
    source_type: Literal["private", "group", "owner_group_interaction"]
    source_ref: str | None = None
    scope: str | None = None
    tags: FrozenList[str] = Field(default_factory=FrozenList)


class MessageReceivedPayload(SDKModel):
    event_id: str
    trace_id: TraceId
    conversation_id: str
    scene: str
    actor_id: str


class ReplySentPayload(SDKModel):
    trace_id: TraceId
    conversation_id: str
    intent_ids: FrozenList[TraceId] = Field(default_factory=FrozenList)
    task_id: TaskId | None = None


class TaskStartedPayload(SDKModel):
    task_id: TaskId
    trace_id: TraceId
    tool: str
    actor_id: str | None
    origin: TaskOrigin = "message"
    conversation_id: str


class TaskSummary(SDKModel):
    task_id: TaskId
    trace_id: TraceId
    tool: str
    status: Literal["ok", "error", "denied", "cancelled"]
    actor_id: str | None
    origin: TaskOrigin = "message"
    conversation_id: str
    scene: str
    started_at: UTCDateTime
    finished_at: UTCDateTime
    asset_ids: FrozenList[AssetId] = Field(default_factory=FrozenList)
    error_code: str | None = None


class CompanionStateChangedPayload(SDKModel):
    companion_id: str
    plugin_id: str
    state: JsonObject


class QuotaChangedPayload(SDKModel):
    model_plugin: str
    snapshot: QuotaSnapshot | None = None
    protection_mode: bool


class PluginChangedPayload(SDKModel):
    plugin_id: str
    companion_id: str
    reason: str | None = None


CORE_PAYLOAD_TYPES = {
    "message.received": MessageReceivedPayload,
    "reply.sent": ReplySentPayload,
    "task.started": TaskStartedPayload,
    "task.completed": TaskSummary,
    "task.failed": TaskSummary,
    "companion.state_changed": CompanionStateChangedPayload,
    "quota.changed": QuotaChangedPayload,
    "plugin.enabled": PluginChangedPayload,
    "plugin.disabled": PluginChangedPayload,
}


class RecollectMessage(SDKModel):
    number: int = Field(ge=1)
    speaker: str
    role: Literal["owner", "self", "peer", "member"]
    text: str
    reply_to: int | None = None
    mentions: FrozenList[str] = Field(default_factory=list)


class RecollectRemembered(SDKModel):
    label: str
    kind: str
    content: str
    visibility: Literal["private", "relationship", "public"]


class RecollectWindow(SDKModel):
    scene: str
    conversation_kind: Literal["private", "group"]
    messages: FrozenList[RecollectMessage]
    remembered: FrozenList[RecollectRemembered] = Field(default_factory=list)
    retracted_count: int = Field(default=0, ge=0)


class RecollectItem(SDKModel):
    kind: str
    content: str
    visibility: Literal["private", "relationship", "public"] | None = None
    evidence: FrozenList[int]
    about: str | None = None
    merges: FrozenList[str] = Field(default_factory=list)
    with_owner: bool = False


class ChannelState(SDKModel):
    status: Literal["online", "connecting", "offline", "auth_invalid", "unknown"] = "unknown"
    since: datetime | None = None
    code: str | None = None
