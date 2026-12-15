# Clytie · 协作约定

Clytie 是一个可复用的 AI 伴侣框架：**本体 + 插件**。本体提供事件、账本、记忆、边界、插件宿主和守护进程；能力、行为、平台、模型等一切可替换的功能都以插件形式接入。同一套代码可以部署多个伴侣：一个实例只运行一个伴侣，每个伴侣有自己的实例、人设、记忆、模型和插件组合（ADR 0066）。

本仓库是**公开的通用框架**，不包含任何具体部署的信息。本文件只写现行规则和文档索引；设计细节在 `docs/`，决策记录在 `docs/adr/`。

---

## 0. 部署专属规则

如果环境变量 `CLYTIE_HOME` 指向的目录中存在 `AGENTS.local.md`，**开始工作前必须先读它**。它包含具体部署的伴侣身份、测试授权、旧系统迁移等私有规则，优先级与本文件相同；两者冲突时停下来报告，不要自行取舍。

私有文件中的任何内容（名字、号码、称呼、聊天、人设）**都不能写进本仓库**，包括代码注释、测试、文档、提交说明和 PR 描述。

## 1. 分工

| 角色 | 职责 |
|---|---|
| 用户 | 决定需求、优先级和所有上线操作；合并 PR、打 tag |
| Claude 设计审查会话 | 范围拆解、需求讨论、架构建议、起草和修改设计文档；正式代码审查（第 4 节）；重大决定交用户确认 |
| Codex 实现会话 | 按批准文档实现、测试、修复和提交；发现实质冲突先报告，不自行改设计、不自行扩大范围 |

设计文档有歧义或缺失时，Codex 实现会话在检查点报告和 PR 描述中列出问题，不要猜。

## 2. 开始工作前要读

1. 本文件，以及 `$CLYTIE_HOME/AGENTS.local.md`（如果存在）
2. `docs/roadmap.md`：当前里程碑的范围和验收标准
3. `docs/architecture/` 下的全部文档
4. 与任务相关的设计文档（见第 6 节）

## 3. 硬性规则

### 3.1 公开仓库的内容
- 仓库只放通用代码、测试、文档和示例。规则见 `docs/architecture/repository.md`。
- 代码、测试、文档中只用逻辑名称（`owner`、`companion_a`、`test_group`）和明显虚构的数据。
- 测试数据只能手写假数据；不能把真实聊天、事件、记忆"脱敏"后放进仓库。
- 提交前必须通过 pre-commit 检查；CI 中再检查一次。提交使用 GitHub noreply 邮箱。
- 发现误提交时立即停止推送并报告用户；不自行改写历史或强制推送。

### 3.2 线上操作
- 未经用户本次明确同意，不连接真实平台账号、不发送消息、不调用线上模型账号。
- 真实测试只发到部署配置中指定的测试会话，并且必须先通过配置中的成员检查；检查失败就不发。
- 不在线上模型账号上跑批量基准或诊断；不为确认"是否空闲"而调用模型。
- 不悄悄更换模型、降低质量或改变费用方案。后端不可用时如实报告。

### 3.3 数据安全
- 禁止批量删除。不使用 `rm -rf`、`Remove-Item -Recurse`、`rd /s`、通配符删除；需要删除时一次删除一个明确路径，大量删除交给用户手动完成。
- 不能用空库或种子数据覆盖记忆库。导入、恢复、迁移之前必须先自动快照。
- 账本：保留收据、防重、取消和恢复；**不重放旧任务**；发送结果未知的消息不补发。

### 3.4 架构边界
- 插件只能 import `clytie.sdk`，不能 import 本体内部模块或其他插件；插件之间只通过声明的服务和事件交互。
- 边界保护、隐私投影、出站检查属于本体，不能做成插件，不能被停用。
- 新功能优先通过已有扩展点实现；确实需要新扩展点时，先修改架构文档并经验收，再改 SDK。
- WebUI 和 CLI 只调用 API；业务逻辑不写在界面里。
- 借鉴 MaiBot（GPL-3.0）只借鉴思路：不打开它的源码，不复制代码或提示词原文。

### 3.5 人设底线
人设可以沉浸，不必主动承认是 AI；但**任何时候都不声称自己是真人**，有人认真需要确认时如实说明。这条由本体保证，人设文件不能覆盖。

## 4. 工作流程

### 4.1 分支与 PR

- 每个里程碑一个分支（如 `m1-sdk`），通过 PR 合并到 `main`。`main` 受保护：只能经 PR 合并、CI 必须通过；审查通过后由用户合并、打 tag。
- 打 tag 的规则（用户已确认，2026-11-17）：每个功能里程碑合并后都打 tag，名字用里程碑编号（如 `b4b`），指向该 PR 的合并提交；纯文档 PR 不打。打 tag 后按 4.6 核对开启的 Issue。
- PR 描述按 `docs/roadmap.md` 的验收清单逐项给出证据（测试名、CI 链接、规格位置）；没做到的如实写明。
- 问题登记到 GitHub Issues（不含私人信息；私有问题记在 `$CLYTIE_HOME` 的私有文档中）。
- 设计变更：先改文档（设计审查会话起草、用户确认），再改代码。

### 4.2 范围与时间盒（用户已确认，2026-11-15）

- **大需求启动前先拆解范围。** 新里程碑、跨模块功能或重大架构调整开始前，由设计审查会话与用户明确目标、本轮实现范围、不做项、关键依赖及验收条件，用户确认后再实施。实现中发现超出范围的新需求，应单独登记并交用户决定，不自动纳入本轮。已批准范围内的常规修复无需重复启动需求讨论。
- 范围文档写明规模预估（预计工作日或提交数）。实际投入超过预估 1.5 倍，或同一个问题连续两个检查点没有解决时，Codex 停止扩展，按 4.4 的格式报告用户和设计审查会话，由用户决定缩小范围、延期还是继续。
- 不为解释偶发、不影响正确性的现象新建测量或诊断框架；登记 Issue，交用户决定。
- 架构阶段不做正式性能测量矩阵。性能只用 CI 中宽松阈值的基准测试守住底线；出现真实性能问题后再单独立项。

### 4.3 文档与记录

- 每个里程碑最多一篇实施记录 `docs/implementation/<里程碑>.md`，只写结论、偏离规格之处、已知限制和遗留 Issue。原始日志、清单、散列等证据放 `.cache/`，不进入 Git。
- ADR 只用于改动公共契约（SDK、扩展点、API）、隐私与权限、数据格式或存储布局的决定；其他技术细节写在 PR 描述中。
- 文档用平实的中文写，一句话说一件事；不为留痕重复记录别处已有的内容。

### 4.4 检查点报告

Codex 向用户报告进度时固定为四项，每项一两句，总共不超过 10 行，细节放链接：

- **完成**：做了什么，对应的提交或 PR
- **卡点**：卡在哪里，已经试过什么
- **下一步**：打算做什么，预计多久
- **需要用户决定**：没有就写"无"

### 4.5 代码审查（用户已确认，2026-11-15）

审查者是 Claude 设计审查会话，按改动风险分级：

| 改动类型 | 审查要求 |
|---|---|
| 纯文档、纯测试、CI 配置 | 通用与私有扫描、CI 通过即可；改动规则或规格的文档仍需用户确认 |
| 产品代码（`src/`、`plugins/`、`schemas/`、依赖） | Claude 正式审查一次，复审只看修复部分 |
| 公共契约、隐私权限、数据迁移、备份恢复 | 同上，并逐项对照规格中的验收清单 |

- 流程：Codex 完成自检、测试、双扫描和 CI 后，报告固定的完整 head，停止修改该分支，由用户交给 Claude 审查。全量 CI 只在 PR 上运行，所以 Codex 先开 draft PR，两个平台都通过后再转为待审并报告 head（用户 2026-12-02 确认）。审查期间必须追加提交时先通知；旧结论只适用于旧 head。
- Claude 只读审查：使用 `gh pr view` / `gh pr diff` 和独立的只读检出，不修改待审分支、不提交、不合并。审查不读取真实实例、记忆、人设和不必要的凭据。
- 报告包含 base/head、结论（通过 / 需要修改 / 需要用户决定）、问题、规格依据、代码位置和未覆盖部分。报告先交用户；双扫描通过后由用户决定是否发布到 PR。
- 收到问题后 Codex 先核实，再按批准规格修复；有异议时保留原问题和证据交 Claude 复核，实质分歧交用户。新需求、架构、公共契约、隐私权限或规格冲突交用户决定。
- 同一 PR 审查三轮仍未通过时，停止并报告用户，由用户决定继续、拆分还是调整范围。
- 合并、打 tag、修改仓库可见性和设置只能由用户完成（明确授权时可代打 tag）。公开前除提交历史外，还要扫描全部 PR 和 Issue 的正文与评论，交用户确认。
- 2026-11-15 之前的审查流程（Codex 原生审查子代理、A4.2 手动审查例外、app-server 隔离方案）及其记录见 `docs/process/history.md`，保持事实原貌；它们不再是现行入口，未经用户授权不得恢复。Issue #59 保持现状。

### 4.6 Issue 的关闭（用户已确认，2026-10-30）

- PR 描述列出本 PR 涉及的所有开启 Issue。能全部解决的写 `Closes #编号`；只解决一部分的，在 Issue 中用勾选框标出已完成的项，写明对应提交，保持开启。
- 关闭条件：Issue 中的每一项都已在 `main` 上完成，并且有可核对的证据（提交、测试名或规格位置）。只存在于 PR 分支、还没合并的不算完成。
- "需要用户决定"类 Issue：用户决定之后，还要等对应的规格或实现合并进 `main`，才能关闭；只是写下决定不算。
- 每个里程碑打 tag 之后，Codex 实现会话逐个只读核对所有开启的 Issue：已完成的，在 Issue 中附上证据后关闭；部分完成的，更新勾选框；无法判断，或者需要用户决定的，不关闭，列出来报告用户。
- 关闭前要确认留言内容不含私人信息（通用扫描和私有名单扫描通过后再发布）。不能为了"清理"而关闭没有完成的 Issue。

## 5. 技术约定

- Python（版本以本机实际可用的为准，在 `pyproject.toml` 中固定下限），src 布局，包名 `clytie`。
- pytest 只扫描 `tests/` 和 `plugins/*/tests/`；代码检查用 ruff。
- 全量离线测试用 `pytest -n auto --dist loadgroup`。
- 离线测试使用假模型、假平台和模拟时钟，不访问网络。
- 文档用中文；代码标识符、文件名、日志字段用英文。
- 路径一律相对于仓库根目录或 `CLYTIE_HOME`，不写死绝对路径。

## 6. 文档索引

| 文档 | 内容 |
|---|---|
| `docs/roadmap.md` | 阶段、里程碑、验收清单 |
| `docs/architecture/overview.md` | 设计原则、分层、本体模块、消息流程、仓库目录 |
| `docs/architecture/sdk.md` | 插件 SDK：接口、数据类型、事件、稳定性与版本策略 |
| `docs/architecture/sdk-spec.md` | SDK 实现规格：字段、取消与时钟协议、扩展点签名、合并规则 |
| `docs/architecture/config-spec.md` | 配置文件、Schema、分层合并、错误报告、A1 的 status 命令 |
| `docs/architecture/plugins.md` | 插件包、清单、扩展点、权限、依赖、生命周期、创意工坊格式 |
| `docs/architecture/plugin-host-spec.md` | A2 宿主内部计划、装配、持久化和索引技术约定 |
| `docs/architecture/kernel-spec.md` | A3.1 账本与交付：状态、防重、重发、取消、调度、查询与场景过滤 |
| `docs/architecture/agent-spec.md` | A3.2 对话主干：工具循环、上下文、能力状态、边界、出站检查 |
| `docs/architecture/memory-spec.md` | A3.3 记忆核心：当场记、投影、检索、加密导出与搬家导入 |
| `docs/architecture/memory-recall-spec.md` | A3.4 回想与印象：回想窗口、出处核对、群友印象、软遗忘与黑话 |
| `docs/architecture/data-and-backup.md` | 实例目录、记忆导入导出、备份与保留策略 |
| `docs/architecture/repository.md` | 公开仓库的内容规则与自动检查 |
| `docs/design/kernel.md` | 统一账本、防重、交付、任务编号、表情回应规则、日志 |
| `docs/design/memory.md` | 记忆模型、可见等级、检索、经历、档案、软遗忘 |
| `docs/design/conversation.md` | 上下文预算、人设分层、群聊行为；多伴侣协作不在本体范围（ADR 0066） |
| `docs/design/boundary.md` | 权限、关系边界保护、保障模式、过滤与出站检查 |
| `docs/architecture/storage-spec.md` | Issue #72：存储 I/O 所有者、事务、容量、捕获、取消及性能验收 |
| `docs/architecture/admission-spec.md` | 会话准入：测试会话、登记会话、owner 在场、静默与出站检查 |
| `docs/architecture/tool-scopes-spec.md` | 工具使用范围：谁在什么会话能用哪个工具 |
| `docs/architecture/smoke-spec.md` | B5 真实冒烟测试工具：测试账号、用例、观察与判定、只读摘要 API |
| `docs/architecture/platform-capabilities-spec.md` | 平台能力的插件化路线：本体与插件的分界、会话服务、能力之间的依赖、能力包、越界代码清理、官方插件仓库 |
| `docs/architecture/vision-spec.md` | B6 看图：取图、附图规则、`core_view_image`、截图文字、后续演进 |
| `docs/architecture/appearance-spec.md` | V2 认出自己的形象：形象资料、导入检查、认图规则、自检、`core_view_appearance` |
| `docs/architecture/chat-behavior-spec.md` | B7 群聊行为：被叫到的标记、轻量判断、群聊安全带、接着聊、`chat-timing` 与 `reply-form` 插件、B7e 群聊细节修正、B22 群里决定不说和资料不主动重提 |
| `docs/architecture/web-images-spec.md` | B17 读网页时看图：资料带图（SDK 0.31）、本体核验与附图、之后只留编号、`web-tools` 的预览信息和取图、以后的浏览器兜底和网站账号 |
| `docs/architecture/content-spec.md` | B9 内容来源：`web-tools` 插件（搜索、读网页）、轻量能力、只访问公网、资料保留，B9b 和看视频的方向 |
| `docs/architecture/comic-spec.md` | C 漫画工具与漫画简报：`comic-maker` 插件、角色表、字体库、`appearance.read`、能力之间的服务调用 |
| `docs/architecture/comic-theater-spec.md` | C3 漫画小剧场：每格大小和版式说明、连载与归属、角色的性格和关系、她自己起意画小剧场；C3b 舞台设定；C3c 小剧场主线 |
| `docs/architecture/background-tasks-spec.md` | B18 委托期间照常聊天：对话名额和委托名额、进行中的委托、做完时补上期间的消息、发送不交错、排队消息合并 |
| `docs/architecture/proactive-spec.md` | B8 主动私聊与睡眠作息：`proactive-chat` 插件、主动开口使用能力、暂停主动聊天、B8b 已确认的方向；B8c 想起来就说、离线时不反复提交 |
| `docs/architecture/prompt-cache-spec.md` | B13 让提示缓存生效：装配顺序、聊天记录窗口按段推进、写法稳定、工具列表稳定、缓存断点、`openai-api` 的 `prompt_cache`；B13b 附图按段让位、前缀指纹和对比报告 |
| `docs/architecture/feed-spec.md` | D1 她的动态：平台的发动态能力（SDK 0.32）、在对外场景中写动态、主人让她发和删、最近的动态、`social-feed` 插件；D1b 分享到群、D1c 分享时先说一句 |
| `docs/architecture/speech-style-spec.md` | B16 说话风格：本体的说话规则和开关、主人纠正说法时记下、上线前后的统计 |
| `docs/architecture/task-feedback-spec.md` | B15 看不到任务表情时先说一句：按会话类型声明表情回应、本轮状态提示、接单时发出 |
| `docs/architecture/image-input-spec.md` | V3 插件使用聊天中的图片：`media.inbound.read`、`image_input`、临时引用、需要确认的权限、改图带图；V3b 画到她自己时附上形象参考图；V3c 画形象时的自然遮挡 |
| `docs/architecture/ability-spec.md` | B14 能力感知：清单的 `ability`、本体能力、谁能用、私人能力、"你会做的事"、SDK 版本范围 |
| `docs/architecture/voice-spec.md` | B12 听语音：取语音文件、`transcriber` 扩展点、等转写再处理、占位、本机转写插件 `local-whisper`；B12a 提示词表；B12b 云端转写 `openai-transcribe` 和权限 `audio.upload` |
| `docs/architecture/catch-up-spec.md` | B11 掉线期间的消息补收：什么时候补、怎样判断看过、私聊和群的规则、她怎样回应、补收不到时、平台插件的历史读取；B11b 没发出去的消息和较早的群消息 |
| `docs/architecture/forward-spec.md` | B19 看合并转发和分享卡片：`forward` 消息段（SDK 0.33）、取出转发内容、上下文展开、转发里的图片、分享卡片 |
| `docs/architecture/video-spec.md` | B25 看视频：探测结论、分层、她怎样判断要不要看、B25a 规格（SDK 0.40、`video_reader`、`core_watch_video`、`video.upload`、`openai-video`）；B25b 链接里的视频（SDK 0.42、`video_fetcher`、只访问公网的代理、`link-video`） |
| `docs/architecture/model-outage-spec.md` | B21 模型连不上时的回复：同一次回复中重试、`model_unreachable`、断网期间只提示一次、提示自己写或按人设生成、恢复后补回 |
| `docs/architecture/model-backends-spec.md` | B23 模型后端与命令行入口：用途路由与自动退回、命令行后端 `cli-model`、Codex 预设与 Docker 隔离、试用顺序；B23c 试用的配置、统计和进入下一步的标准；B23d Codex 常驻服务、B23e 按会话保留 |
| `docs/architecture/runtime-services-spec.md` | 阶段二运行时服务：插件凭据、生产 HTTP/WebSocket |
| `docs/architecture/backup-spec.md` | A4.3 备份与维护：在线快照、保留与容量、副本、恢复切换、旧实例与密钥 |
| `docs/architecture/api-spec.md` | A4.2 本机 API、登录、审计、CLI、后台运行与插件路由 |
| `docs/architecture/supervisor-spec.md` | A4.1 守护进程：健康、重启、通知、安全停止、全部静默 |
| `docs/design/supervisor.md` | 守护进程 |
| `docs/architecture/self-config-spec.md` | B20 她自己调整习惯：`core_adjust_setting`、Schema 的 `x-companion`（SDK 0.35）、伴侣配置的 `self_config`、次数和间隔、修改记录和改回；B20b 在插件配置页集中设置 |
| `docs/architecture/webui-spec.md` | U1 WebUI 精简版：页面服务、总览和告示牌、插件与配置、改配置服务、她的作品、插件面板和 `x-ui`（SDK 0.34）、视觉标准；U1c 模型页、`x-ui.model`（SDK 0.37）、轻量判断单独选模型、回复提示 |
| `docs/design/webui-mockup/index.html` | U1 界面样稿（虚构数据），WebUI 的视觉标准 |
| `docs/design/webui.md` | WebUI |
| `docs/design/affect.md` | 情感模块 |
| `docs/design/lessons.md` | 必须防止复发的设计问题 |
| `docs/design/persona-writing.md` | 人设写作指南：写什么、分层和私密段落、说话样例、篇幅、迁移时删掉的旧内容 |
| `docs/plugins/catalog.md` | 预设的官方插件（可调整） |
| `docs/plugins/sleep.md` | 睡眠作息插件（行为插件的参考设计） |
| `docs/plugins/qq-onebot-compat.md` | qq-onebot 的 OneBot 兼容契约：参考资料范围、标准之外的扩展、收据与返回码 |
| `docs/plugins/openai-api-responses.md` | openai-api 的 Responses 模式：请求与响应转换、推理连续性、验收 |
| `docs/adr/` | 决策记录 |
| `docs/process/history.md` | 2026-11-15 之前的审查流程原文（历史，非现行规则） |
