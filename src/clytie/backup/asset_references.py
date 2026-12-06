"""仅解析账本已定义的资产字段，正文、工具参数和自由 data 不参与依赖推断。"""

import re

from clytie.sdk.types import AssetRef


def ledger_references(table, value, *, details=None):
    found = set()

    def ref(raw):
        value = AssetRef.model_validate(raw)
        found.add(value.asset_id)
        if details is not None:
            details.append(value)

    def parts(rows, depth=0):
        for part in rows or ():
            if part.get("type") in {"image", "audio", "video", "file", "sticker"}:
                if part.get("asset") is not None:
                    ref(part["asset"])
            elif part.get("type") == "forward":
                for message in part["messages"]:
                    if depth >= 2:
                        raise ValueError
                    parts(message["parts"], depth + 1)

    def tool_result(result, *, include_material):
        if result is None:
            return
        for row in result.get("assets", ()):
            ref(row)
        material = result.get("material") if include_material else None
        if material is not None:
            for row in material.get("images", ()):
                # As with inbound media, verified MIME can differ from the first registration.
                found.add(AssetRef.model_validate(row).asset_id)

    try:
        if table == "inbound_media":
            if value["status"] == "ok":
                # The ledger authenticates its own source metadata. A previous
                # tool product can register the same bytes under another origin.
                media = AssetRef.model_validate(value["asset"])
                if value["asset_id"] != media.asset_id:
                    raise ValueError
                found.add(media.asset_id)
            elif value.get("asset_id") is not None or value.get("asset") is not None:
                raise ValueError
        elif table == "inbound":
            message = value.get("message")
            if message is not None:
                parts(message.get("parts"))
        elif table == "intent":
            parts(value.get("parts"))
        elif table == "invocation" or (table == "audit" and value.get("kind") == "service.call"):
            for asset_id in value.get("asset_ids", ()):
                if not isinstance(asset_id, str) or not re.fullmatch(r"[0-9a-f]{64}", asset_id):
                    raise ValueError
                found.add(asset_id)
            if table == "invocation":
                tool_result(value.get("result"), include_material=True)
        elif table == "audit" and value.get("kind") == "late_result":
            tool_result(value.get("content"), include_material=False)
        return found
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("asset_reference_invalid") from exc
