# web-tools

`search_web` 查询公开来源，`read_url` 阅读网页正文和图片。两个工具随当前回复执行。按伴侣现有的 `permissions` 和 `tool_scopes` 授权，私聊和群聊沿用各自的准入规则。

```yaml
plugins:
  web-tools:
    enabled: true
    config:
      backend: openai
      model: fictional-search-model
      credential: search_key
      read_url:
        max_images: 4
```

`model` 填支持联网搜索的模型，`credential` 填实例中已授权给此插件的凭据引用。查询通过 Responses API 的 `web_search` 工具发送。指定 `recent_days` 后，只保留能核实发布时间的结果。搜索结果页的元数据核实也受公网限制。

可选的 `reasoning_effort` 只设置搜索时的推理强度。填 1–16 个小写英文字母，例如 `low`，省略时使用搜索模型的默认值。支持的取值由模型决定，服务商拒绝时会返回搜索错误。

`read_url` 支持 HTML、XHTML 和纯文本。正文很短时可以改用页面的预览标题和描述，并标明只读到了链接预览。先取预览图，再按正文顺序取配图。`read_url.max_images` 的范围是 0–20，默认 4，设为 0 时只读文字。图片下载最多用 15 秒，计入读取网页的 35 秒时限。单张图沿用伴侣的 `vision.max_image_bytes`。

网页和图片仅允许公网 HTTP 或 HTTPS 的 80、443 端口，最多跟随三次重定向。登录页和验证页会向模型说明原因。同一会话可在最近 24 小时内再次参考已读资料。

超过三次重定向或从 HTTPS 降级到 HTTP 时返回 `redirect_failed`。目标地址被公网检查拒绝时返回 `blocked_address`，包括重定向到非公网地址的情况。
