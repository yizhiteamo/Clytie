# 云端语音转写

`openai-transcribe` 通过 OpenAI 的转写接口把收到的语音转成文字。只推荐 `gpt-transcribe`。[服务商已宣布](https://developers.openai.com/api/docs/deprecations/) `whisper-1`、`gpt-4o-transcribe` 等旧模型将在 2027-02-26 停用。

## 先确认语音的去向

启用并选用这个插件后，已准入的私聊和群聊中的语音都会发给转写服务商，包括不会触发回复的语音。她的内部名字、对外名字和配置的转写提示词也会作为关键词发出。插件不附加聊天记录、说话人或会话信息。请只使用可信的服务地址。

## 配置与启用

1. 在实例配置的 `credentials` 中设置凭据引用，把 `openai-transcribe` 加入该凭据的 `plugins`。密钥文件放在实例的 `secrets/` 下。插件配置只填引用名。
2. 启用插件时确认 `audio.upload`。已启用但尚未确认时，可运行 `clytie plugin approve <companion> openai-transcribe`。没有授权时，本体不取语音，聊天中只显示 `[语音]`。
3. 在伴侣配置中选择转写插件，确保平台已开启取语音功能。重启伴侣使授权和选择生效。需要释放显存时可停用原来的本机转写插件，保留模型文件。

以下片段展示选择和配置字段。已有的权限确认记录请保留。

```yaml
plugins:
  openai-transcribe:
    enabled: true
    config:
      api_key_ref: example_audio
      base_url: https://api.openai.com/v1
      model: gpt-transcribe
      zh_variant: zh-cn
audio:
  transcriber: openai-transcribe
  language: zh
```

除 `api_key_ref` 外，插件字段均可省略。语言留空时自动识别，设为 `zh` 时用 `zh_variant` 选择 `zh-cn`、`zh-tw` 或 `zh-hk`。含尖括号、回车或换行的提示词会被过滤。

本体能从文件头读出时长时，先检查时长上限。插件不解码音频，读不出时长的文件仍可能上传。请求可能产生费用，以服务商账单为准。失败不重试，不自动切换模型。

## 切回本机

重新启用并配置 `local-whisper`，把 `audio.transcriber` 改回 `local-whisper`，然后重启伴侣。可以停用云端插件。
