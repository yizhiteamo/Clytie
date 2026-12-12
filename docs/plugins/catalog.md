# 预设的官方插件

**这里只是预设，不是承诺。** 架构阶段只要求扩展点能够承载这些插件；具体做哪些、什么时候做，在功能阶段再定。每个插件实现时在 `plugins/<id>/` 下有自己的清单、代码、测试和 README。

## 架构阶段需要的参考插件

用来验证扩展点设计，必须在架构阶段完成：

| id | 扩展点 | 用途 |
|---|---|---|
| `fake-model` | `model` | 测试用假模型 |
| `fake-channel` | `channel` | 测试用假平台 |
| `echo-tool` | `tool` | 最小能力插件示例 |
| `example-behavior` | `behavior.*`、`context_section`、`schedule`、`service` | 最小行为插件示例 |
| `keyword-retriever` | `memory.retriever` | 最小记忆检索扩展 |
| [`desktop-notifier`](../../plugins/desktop-notifier/README.md) | `notifier` | B10 起提供本机 Windows 桌面通知。默认使用 Windows PowerShell 已注册的应用标识，可通过 `app_id` 更换。离线测试使用假子进程，首次弹窗需用户同意。 |

## 功能阶段的预设

B7 的两个行为插件见[群聊行为插件目录](../../plugins/catalog.md)，由实例按需启用。

| 分类 | 预设插件 |
|---|---|
| 能力 | 画图（含继续修改）、读网页、搜索、游戏社区、插画站、阅读卡片、群历史与群媒体、视频与 GIF、看视频、新闻漫画、语音、唱歌、表情包、`recall-material` |
| 转写 | 本机语音转写 `local-whisper`（B12，voice-spec §7）；云端转写 `openai-transcribe`（B12b，voice-spec §11） |
| 行为 | 说话时机、长回复拆分与引用、黑话、主动私聊、她的动态 `social-feed`（D1，feed-spec §7）、伴侣协作与同群协调、睡眠作息（参考设计见 `sleep.md`）、情感、梦境 |
| 平台 | QQ（OneBot v11 网关）、推特、B 站 |
| 模型 | 命令行后端 `cli-model`（B23b，附 Codex 预设，工具由本体执行，model-backends-spec §10）、DeepSeek Harness、本机向量模型 |
| 记忆 | 中文关键词检索、向量检索、经历整理、旧系统导入器 |
| 通知 | 平台私聊通知、桌面通知 |
