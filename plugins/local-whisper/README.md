# 本机语音转写

`local-whisper` 在独立的本机进程中使用 faster-whisper。启用插件需要授予 `subprocess` 和 `gpu` 权限。转写时音频只经过内存，账本按消息保留策略保存转写文字。

## 安装

1. 在运行伴侣的 Python 环境中，从仓库根目录执行 `python -m pip install -r plugins/local-whisper/requirements.txt`。使用 NVIDIA 显卡时，还需安装与所选 CTranslate2 版本匹配的显卡库。[faster-whisper 安装说明](https://github.com/SYSTRAN/faster-whisper#requirements)
2. 手动下载 CTranslate2 格式的模型。默认使用约 1.6 GB 的多语言 `large-v3-turbo`。下载以下五个文件并保留原名：`model.bin`、`config.json`、`preprocessor_config.json`、`tokenizer.json`、`vocabulary.json`。这个模型缺少 `preprocessor_config.json` 时会报 `model_unavailable`。将文件复制到 `CLYTIE_HOME` 下的 `companions/<companion-id>/plugin-data/local-whisper/models/large-v3-turbo/`。插件只从这个本地目录加载。CPU 环境也可手动安装较小的多语言模型。[large-v3-turbo 文件列表](https://huggingface.co/dropbox-dash/faster-whisper-large-v3-turbo/tree/main)

   **中文和手机录的语音推荐 `large-v3`**（约 3 GB）。实测中，手机录音经过聊天平台压缩后，`large-v3-turbo` 会把名字写成读音相近的其他字；`large-v3` 加上名字提示能写对。在显卡上每条约 1–1.5 秒。文件名和上面相同，放到 `models/large-v3/`，再把插件配置的 `model` 设为 `large-v3`。[large-v3 文件列表](https://huggingface.co/Systran/faster-whisper-large-v3/tree/main)
3. 在伴侣中启用此插件，设置 `audio.transcriber: local-whisper`。主要用于中文的伴侣可设置 `audio.language: zh`，留空时由插件识别语言。使用 qq-onebot 时还需打开相应平台单元的 `inbound_audio`。

伴侣可在 `audio.hints` 中添加常用词。插件按识别语言把这些词和伴侣的名字加入转写提示。

## 插件配置

| 字段 | 用法 |
|---|---|
| `model` | `models/` 下的子目录名，默认 `large-v3-turbo`。 |
| `device` | `auto`（默认）优先使用可见的 CUDA 设备，也可指定 `cuda` 或 `cpu`。 |
| `compute_type` | 默认显卡使用 `float16`，CPU 使用 `int8`。显式设置的精度会传给 CTranslate2。 |
| `preload` | 默认 `true`，伴侣启动时加载模型。设为 `false` 时，模型在第一条语音到达时才加载，加载时间计入 `audio.timeout_s`，超时后这条语音按“没听清”处理。建议保持 `true`。 |

缺依赖时状态码为 `dependency_missing`。模型目录缺失或文件不完整时分别为 `model_missing`、`model_incomplete`。修复依赖或文件后重新启用插件。指定设备或精度不可用时，检查显卡库、可用显存及插件配置。
