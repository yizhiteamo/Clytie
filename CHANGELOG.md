# 变更记录

## SDK 0.36.0（云端语音转写）

- 新增需要确认的权限 `audio.upload`，仅实现 `transcriber` 的插件可以申请。联网转写插件取得授权前，本体不取语音文件，能力概览隐藏“听语音”。启动日志、状态和告示牌会提示如何处理。
- 新增 `openai-transcribe` 0.1.0。可以用 `audio.transcriber` 选择云端或本机转写。云端失败不重试，也不自动切回本机。

## SDK 0.35.0（伴侣自己调整习惯）

- 插件可在配置 Schema 的对象或简单字段上标记 `x-companion: {adjustable: true}`。数字和固定长度数字数组的元素都要有上下限。
- 主人在伴侣配置的 `self_config.allow` 中逐项开放，可以缩小范围或要求改前先问。未配置时不开放任何项。
- `social-feed`、`proactive-chat` 0.5.0 和 `chat-timing` 标记了第一批可调整的项，要求 SDK 0.35 或更高的 0.x 版本。

## B8c 想起来就说

- `proactive-chat` 0.4.0 在默认话题中加入 `whim`。每天在双方醒着时随机安排几次聊天机会，`whim_per_day` 默认为 5，设为 0 可关闭。已明确列出话题的配置需要把 `whim` 加入 `topics` 才会启用。
- 状态接口显示当天安排和已用的次数、下一个时间点以及是否因时段太短而减少次数。WebUI 的“今天的安排”显示每个时间点的执行状态。
- 连续收到 `busy` 时，所有话题共用的最短提交间隔依次延长到 1、2、5、10 分钟，之后保持 10 分钟。收到其他提交结果后恢复每分钟检查提交机会。

## B16b 说话风格与搜索推理强度

- 说话规则加入“有几分把握就说几分”，让伴侣先说查到、看到的内容，顺口带过拿不准的部分。
- `web-tools` 0.3.0 简化了 `search_web` 的说明。可用 `reasoning_effort` 单独设置搜索推理强度，省略时使用搜索模型的默认值。

## D1c 分享动态时先说一句

- 分享到群里的动态在聊天记录和引用中带有分享标记。最近的动态会说明哪些动态会分享到群里。
- 每次准备分享到群里时，伴侣用自己的模型写一句开场白。超过 20 秒、生成失败、为空、超过 30 字或未通过出站检查时，照常分享原文和图片。
- 开场白的模型用量以 `feed_share_lead` 记在分享记录下。

## SDK 0.34.0（WebUI 插件配置和面板）

- 插件可以在依赖项中写一行不超过 60 个字符的 `reason`，说明为什么用到这个插件。省略时显示通用说明，依赖解析保持不变。
- 插件配置 Schema 可用 `x-ui` 提供分组、标签、说明、单位、控件和只读、隐藏提示。旧插件无需补写提示。
- `webui_panels` 可用 `placement` 选择插件详情、作品页或总览，新增 `gallery`、`cards` 和 `schedule`。每个插件最多声明 4 个面板。宿主按面板种类校验数据，截断超限的部分，格式错误时返回 `panel_invalid`。
- 本机 API 新增最近动态和作品图片读取。伴侣停止时，`GET /companions/<cid>/panels` 由 404 `plugin_unavailable` 改为 409 `companion_not_running`，与动态和图片路由一致。插件自己的数据路由仍返回 404 `plugin_unavailable`。

## B19 看合并转发和分享卡片

- SDK 0.33 新增 `ForwardPart` 和 `ForwardedMessage`。原有消息段照常使用，旧插件可以忽略新增的 `forward` 段。
- `qq-onebot` 展开实时和补收消息中的合并转发，识别分享卡片和网页链接。转发里的图片按原消息的可见范围取图、编号和清理。
- 账本迁移前自动生成快照。`inbound_media` 增加 `sub_index`，区分同一转发段里的多张图。

## V3b 画到自己时使用形象参考

- `image-gen` 0.3.0 的画图和改图工具支持 `with_self`，按配置附上外貌描述和最多四张当前参考图。
- 升级后，已启用、没有确认记录、但用到需要确认的权限的插件要重新确认。启动日志和状态会提示待确认的权限。

## 回复文字清理

- 回复、接单提示和动态正文会清除上下文中的图片编号占位，保留普通方括号文字。聊天回复清理后只有产物时，照常交付产物和适用的任务单。

## B18 委托期间照常聊天

- 接单后交回会话，等待委托名额的时间不计入截止期限。聊天时可看到本会话的委托，委托继续时可看到期间的新消息。
- 同一会话按组发送回复和产物。同一人发来的消息可并入尚未开始处理的回复。
- 伴侣状态分别报告对话与委托正在执行、正在排队的数量。

## D1b 动态分享到群

- 伴侣可以把自己已发布的公开动态分享到指定的登记群。默认只分享带本次漫画的动态。每群可设每日上限。群里正在聊天时最多等 30 分钟，重启后放弃等待中的分享。

## SDK 0.32.0（她的动态）

- `Invocation.origin`、`task.started.origin` 和 `TaskSummary.origin` 新增 `feed`，旧插件可以忽略该取值。写动态时说话人为空，能力和服务收到编号为 `feed:<account>` 的虚拟群会话。此编号可用于隔离插件数据，禁止作为聊天投递目标。
- 平台可用 `ChannelFeatures.feed` 声明字数、图片张数和可见范围，提供 `post_feed`、`delete_feed`，返回 `Receipt`。旧平台默认没有动态能力。
- 申请普通权限 `feed.submit` 的插件可通过 `ctx.feed.submit` 提交写动态的话题，通过 `result` 查询自己的提交，通过 `stats` 获取实例时区当天发出的数量及最近发出时间。测试会话模式下提交返回 `not_admitted`。

## SDK 0.31.0（网页资料附图）

- 单一来源的 `ToolResult.material` 可以在 `images` 中按顺序返回本次调用写入的最多 20 个图片资产引用。它们供模型查看，轻量工具也可以返回。已有插件可省略此字段。

## SDK 0.30.0（按会话类型声明表情回应）

- 平台插件可用 `ChannelFeatures.react_kinds` 声明哪些会话能显示表情回应。省略此字段时沿用 `supports_react` 的行为。`qq-onebot` 声明仅群聊支持。
- 看不到任务表情时，伴侣可以在重量级工具接单时先发出同轮写的简短回复。

## SDK 0.29.0（插件使用聊天中的图片）

- 工具可声明 `image_input.max`。插件获得 `media.inbound.read` 权限后，本体接受当前上下文的图片编号，按指定顺序通过 `Invocation.images` 提供本次调用专用的临时引用。未指定图片时该字段为空。
- `appearance.read` 和 `media.inbound.read` 需要主人确认。已启用的旧插件按迁移规则保留原有形象读取权限。

## SDK 0.28.0（能力感知）

- 工具清单可以用 `ability` 说明工具能做什么。`tool` 和 `behavior` 类插件也可以在清单顶层写能力说明，并指定适用角色，默认只有主人。
- 使用 `ability` 的清单需要 SDK 0.28 或更高版本。官方插件将兼容范围上限改为 `<1.0`。此后的 0.x 次版本保持向后兼容。

## SDK 0.27.0（提示缓存）

- 模型请求可用 `callable_tools` 指定本轮允许调用的工具。消息的 `cache_breakpoint` 标记可缓存的前缀，用量的 `cache_write_input_tokens` 记录缓存写入数。
- `openai-api` 0.2.0 新增 `prompt_cache` 配置，默认关闭。

## SDK 0.26.0（转写提示词）

- 转写接口新增可选关键字参数 `hints`。声明要求 SDK 0.26 及以上的转写插件会收到伴侣配置生成的词表。旧插件沿用原调用方式。
- `local-whisper` 0.2.0 使用词表构造识别提示，保留静音过滤。

## SDK 0.25.0（听语音）

- 平台插件可通过 `ChannelFeatures.supports_audio_fetch` 声明能用 `fetch_media` 取回语音。旧插件省略该字段时默认为假。
- 新增 `transcriber` 扩展点，输入音频内容、语言选项和取消令牌，返回 `Transcript`。伴侣可以通过 `audio.transcriber` 选择已启用的转写插件。
- 取语音时本体传入 `max_bytes`，转写时传入 `max_seconds`。超过上限的插件分别抛出 `MediaTooLarge` 和 `AudioTooLong`。
- 声明 `subprocess` 权限的伴侣插件可通过 `ctx.subprocess.start` 启动常驻工作进程。宿主在插件停止时回收进程树。

## SDK 0.24.0（群聊细节修正）

- 平台插件可以在 `MentionPart.display_name` 中提供被提到的人在本会话的显示名。旧插件省略该字段时默认为空，身份仍由 `actor_id` 决定。
- `MentionPart.everyone` 表示 @全体成员，默认为假。全体提及不代表任何个人。

## SDK 0.23.0（群聊接着聊）

- `JudgeFacts.follow_up` 可取 `none`、`partner` 或 `others`，默认为 `none`。已有插件可以省略此字段。
- `chat-timing` 在群回复发出后识别接着聊的消息。窗口时长和判断间隔可分别通过 `tuning.follow_up_seconds` 和 `tuning.follow_up_gap_seconds` 调整。

## SDK 0.22.0（掉线期间的消息补收）

- 平台可用 `supports_history` 声明可选的 `history()` 方法。QQ OneBot 的 `history` 默认关闭。
- 恢复连接后，伴侣可补收主人私聊和登记的群消息，按账本防重，分批回应。

## B10 平台离线提醒

- 守护进程会提醒持续离线的平台。实例可设置离线阈值、重复间隔和静音种类，并用 `clytie supervisor notify-test` 逐个测试通知插件。Windows 桌面通知默认使用 PowerShell 的应用标识。

## SDK 0.21.0（漫画简报与多图消息）

- 平台可用 `ChannelFeatures.max_images_per_message` 声明每条消息最多包含几张图，默认 1。QQ OneBot 默认支持 4 张，可配置为 1–9 张。
- 普通回复和主动消息按工具结果分别交付图片，同时遵守张数和总字节上限。每条消息共用一张收据，收据为 `unknown` 时整条不补发。
- 每日一报可以在画漫画的能力可用且有当前形象时选用漫画，准确的事实和链接放在配文里。`draw_comic` 的工具说明补充了页数、格数及分镜写法。

## 漫画绘制超时与跨页衔接

- `comic-maker` 默认最多同时画两页，可通过 `max_parallel_pages` 设为 1–4。标记 `continues` 的页等待并参考上一页，其余页参考第一页。整本画完后按页码交付，任一页失败即取消其余页。
- `draw_comic` 的任务时限为 3600 秒，仍受实例上限约束。`image-gen` 为每个伴侣提供四个独立的 `image.render` 并发名额，单次 HTTP 最多等 300 秒。画图和改图工具继续串行，HTTP 时限为 120 秒。

## SDK 0.20.0（漫画能力）

- 工具可声明 `appearance.read`，在调用期间读取当前形象描述和参考图。参考图引用随调用结束失效。
- 服务可用 `context` 接收记录、说话人、会话和取消令牌，用 `scope_as` 要求调用方具备指定工具的使用权。服务产物和用量归入调用方记录。
- 上下文段落可用 `when_tool` 绑定本插件的工具；`ContextRequest.has_appearance` 表示当前形象资料是否可用。
- 本机 API 支持向指定插件分块上传文件。插件可声明上传大小上限，并为提交路由启用宿主确认及管理口令校验。

## SDK 0.19.0（搜索与网页资料）

- 能力工具可声明 `light`，在原回复记录内执行，沿用幂等和取消机制。
- `network.public` 提供限制到公网的 HTTP 客户端，与 `network` 互斥。
- `ToolResult.material` 可携带单篇网页或多来源搜索资料，供同会话后续回复使用。

## SDK 0.18.0（主动私聊）

- 插件可用 `proactive.submit(..., tools=True)` 请求在主人私聊中使用显式开放的能力。提交改为返回 `ProactiveSubmission`，只有 `accepted` 带编号。插件用 `proactive.result(trace_id)` 核对自己提交的结果。
- 能力调用和任务事件新增 `origin`。主动调用的 `Invocation.actor`、任务事件和摘要的 `actor_id` 均为空。能力插件和任务订阅者升级时需要处理空发起人。
- `ReplyDraft.kind` 由宿主填写为 `reply` 或 `proactive`，插件可据此决定拆分形式。
- 能力状态新增 `proactive_limit`，表示该能力在实例本地日期的主动调用次数已用完。

## SDK 0.17.0（边等边写）

- 行为插件可在 Defer 和 Judge 中通过 prepare 请求预写，默认关闭。模型用量新增可选的 cached_input_tokens；未知时为空。

## SDK 0.16.0（群聊行为）

- 本体为消息计算被叫到的标记；行为插件可请求轻量判断，并为自然接话指定焦点和发送前复核的条数。
- 回复草稿提供焦点和其后消息条数，上下文贡献请求提供会话。原有两项输入的注意力处理器继续按原方式调用。

## SDK 0.15.0（插件命令确认）

- 本体 CLI 负责确认插件命令的写入请求，拒绝插件自行传入确认字段。
- 配置提议统一使用插件配置路由，移除旧的表情保存入口。配置绑定为空和缺少伴侣 Schema 时返回明确错误。
- 入站图片在后台完整解码，动态 WebP 和 GIF 只附第一帧。Pillow 限定在 12.x。

## SDK 0.14.0（入站图片）

- 平台通过 `supports_media_fetch` 声明可选的 `fetch_media(part, cancel) -> MediaContent`；旧平台默认不取图。
- `ctx.http.request` 新增关键字参数 `follow_redirects`，默认 `True`。设为 `False` 时返回首次响应，宿主不会请求重定向目标。

## SDK 0.13.0（平台能力清理）

- 平台插件可声明仅在冒烟 CLI 装配的 `smoke_driver`；测试方连接配置移入 `driver.config`。
- 插件通过清单 `config_writable` 声明可提议修改的配置键，由本体确认、校验并保存。

## SDK 0.12.0（B4b，待审查）

- ChannelFeatures 增加默认关闭的成员查询能力，SDK 假平台支持查询结果；旧平台无需实现可选方法。
- owner_present 使用本体缓存及标准成员通知失效；工具范围在模型装配与执行前检查，权限不足统一返回 permission。
- 官方插件及离线夹具的 SDK 兼容范围同步，不改变测量算法或场次。

## SDK 0.11.0（B2 本体补充，未完成里程碑验收）

- 平台单元通过可信账号绑定读取 self_account() 和 account_secret()；未绑定分别返回 None 和 unknown_ref，不读取实例配置文件。
- StickerPart 增加可选原始引用和至多 100 字说明；qq-onebot 按标准与兼容契约处理消息、回执和表情回应，仅完成离线验证。
- network 权限新增文本 WebSocket 客户端、生产 aiohttp 后端和 SDK 假连接；宿主在停止及启动失败时关闭连接。官方插件与测试夹具兼容范围同步，不改业务算法。

## 0.9.0（A4.3，实施中、未验收）

- Issue #72：新增用户批准的门闩外重 I/O 有界调度规格，固定首个候选参数、压力及快照资源界限；机制验证先于一次三臂矩阵，尚未完成实现与验收，不改变加密包格式或公共配置。

- Issue #72：用户批准 StorageOwner 专用线程、独立快照线程、有界容量与必要收尾、capture 重入限制及功能/性能门槛；规格已落地，实施与验收尚未完成。原持久性及停止恢复契约保持。

- Issue #69 / #70：新增最小本体资产后端与独立归属登记；配置用 `x-clytie-asset` 声明最终有效依赖，`BackupView.assets` 默认空且捕获后固定。声明不授予读取权限；完整实例包保留归属与路径映射，单独记忆包资产导入仍预留。
- 新增 backup-spec：在线一致备份、分类结果、滚动容量、副本、维护恢复与明确切换、旧实例登记、密钥和日志维护。
- SDK 增加可选 backup.snapshot 协议及 backup.mode；旧清单缺省 unsupported 但继续正常启用，不自动停插件。ticket/handle 仅进程内使用；恢复不执行插件脚本。
- 备份源恢复预览有效 24 小时且不续期，新增查询与显式取消入口；执行、读取与恢复依赖分别保护源包，普通记忆包导入规则不变（Issue #66，实施中）。
- 按 SDK 次版本约定发布新增接口，官方插件兼容范围同步为 `>=0.7,<0.10`。配置诊断增加结构化缺项码；恢复凭据排除不改变普通启动校验。
- complete instance 恢复保留经核验的回想进度；原记忆导出包与停用跳过规则不变。新能力尚未完成验收，不据此修改历史版本验收结论。

## 0.8.0（A4.1，待验收）

- 新增可选 Channel.state、ChannelState、PluginUnavailable 结构化启动错误及 notifier.outward；原有平台无需实现 state。
- 新增本机守护进程、子进程健康与重启、实例通知、安全停止和持久静默。
- 官方插件兼容范围扩为 >=0.7,<0.9；既有 0.7 接口保持兼容。

## 0.7.0（A3.4，待验收）

- Issue #35：撤销内容仅由本体内部比对，窗口只给撤销条数；新增 recollect.retracted_similarity（0–1，默认 0.85）。private_scenes 既有隐私边界不变；永不淡化优先，跨群印象仍会淡。

- 官方插件 SDK 范围同步为 `>=0.7,<0.8`。
- SDK 0.x 次版本不兼容变更：consolidator 替换旧的四参数签名为 `run(window: RecollectWindow, reader: CandidateReader, cancel) -> list[RecollectItem]`，新增窗口和候选类型，出处由本体核对；core: 标签保留给本体。
- 记忆库模式版本加一，新增回想进度与淡化状态表，并提供 A3.3 库迁移及旧快照回归。
- 导出格式版本加一，增加加密的淡化状态，继续支持旧包；回想进度不导出。具体表结构与版本编码在 ADR 记录。
- 回想、印象、软遗忘、黑话、读取降级与重复合并遵循 memory-recall-spec；只处理新对话，不回溯账本。

## 0.6.0（A3.3，待验收）

- SDK 0.x 次版本不兼容变更：导入器返回 `ImportCandidate`，替代可携带可信字段的 `MemoryRecord`；候选字段和账号引用编码见 ADR 0008。官方插件的 SDK 范围同步为 `>=0.6,<0.7`。

- 第一条记录或首次导入确定 companion_uid，之后不变；空库无 UID。导入仅支持搬回自己的记忆，不支持外来伴侣；空库 new 需确认并沿用包的 UID。
- 从零开始，无预置记忆；投影为空时注入固定说明，空库不能导出。
- memory.importer 改为输出平台账号/会话引用和可信程度提议，由本体映射、用户确认可信提议；不能直接填写可信字段。仅支持空库和同一来源未被写入的试导入例外（memory-spec §9.4）。
- 用户确认的 restore、撤销导入、冲突选择及导入器再次导入可恢复目标可信程度，计划单列降低项；聊天和插件操作只升不降。

- MemoryRecord 新增本体填写的 basis、origin_conversation_id；旧格式读取按 write_mode 推导可信程度，未知来源为 null。写入忽略外部可信字段，插件只能修改或撤销 observed 记录；owner_confirmed、owner_stated 只读。
- 新增兼容扩展 memory.reranker，候选由本体投影后传入。
- 语义路新增 `memory.semantic_min_similarity`（默认 0.5）；向量缓存身份包含版本、维度与配置指纹；一次回复内记忆编号稳定，搬家保留修订来源元数据。
- 新增 memory 的核心/检索预算、召回条数、重排候选数、写入次数、泄漏片段阈值、embedder/reranker 配置。契约见 memory-spec §10。
- A3.3 覆盖当场记、存储与投影、检索、加密导入导出；回想、群友印象和软遗忘等拆至 A3.4。

## 0.5.0（A3.2，待验收）

- 新增对话编排、串行工具循环、人设与能力上下文、边界暂停、出站改写检查及主动话题；接入统一账本、交付和取消，全部使用离线假后端验收。

- `ContextRequest.actor` 改为可空，主动话题传 `None`；上下文插件需处理没有请求人的情况。普通回复仍传入发送者。场景与记忆权限规则不变（只读技术澄清，agent-spec §15.4）。

- **SDK 不兼容变更（Issue #22，用户确认）**：`proactive.submit` 改为仅关键字的 `topic` / `material` 或 `parts` 两种提交方式，返回 `trace_id`。文字由模型生成，可选择不发；直接发送只允许表情和媒体，暂不提供能力。详见 agent-spec §15。

- **SDK 不兼容变更**：工具名不能以 `core_` 开头，该前缀保留给本体工具；清单校验拒绝此前缀（`agent-spec.md` §3.3 / §14）。

## 0.4.0（A3.1，待验收）

- **SDK 不兼容变更（Issue #17，用户确认）**：`schedule.every` 仅接受周、日、时、分、秒的固定时长，拒绝月、年（包括混合和小数形式）以及总时长为零的值。一天按 24 小时、一周按 7 天在 UTC 上换算。`every` 与 `days` 同时出现时一律拒绝（包括空列表）；`at` 省略 `days` 或给出空列表都表示每天。清单和 SDK 校验保持一致，依据 kernel-spec §9。
- `EventEnvelope` 新增 `dedupable: bool`，默认 `true`；不可防重事件只能观察，不触发任务或回复。
- 工具清单新增可选正整数秒 `timeout_s`，参数 Schema 支持 `x-clytie-sensitive` 注解。
- 明确 `ChannelFeatures.media_limits` 的媒体类型、`max_bytes`、`formats` 编码，未列出的类型视为不支持。
- `DeliveryIntent.replaces_emoji` 和 `ChannelFeatures.supports_react_remove` 支持任务状态表情替换。
- 新增统一账本、有限交付重试、取消、事件总线、模拟时钟调度、只读任务查询及加密迁移失败现场；插件版本短锁改为注入时钟异步等待。
- SDK 类型、清单 Schema、参考插件兼容范围与契约测试同步到 0.4。

## 0.3.0（A2）

- 插件宿主、四个参考插件、确定的官方索引、加密升级快照。
- 就地数据迁移采用只读计划与确认；宿主不安装或交换代码。失败保留故障目录、恢复私有状态并保持停用，status 提醒和确认清理可用。
- 修复调用生命周期、平台迁移第四层配置、普通插件回滚配置冻结、ctx 内部引用泄漏，以及取消时跳过恢复的问题。
- **SDK 不兼容变更（用户确认）**：MemoryView.search 删除 scene 参数，场景由宿主绑定。新增仅写入的 MemoryWriter 协议；只有同时具备读写权限时才提供 revise/retract。私密读取遵循 memory.private_scenes。
- SDK.testing 的假上下文和契约同步更新；参考插件声明兼容 `>=0.3,<0.4`。

## SDK 0.2.0

以下为已由用户合并验收的 A1 规格补齐记录。

- 插件改为无参数构造及 `start(ctx)` / `stop()`；通过清单中实例方法的 factory/handler 装配。参考插件和测试同步迁移。
- 补全 CandidateReader、ApiClient、上下文服务协议及离线假实现、契约检查。资产读取始终存在，写入改为按权限出现的 `asset_writer`。
- 通知、请求、本体事件和任务摘要使用明确的数据模型；`task_completed` 改为接收 `TaskSummary`。定时星期使用 ISO 编号；声明包含 handler。
- 新增二进制 HTTP/进程结果，JSON 使用标准 Base64。进程输出受总字节数上限约束，截断标志显式记录。
- 能力取消契约接受取消异常或 `ToolResult(status="cancelled")`；宿主转换、宽限与截止执行仍属于 A3。
- 配置新增账号引用、边界及上下文默认值；模型和每个平台账号的内联配置作为第四层覆盖，并报告错误来源。

不兼容点：旧插件入口、无结构通知/任务摘要、未编码的模型与平台贡献点，以及用原始账号替代 `channels[].account` 引用的配置需要更新。示例已同步。


Issue #36（用户已确认）：窗口聊天原文保持原样，不从撤销记录派生内容或编号；回想窗口只给撤销条数。只有 memory.embedder 指定的向量模型可为本次比对接收撤销原文：优先复用同一 embedder_id 缓存，没有时临时计算，不落库、不缓存、不记录原文。未配置、出错、超时或候选向量失败时，整段只做规范化相同比对，照常写入并推进进度；status 只显示计数提醒，WARN 每小时最多一次，不使用其他模型身份的向量。


- A3.4 Issue #39：印象/黑话共用检索预算，确认后不淡化且排除核心记忆；新增会话清单与外来会话映射；停用回想后的窗口不补做。
