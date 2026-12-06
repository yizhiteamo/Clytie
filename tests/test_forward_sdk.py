from datetime import datetime, timezone

import pytest
from pydantic import TypeAdapter, ValidationError

from clytie.sdk import ForwardedMessage, ForwardPart
from clytie.sdk.types import MessagePart, TextPart


def wrap(part):
    return ForwardPart(status="ok", messages=[ForwardedMessage(parts=[part])])


def test_forward_sdk_roundtrip_and_identity():
    sent = datetime(2024, 1, 1, tzinfo=timezone.utc)
    row = ForwardedMessage(sender_name="虚构纸船", sent_at=sent, parts=[TextPart(text="纸船节")])
    part = ForwardPart(status="ok", messages=[row], total=3)
    adapter = TypeAdapter(MessagePart)
    assert adapter.validate_json(part.model_dump_json()) == part
    assert adapter.validate_python({"type": "text", "text": "纸船节"}) == row.parts[0]
    assert ForwardedMessage(parts=[]).sender_name is None
    assert ForwardPart(status="unavailable").total is None
    assert isinstance(part.messages, tuple) and isinstance(row.parts, tuple)
    for extra in (
        dict(sender_name="纸" * 65),
        dict(actor_id="owner"),
        dict(account="test"),
        dict(sent_at=sent.replace(tzinfo=None)),
    ):
        with pytest.raises(ValidationError):
            ForwardedMessage(parts=[], **extra)
    for update in (
        dict(status="unavailable"),
        dict(status="unknown"),
        dict(total=0),
        dict(total=-1),
    ):
        with pytest.raises(ValidationError):
            part.model_copy(update=update)


def test_forward_sdk_two_expanded_levels_and_third_summary_only():
    summary = ForwardPart(status="ok", total=5)
    valid = wrap(wrap(summary))
    assert ForwardPart.model_validate_json(valid.model_dump_json()) == valid
    with pytest.raises(ValidationError):
        wrap(wrap(wrap(TextPart(text="虚构第三层"))))
    with pytest.raises(ValidationError):
        ForwardPart.model_validate({"status": "ok", "messages": [{"parts": [valid.model_dump()]}]})
