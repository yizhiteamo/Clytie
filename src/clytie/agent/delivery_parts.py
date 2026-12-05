def asset_part_groups(assets, features):
    """按一个工具结果的产物顺序装消息，只有相邻的图片可以合并。"""
    images = []
    size = 0
    image_limit = features.media_limits.get("image")
    for asset in assets:
        media = asset.media_type.partition("/")[0]
        kind = media if media in {"image", "audio", "video"} else "file"
        part = {"type": kind, "asset": asset}
        if images and (
            kind != "image"
            or len(images) >= features.max_images_per_message
            or size + asset.size > image_limit["max_bytes"]
        ):
            yield images
            images = []
            size = 0
        if kind == "image" and image_limit:
            images.append(part)
            size += asset.size
        else:
            yield [part]
    if images:
        yield images
