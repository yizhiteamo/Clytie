# image-gen

模型显式调用 `draw_image` 或 `edit_image` 时生成图片。两个工具均为 heavy，产物交给本体发送。主人确认 `media.inbound.read` 后，`edit_image` 可以按编号修改聊天里的图片，或按给定顺序参考最多四张图画新的。指定的图片会随请求发给画图服务商。不指定编号时，仍修改本会话最近一次生成的图片，准备后底图改变则拒绝执行。每个会话保存最近五个生成结果的资产引用，资产内容由本体管理。

画面里有自己时，两个工具都可设 `with_self: true`。主人需确认 `appearance.read`：参考图会随画图请求发给画图服务商。插件使用外貌描述，以及形象资料中前 `self_references` 张“当前”参考图（1–4，默认 2）。建议把单人、正面、全身的主图排在前面，多视角设定图排在后面。改图时底图在前，形象参考图在后。仅有描述时只附文字；无权限、资料为空或参考图无法加载时停止请求。最近记录只保存生成结果。

画到自己时，在描述里写清服装和姿势对外貌特征的影响。实际附上形象参考图时，插件会提醒画图服务按服装、姿势和视角自然表现遮挡。仅有改图底图或外貌文字时，提示词保持原样。

插件配置示例（只含虚构引用，不含密钥）：

```yaml
plugins:
  image-gen:
    enabled: true
    config:
      backends:
        - type: openai
          model: chosen-image-model
          api_key_ref: image_api_test
      self_references: 2
      fallback_on_refusal: false
```

`model` 必填，没有默认模型。`api_key_ref` 必须在实例 `credentials` 中授权给 `image-gen`；相应文件位于实例 `secrets/`，内容是 UTF-8 凭据。插件每次通过 `ctx.credentials.read` 读取，不保存凭据。不要把密钥填入插件配置。

每个后端可选配置 `quality`（`low`、`medium`、`high`、`auto`）和 `size`（1–64 个字符的字符串，例如 `auto`、`1024x1024`、`1536x1024`）。生成和修改请求均原样发送已配置值；省略时不发送该字段，由平台使用默认值。插件不维护尺寸列表，所选模型是否支持具体值由服务端判断。

后端调用 OpenAI GPT 图像接口，默认地址为 `https://api.openai.com/v1`，可通过 `base_url` 指定兼容接口。生成使用 JSON，修改使用 multipart，每次返回一张 base64 编码的 PNG。`draw_image` 和 `edit_image` 串行运行，每次 HTTP 请求最多等待 120 秒。响应上限 20 MiB，解码后的成图上限 10 MiB。默认改上一张图时，底图上限为 10 MiB。

按编号选图时，PNG、JPEG 和 WebP 原样上传。静态 GIF 先在后台转成 PNG。上传前逐张检查，最终文件必须小于 50 MB。转换失败或超限时，错误会指出对应的聊天图片编号。[官方编辑接口的文件参数](https://developers.openai.com/api/reference/python/resources/images/methods/edit)

后端返回 `content_refused`、`rate_limited`、`transient`、`quota_exceeded` 或 `invalid_request`；只将安全错误码交给模型，不传服务错误正文。`fallback_on_refusal` 默认关闭，开启后仅内容拒绝尝试配置中的下一个后端，其他错误不自动重试或切换。本体不做次数限制；服务额度用尽如实返回 `quota_exceeded`。

工具通过本体现有幂等键、取消、权限和任务回应流程运行。回应反映整个任务的终态：工具错误交给模型正常说明后，任务仍可正常完成。取消已发出的 HTTP 请求不保证服务端不会计费。插件不做图片内容审核。

接口依据：https://developers.openai.com/api/reference/resources/images/methods/generate 和 https://developers.openai.com/api/reference/resources/images/methods/edit 。

## 供能力插件调用的绘图服务

`image.render` 的 `render` 方法接收 `prompt`、有序的 `references` 和 `size`，按 `draw_image` 的权限运行。尺寸可选 `1024x1024`、`1024x1536`、`1536x1024`。无参考图时走生成接口；有参考图时最多八张，按顺序作为重复的 `image[]` 文件字段上传到编辑接口。画质取后端配置。成功返回一张图片资产，普通画图工具用于“修改上一张”的历史独立保存。[OpenAI 图像生成指南](https://developers.openai.com/api/docs/guides/image-generation)

每个伴侣同时最多处理 4 个 `image.render` 调用。普通画图和改图工具可与它们同时运行。每次渲染请求最多等待 300 秒，超时返回 `transient`，不会自动重试。
