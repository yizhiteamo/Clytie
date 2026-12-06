import pytest

from clytie.backup.asset_references import ledger_references


def test_only_declared_ledger_fields_supply_asset_dependencies():
    ref = dict(asset_id="a" * 64, media_type="application/octet-stream", size=3, origin="fake")
    other = {**ref, "asset_id": "b" * 64}
    result = {"assets": [ref], "data": {"looks_like_asset": other}, "text": str(other)}
    assert ledger_references("invocation", {"result": result}) == {ref["asset_id"]}
    assert ledger_references("invocation", {"args": {"asset": other}}) == set()
    assert ledger_references("record", {"text": str(other), "data": other}) == set()
    assert ledger_references(
        "inbound",
        {
            "message": {
                "parts": [{"type": "text", "text": str(other)}, {"type": "file", "asset": ref}]
            }
        },
    ) == {ref["asset_id"]}
    assert ledger_references("intent", {"parts": [{"type": "sticker", "asset": ref}]}) == {
        ref["asset_id"]
    }


def test_retained_invocation_asset_ids_survive_content_retention():
    assert ledger_references("invocation", {"result": None, "asset_ids": ["a" * 64]}) == {"a" * 64}
    assert ledger_references("audit", {"kind": "service.call", "asset_ids": ["b" * 64]}) == {
        "b" * 64
    }


def test_forwarded_media_dependencies_only_follow_declared_message_parts():
    asset = dict(asset_id="a" * 64, media_type="image/png", size=3, origin="fake")
    other = {**asset, "asset_id": "b" * 64}
    image = dict(type="image", asset=asset)
    nested = dict(type="forward", messages=[dict(parts=[image])])
    parts = [nested, dict(type="text", text=str(other))]
    forward = dict(type="forward", messages=[dict(parts=parts)])
    assert ledger_references("inbound", {"message": {"parts": [forward]}}) == {asset["asset_id"]}


def test_material_images_supply_temporary_invocation_dependencies():
    ref = dict(asset_id="a" * 64, media_type="image/png", size=3, origin="fictional")
    product = {**ref, "asset_id": "b" * 64}
    data = {"assets": [product], "material": {"images": [ref]}, "data": {"images": [ref]}}
    details = []
    value = {"result": data}
    assert ledger_references("invocation", value, details=details) == {
        ref["asset_id"],
        product["asset_id"],
    }
    # Verified image metadata describes the bytes even when another source registered them first.
    assert [item.asset_id for item in details] == [product["asset_id"]]
    assert ledger_references("invocation", {"result": None}) == set()
    assert ledger_references("audit", {"kind": "late_result", "content": data}) == {
        product["asset_id"]
    }
    data["material"]["images"][0] = {"asset_id": ref["asset_id"]}
    with pytest.raises(ValueError, match="asset_reference_invalid"):
        ledger_references("invocation", value)


def test_late_tool_result_is_structured_but_arbitrary_audit_content_is_not():
    ref = dict(asset_id="a" * 64, media_type="text/plain", size=3, origin="fake")
    value = {"kind": "late_result", "content": {"assets": [ref]}}
    assert ledger_references("audit", value) == {ref["asset_id"]}
    assert ledger_references("audit", {**value, "kind": "unrelated"}) == set()
    assert ledger_references("audit", {**value, "content": None}) == set()


@pytest.mark.parametrize(
    "value", [{"asset_ids": ["../outside"]}, {"result": {"assets": [{"asset_id": "a" * 64}]}}]
)
def test_invalid_structured_reference_is_not_silently_dropped(value):
    with pytest.raises(ValueError, match="asset_reference_invalid"):
        ledger_references("invocation", value)
