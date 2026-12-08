"""Build the provider-only prompt and read invocation-scoped appearance references."""

from .backend import named_image

SOURCE_RANGE = "第 {span} 张是要修改或参考的图。"
REFERENCE_RANGE = "第 {span} 张是这个角色的形象参考。"
REFERENCE_USE = (
    "形象参考只用来确定这个角色的样子：脸、发型发色、眼睛、耳朵、角、翅膀、尾巴。"
    "不要把参考图的构图、背景、文字或其他人物画进结果；多视角设定图只取一个人物。"
)
OCCLUSION = (
    "参考图展示的是这个角色没有遮挡时的样子。在新画面里按服装、姿势和视角自然遮挡，"
    "遵循透视和物理：穿在外面的衣服会盖住身上的特征，被盖住的地方把衣服撑起，有开口才露出来。"
)
EDIT_GUIDANCE = "没有另外要求时，保留原图的构图、姿势、背景和画风，只把指定的人物换成这个角色。"
CLOTHING = "服装按描述；没有说明时，改图保留原图的服装，新画用形象参考中的服装。"
DESCRIPTION = "这个角色的外貌描述：{description}"
NO_PERMISSION = "画图插件还没有读取形象资料的权限，可以不带 with_self 再画。"
NO_APPEARANCE = "还没有形象资料。"
LOAD_FAILED = "形象参考图没能加载。"


def span(first, last):
    return str(first) if first == last else f"{first}–{last}"


async def read_current(ctx, limit, cancel):
    profile = await ctx.appearance.current()
    refs = []
    for ref in profile.references[:limit]:
        cancel.raise_if_cancelled()
        data = await ctx.assets.read(ref.asset_id)
        refs.append(await named_image(data, ref.media_type, cancel))
    return profile.description.strip(), refs


def compose(prompt, description, sources, references, edit):
    lines = []
    if references:
        if sources:
            lines.append(SOURCE_RANGE.format(span=span(1, sources)))
        lines.append(REFERENCE_RANGE.format(span=span(sources + 1, sources + references)))
        lines.extend((REFERENCE_USE, OCCLUSION))
        if edit:
            lines.append(EDIT_GUIDANCE)
        lines.append(CLOTHING)
    if description:
        lines.append(DESCRIPTION.format(description=description))
    return "\n".join([*lines, prompt])
