"""Convert one request without retaining any conversation data."""

import base64
import json
import secrets

from jsonschema import ValidationError, validate

from clytie.sdk.types import ModelTurn, ToolCall

from .events import error_code, parse_events
from .runner import CheckFailed


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def object_schema(**props):
    return dict(type="object", properties=props, required=list(props), additionalProperties=False)


class Choices(list):
    """Allowed ordinary tools and a separate, request-local final answer variant."""

    def __init__(self, names, candidates, skipped):
        super().__init__(names)
        # A refusal is terminal even if this backend cropped every candidate.
        self.selecting = bool(candidates)
        self.images = {
            c.number: c.image_index - skipped for c in candidates if c.image_index > skipped
        }

    def hint(self):
        if not self.images:
            return ""
        return (
            "也可用 image_reply 最终回复，images 按发送顺序写图号。可选图号对应本次附件序号："
            + dump(self.images)
        )


def schema(names):
    choices = [object_schema(type={"type": "string", "enum": ["reply"]}, text={"type": "string"})]
    if names:
        call = object_schema(name={"type": "string", "enum": names}, arguments={"type": "string"})
        choices.append(
            object_schema(
                type={"type": "string", "enum": ["tool_calls"]},
                calls=dict(type="array", minItems=1, maxItems=4, items=call),
            )
        )
    if getattr(names, "images", None):
        choices.append(
            object_schema(
                type={"type": "string", "enum": ["image_reply"]},
                text={"type": "string"},
                images=dict(
                    description=names.hint(),
                    type="array",
                    minItems=1,
                    maxItems=4,
                    items=dict(type="integer", enum=list(names.images)),
                ),
            )
        )
    return object_schema(result={"anyOf": choices})


async def prepare(req, folder, profile, assets, cancel, log, *, rows=None):
    instructions = []
    lines = []
    images = []
    names = [
        t.name for t in req.tools if req.callable_tools is None or t.name in req.callable_tools
    ]
    count = sum(p.type == "image" for m in req.messages for p in m.parts)
    skipped = max(0, count - profile["max_images"])
    names = Choices(names, req.reply_image_candidates, skipped)
    if req.tools or names.selecting:
        if not profile.get("schema_flag"):
            raise CheckFailed("invalid_request")
        if folder is not None:
            (folder / "schema.json").write_text(dump(schema(names)), encoding="utf8")
    if req.tools:
        lines.append("[工具说明]")
        lines.extend(dump(t.model_dump(mode="json")) for t in req.tools)
    if skipped:
        log.info("cli_model.images_omitted", count=skipped)
    first = True
    for index, msg in enumerate(req.messages):
        before = len(lines)
        first_image = len(images)
        cancel.raise_if_cancelled()
        header = first and msg.role == "system" if rows is None else index < req.session.head_count
        if header:
            if msg.role != "system":
                raise CheckFailed("invalid_request")
            if any(p.type != "text" for p in msg.parts):
                raise CheckFailed("invalid_request")
            instructions.append("".join(p.text for p in msg.parts))
            if rows is not None:
                rows.append((instructions[-1], []))
            continue
        first = False
        parts = []
        for part in msg.parts:
            if part.type == "text":
                parts.append(part.text)
            elif part.type == "image":
                if skipped:
                    skipped -= 1
                    parts.append("[图片没有附上]")
                    continue
                if not profile.get("image_flag") or not part.asset:
                    raise CheckFailed("invalid_request")
                asset = part.asset.asset_id
                info = await assets.info(asset)
                ext = {
                    "image/png": "png",
                    "image/jpeg": "jpg",
                    "image/webp": "webp",
                    "image/gif": "gif",
                }.get(info.media_type)
                if not ext or info.size > 20 * 1024 * 1024:
                    raise CheckFailed("invalid_request")
                content = await assets.read(asset)
                if len(content) > 20 * 1024 * 1024:
                    raise CheckFailed("invalid_request")
                filename = f"image-{len(images) + 1}.{ext}"
                if folder is None:
                    images.append(data_url(info.media_type, content))
                else:
                    (folder / filename).write_bytes(content)
                    images.append(filename)
                parts.append(f"[图片 {len(images)}]")
            else:
                raise CheckFailed("invalid_request")
        lines.append(
            "["
            + msg.role
            + (" " + msg.tool_call_id if msg.tool_call_id else "")
            + "] "
            + "".join(parts)
        )
        lines.extend("[工具调用] " + dump(call.model_dump(mode="json")) for call in msg.tool_calls)
        if rows is not None:
            rows.append(("\n".join(lines[before:]), images[first_image:]))
    if req.tools:
        lines.append("按输出格式给出下一步：回复，或者调用这些工具 " + dump(names))
    if names.images:
        lines.append(names.hint())
    if folder is None:
        return "\n".join(instructions), "\n".join(lines), images, names
    (folder / "instructions.md").write_bytes("\n".join(instructions).encode())
    data = "\n".join(lines).encode()
    if profile["input"] == "file":
        (folder / "input.txt").write_bytes(data)
        data = None
    return data, images, names


def data_url(media_type, content):
    return f"data:{media_type};base64," + base64.b64encode(content).decode("ascii")


def reject_constant(value):
    raise ValueError("not JSON")


def decode(result, profile, names=None, *, stats=None, failure=None, report=None):
    try:
        if profile["output"] == "text":
            if code := failure or error_code(result, profile, []):
                raise CheckFailed(code)
            return answer(result.stdout.decode(), None, names, result.truncated)
        return parse_events(
            result,
            profile,
            stats if stats is not None else {},
            selecting=getattr(names, "selecting", False),
            report=report,
            failure=failure,
            convert=lambda text, usage: answer(text, usage, names),
        )
    except CheckFailed as exc:
        if str(exc) not in ("invalid_event", "unexpected_event", "missing_final"):
            raise
        raise CheckFailed("invalid_response", backend_failure=exc.backend_failure) from None
    except (ValueError, RecursionError):
        raise CheckFailed(failure or "invalid_response") from None


def answer(text, usage, names, truncated=False):
    try:
        if truncated or not text.strip():
            raise ValueError
        if names is not None:
            obj = json.loads(text, parse_constant=reject_constant)
            validate(obj, schema(names))
            obj = obj["result"]
            if obj["type"] == "tool_calls":
                calls = []
                for call in obj["calls"]:
                    args = json.loads(call["arguments"], parse_constant=reject_constant)
                    if not isinstance(args, dict):
                        raise ValueError
                    calls.append(
                        ToolCall(
                            call_id="cli_" + secrets.token_hex(12),
                            tool=call["name"],
                            arguments=args,
                        )
                    )
                return ModelTurn(finish="tool_calls", tool_calls=calls, usage=usage or {})
            if obj["type"] == "image_reply":
                try:
                    obj["text"].encode("utf-8")
                except UnicodeEncodeError:
                    # Reject the entire selection without losing the usage that
                    # would have accompanied this completed model response.
                    raise CheckFailed("invalid_response", usage=usage or {}) from None
                return ModelTurn(
                    text=obj["text"], reply_images=obj["images"], finish="stop", usage=usage or {}
                )
            text = obj["text"]
            if not text.strip():
                raise ValueError
        return ModelTurn(text=text, finish="stop", usage=usage or {})
    except (ValueError, TypeError, ValidationError, RecursionError):
        raise CheckFailed("invalid_response") from None
