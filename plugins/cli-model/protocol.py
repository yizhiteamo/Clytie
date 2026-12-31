"""Convert one request without retaining any conversation data."""

import base64
import json
import secrets

from jsonschema import ValidationError, validate

from clytie.sdk.types import ModelTurn, ToolCall

from .events import match_errors, parse_events
from .runner import CheckFailed


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def object_schema(**props):
    return dict(type="object", properties=props, required=list(props), additionalProperties=False)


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
    return object_schema(result={"anyOf": choices})


async def prepare(req, folder, profile, assets, cancel, log, *, rows=None):
    instructions = []
    lines = []
    images = []
    names = [
        t.name for t in req.tools if req.callable_tools is None or t.name in req.callable_tools
    ]
    if req.tools:
        if not profile.get("schema_flag"):
            raise CheckFailed("invalid_request")
        if folder is not None:
            (folder / "schema.json").write_text(dump(schema(names)), encoding="utf8")
        lines.append("[工具说明]")
        lines.extend(dump(t.model_dump(mode="json")) for t in req.tools)
    count = sum(p.type == "image" for m in req.messages for p in m.parts)
    skipped = max(0, count - profile["max_images"])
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


def decode(result, profile, names=None, *, stats=None):
    # Mark only the operation that can reject the response. Construction errors stay unclassified.
    stage = "other"

    def mark_invalid_event():
        nonlocal stage
        stage = "invalid_event"

    try:
        if profile["output"] == "text":
            match_errors(result, profile, [])
            stage = "text_decode"
            text, usage = result.stdout.decode(), None
            stage = "other"
        else:
            text, usage = parse_events(
                result,
                profile,
                stats if stats is not None else {},
                on_line_recursion=mark_invalid_event,
            )
        if result.truncated:
            stage = "truncated"
            raise ValueError
        if not text.strip():
            stage = "empty_output"
            raise ValueError
        if names is not None:
            stage = "outer_json"
            obj = json.loads(text, parse_constant=reject_constant)
            stage = "schema"
            validate(obj, schema(names))
            stage = "other"
            obj = obj["result"]
            if obj["type"] == "tool_calls":
                calls = []
                for call in obj["calls"]:
                    stage = "tool_arguments"
                    args = json.loads(call["arguments"], parse_constant=reject_constant)
                    if not isinstance(args, dict):
                        raise ValueError
                    stage = "other"
                    calls.append(
                        ToolCall(
                            call_id="cli_" + secrets.token_hex(12),
                            tool=call["name"],
                            arguments=args,
                        )
                    )
                return ModelTurn(finish="tool_calls", tool_calls=calls, usage=usage or {})
            text = obj["text"]
            if not text.strip():
                stage = "empty_reply"
                raise ValueError
        return ModelTurn(text=text, finish="stop", usage=usage or {})
    except CheckFailed as exc:
        if str(exc) not in ("invalid_event", "unexpected_event", "missing_final"):
            raise
        raise CheckFailed("invalid_response", response_stage=exc.response_stage) from None
    except (ValueError, TypeError, ValidationError, RecursionError):
        raise CheckFailed("invalid_response", response_stage=stage) from None
