from types import SimpleNamespace

import pytest

from clytie.agent.context import Context
from clytie.agent.image_inputs import InvalidImageInput, _verify_sources
from clytie.agent.policy import text_parts
from clytie.agent.vision import detach_media
from clytie.kernel.ledger import encode
from clytie.sdk.types import (
    AudioPart,
    CardPart,
    ForwardedMessage,
    ForwardPart,
    ImagePart,
    LinkPart,
    TextPart,
)


def bundle(*parts):
    return ForwardPart(status="ok", messages=[ForwardedMessage(parts=parts)], total=1)


def test_forward_media_detaches_before_ledger_without_transcribing_inner_audio():
    image = ImagePart(raw_ref="fictional-image")
    voice = AudioPart(raw_ref="fictional-audio")
    nested = bundle(image, bundle(voice, image), image)
    parts, images, audio = detach_media([image, nested, voice, bundle(image)])
    assert list(images) == [(0, -1), (1, 0), (1, 1), (1, 2), (3, 0)]
    assert audio == {2: voice}
    assert all("fictional" not in p.model_dump_json() for p in parts)
    assert nested.messages[0].parts[0] == image


def test_forward_media_recheck_requires_specific_sub_index():
    slot = SimpleNamespace(
        key=("test", 2, 1),
        product=False,
        web_host=None,
        outgoing=False,
        asset=SimpleNamespace(asset_id="test-image"),
    )
    rows = {
        encode(["test", 2, index]): {"asset": {"asset_id": "test-image"}} for index in [-1, 0, 1]
    }
    ledger = SimpleNamespace(get=lambda table, key: rows.get(key))
    _verify_sources(ledger, [(3, slot)])
    del rows[encode(["test", 2, 1])]
    with pytest.raises(InvalidImageInput, match="图片 #3"):
        _verify_sources(ledger, [(3, slot)])


def test_forward_render_does_not_consume_literal_image_placeholders():
    from datetime import timezone

    context = Context(
        SimpleNamespace(
            instance={},
            clock=SimpleNamespace(local_tz=timezone.utc),
            features=SimpleNamespace(supports_images=True),
        )
    )
    parts = [
        bundle(TextPart(text="虚构[图片]"), bundle(TextPart(text="另一个[图片]"), ImagePart()))
    ]
    body = context.render_parts(parts, {})
    assert "虚构[图片]" in body
    assert "另一个[图片]" in body
    assert body.count("[图片]") == 3


def test_forward_and_plain_links_show_url_only_in_model_context():
    from datetime import timezone

    context = Context(SimpleNamespace(instance={}, clock=SimpleNamespace(local_tz=timezone.utc)))
    parts = [
        CardPart(title="虚构纸筏", body="活动说明"),
        LinkPart(title="虚构纸筏", url="https://example.test/paper"),
        LinkPart(url="http://example.test/boats"),
        LinkPart(title="虚构风筝", url="https://example.test/kite"),
    ]
    for source in (parts, [bundle(*parts)]):
        text = context.render_parts(source, {})
        assert text.count("虚构纸筏") == 1
        assert "[链接：https://example.test/paper]" in text
        assert "[链接：http://example.test/boats]" in text
        assert "[链接：虚构风筝 https://example.test/kite]" in text
        assert "example.test" not in text_parts(source)
    assert text_parts(parts).count("虚构纸筏") == 2
