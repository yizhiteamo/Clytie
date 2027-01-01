# 本机管理接口实现规格（A4.2：API、登录、审计、CLI、后台运行、插件路由）

本文件是 roadmap A4.2 的实现契约。A4.1 的进程、停止、静默规则见 `supervisor-spec.md`，本文件为它们加上管理入口；Issue #57 已确认的独立管理工作进程及其停止例外见第 4.3a 节。普通伴侣子进程的停止期限与迁移保护不变。

用户已确认（2026-10-31）：

- **E3、E4**：命令行自动登录，网页用口令登录；守护进程没有运行时，管理命令提示先启动。
- **F1**：A4.2 支持启用、停用和卸载插件，并写回配置文件。
- **F2**：命令行窗口作为调试模式。A4.2 的双击脚本暂时打开前端窗口；WebUI 完成后，日常方式改为后台启动并打开网页。
- **F3**：登录自动续期；最危险的几项操作需要重新输入口令。
- **F4**：静默的开启和解除都要确认，并且显眼地显示静默状态。

全部验收离线完成：临时实例、假插件、假平台、假模型、MockClock，加上真实本机回环地址的测试。不连接真实账号，不调用线上模型。

## 0. 原则

- **只在本机**：只监听 `127.0.0.1`，不提供修改地址的配置，不提供局域网或外网访问。
- **一条路**：所有管理操作都通过 API 完成。CLI 是 API 的客户端，以后的 WebUI 也是。业务规则只写在 API 层，CLI 只负责参数、交互和显示。
- **会改变东西的操作都写审计**；审计、日志和错误信息中不出现口令、通行证、密钥或私密原文。
- **凭据只显示状态，不显示内容**。

## 1. 服务

- API 服务运行在守护进程里，随守护进程启动和停止。端口取 `api.port`，默认 `8765`。
- **默认端口被占用时自动顺延**：没有在配置里写 `api.port` 时，从默认端口开始，依次尝试后面的 9 个端口，用第一个能绑定的。实际使用的端口写进 `run/api.json`，CLI 和以后的 WebUI 启动脚本都从这里读取，所以端口变了也不影响使用；`status` 显示实际端口。主人在配置里明确写了 `api.port` 时，只用这一个端口，不顺延。
- 默认端口选在 1024–9999 之间：这一段不在 Windows 和 Linux 默认的临时端口范围内，不会和本机程序向外连接时临时占用的端口冲突。
- 端口（包括顺延的全部候选）都不可用，或者服务启动失败时：
  - 前端窗口模式：守护进程照常运行，前端显示"管理接口未启动：<原因码>"，`status` 和健康汇总里有提醒。这时只能通过前端窗口停止。
  - 后台模式（第 6 节）：**拒绝启动**，因为没有接口就无法停止它。
- 服务就绪后写入 `run/api.json`：`{port, pid, started_at}`，原子替换写入。CLI 通过它找到端口。
- U1a 的 `GET /` 和 `GET /ui/<文件>` 只返回公开的静态页面和资源。两者都检查 Host 和 Origin，文件限制和安全头见 webui-spec §3。
- 管理接口以 `/api/v1/` 开头，请求和响应都是 JSON。响应格式统一：
  - 成功：`{"ok": true, "result": ...}`；
  - 失败：`{"ok": false, "error": {"code": str, "message": str}}`。`message` 是给人看的固定说明，不包含原文或凭据。
- 技术实现（HTTP 库、异步框架）由实现者选择并写 ADR，遵守 ADR 0003 的依赖规则。

## 2. 登录

### 2.1 CLI 通行证

- 守护进程每次启动时，生成新的随机通行证（至少 32 字节，加密安全），写入 `run/api-token`，只有当前系统用户可读（Linux 权限 0600；Windows 位于用户自己的实例目录，不放宽权限）。
- CLI 读取这个文件，把它放进标准的 `Authorization` 请求头（Bearer 方案）访问。比较时使用常数时间比较。
- 守护进程停止后，旧通行证立即失效：服务只认这次启动时内存中的值，不需要删除文件。
- 通行证只证明"请求来自这台电脑上的当前系统用户"，所以 CLI 登录不需要口令；最危险的几项操作仍按第 2.3 节要求口令。

### 2.2 管理口令与网页登录（用户已确认 F3）

- 管理口令由主人用 CLI 设置：`clytie admin set-password`。命令要求输入两次，不回显。保存在 `secrets/admin.json`，只存加盐的 scrypt 哈希及其参数，不存原文。**不自动生成**。没有设置口令时，网页登录不可用，只能使用 CLI。
- **首次提醒**（用户已确认，2026-10-31）：没有设置口令时，前端窗口启动时显示一行提醒"还没有设置管理口令：网页登录不可用，危险操作没有口令保护。运行 clytie admin set-password 设置"。只提醒，不阻止启动。
- **修改口令**：已经设置过口令时，必须先输入旧口令。
- **忘记口令**：停止守护进程后，由主人手动删除 `secrets/admin.json` 这一个文件，再重新设置。程序不提供绕过旧口令的重置命令，也不替主人删除这个文件。删除后，所有网页会话一并失效（会话随口令一起作废）。
- **管理口令的定位**：它防止误操作和他人顺手操作，**不是**本机数据的加密；本机数据的安全依赖操作系统账户。README 中用一句话说明即可。
- 登录：`POST /api/v1/auth/login`，请求体为 `{password}`。成功后发放会话凭证，放在 Cookie 中，属性为 `HttpOnly`、`SameSite=Strict`、`Path=/api/`，网页脚本读不到。
- **自动续期**：每次使用会话，都把它的到期时间顺延为最后一次使用后 `api.session_idle_days`（默认 30 天）。用着就不会过期，连续 30 天没用才需要重新登录。
- **重启不掉登录**：会话保存在 `secrets/sessions.json`，只存会话标识的哈希、创建时间、最后使用时间和最后一次输入口令的时间，原子替换写入。守护进程重启后会话照常有效。它在 `secrets/` 下，所以不进常规备份；从备份恢复后需要重新登录。
- **失败锁定**：连续 `api.login_lockout.failures`（默认 5）次口令错误后，锁定 `api.login_lockout.seconds`（默认 60）秒，期间登录一律拒绝。成功登录后计数清零。每次失败都写审计，但不记录输入的内容。
- **注销**：`POST /api/v1/auth/logout` 注销当前会话。修改口令，或者执行 `clytie admin logout-all`，会让所有网页会话失效。
- **防跨站**：
  - 请求的 `Host` 必须是 `127.0.0.1:<端口>` 或 `localhost:<端口>`，否则返回 403，`host_rejected`。这一条防止 DNS 重绑定。
  - 带 `Origin` 的请求，`Origin` 必须与上面相同。
  - 用 Cookie 认证的非 GET 请求，必须带请求头 `X-Clytie-CSRF`，值是登录时发给页面的防伪值，否则返回 403，`csrf_rejected`。
  - 用通行证认证的请求不使用 Cookie，不需要防伪值。

### 2.3 再次确认与重新输入口令（用户已确认 F3、F4）

- **确认**：第 4 节中标为"确认"的操作，请求体必须带 `"confirm": true`。没带时返回 428，错误码 `confirmation_required`，`result` 中附一份固定格式的说明，例如"将停止伴侣 companion_a，2 个任务会被取消"，供界面展示后再提交。
  - CLI 先显示这份说明，再问 `y/N`；加 `--yes` 跳过询问。
- **重新输入口令**：第 4 节中标为"口令"的操作，如果是网页会话发起，要求这个会话在最近 `api.reauth_minutes`（默认 15 分钟）内输入过口令；否则返回 401，错误码 `reauth_required`。网页通过 `POST /api/v1/auth/reauth` 提交口令，刷新这个时间，失败同样计入锁定。
  - **CLI 同样要求口令**（用户已确认，2026-10-31）：已经设置管理口令时，用 CLI 通行证发起这几项操作，CLI 会提示输入管理口令（不回显），随请求的 `admin_password` 字段提交，由服务端校验。每次操作都要输入，CLI 不缓存口令。输错计入第 2.2 节的失败锁定。还没有设置口令时，只要求确认，并在确认提示中附一句"建议设置管理口令"。`--yes` 只跳过确认，不跳过口令。
- 需要重新输入口令的操作：记忆恢复（导入的 `restore` 模式）、撤销导入、生成恢复码、卸载插件、修改管理口令，以及 A4.3 的导出备份密钥。

## 3. 审计

- 所有非 GET 请求都写审计，包括被拒绝的（未登录、防伪失败、需要确认、需要口令、权限不足）。另外，登录成功、登录失败和注销也写审计。
- 写入 `supervisor/audit.jsonl`，与 A4.1 共用同一个文件和格式，增加以下字段：
  - `actor`：`cli`、`webui:<会话标识哈希的前 8 位>`、`terminal`、`internal`；
  - `route`、`target`（伴侣 id、插件 id、计划 id 等编号）、`result`（`ok` 或错误码）。
- 不记录请求体中的口令、导出口令、恢复码、通行证，也不记录记忆、聊天等原文。路径参数只记编号。
- 插件的非 GET 路由（第 5 节）由宿主统一写审计，插件自己无法跳过。

## 4. 路由（v1）

"运行中"表示该伴侣的子进程处于 `running` 或 `degraded`。

### 4.1 状态与守护进程

| 方法与路径 | 说明 | 确认 | 口令 |
|---|---|---|---|
| `GET /status` | 健康汇总（supervisor-spec §3.2）、静默状态、提醒、未送达通知的计数 | | |
| `GET /auth/session` | 只接受有效会话 Cookie，返回防伪值 `csrf` 和重新验证的截止时间 `reauth_until`（Unix 秒）。无有效会话或使用通行证时返回 401 | | |
| `GET /board` | 当前待处理事项和最近 24 小时内的消息（webui-spec §4.6） | | |
| `POST /board/dismiss` | `{id}`，只能撤下消息 | | |
| `GET /companions/<cid>/overview` | 人设与形象就绪状态、模型。运行时还返回最近回话时间、当日用量、委托摘要和当日事件 | | |
| `POST /supervisor/stop` | `{task_mode?}`，安全停止整个守护进程（supervisor-spec §6.2）；先返回已受理，停止在后台进行 | 是 | |
| `POST /supervisor/escalate` | 等待模式改为取消模式 | | |
| `POST /supervisor/notify-test` | 通过 `notify.plugins` 发一条固定的测试通知，返回每个通知插件的结果（supervisor-spec §5.5，B10） | | |
| `POST /silence` | `{on: bool}`；返回逐个伴侣的 `confirmed` / `pending_migrating`（supervisor-spec §7） | 是（开启和解除都要） | |
| `POST /companions/<cid>/start` | 启动一个停止中的伴侣；对 `blocked` 和 `restart_stopped` 的伴侣，相当于 supervisor-spec §4.2 的手动重启 | | |
| `POST /companions/<cid>/stop` | `{task_mode?}`，只安全停止这个伴侣；停止后不会被自动重启 | 是 | |
| `POST /companions/<cid>/restart` | 安全停止后再启动 | 是 | |
| `POST /companions/<cid>/proactive` | `{paused: bool}`，暂停或恢复这个伴侣的主动聊天（proactive-spec §5）；伴侣运行中时转交给子进程执行，状态持久保存 | | |

- `GET /status` 中每个伴侣带 `proactive: {paused, since}`（B8a）。
- 静默状态必须显眼（用户已确认 F4）：`GET /status` 的顶层带 `silence: {on, since}`；CLI 在任何命令的输出最前面，都加一行"全部静默中（自某时起）"；前端窗口每 60 秒重复显示一次这行提示。

### 4.2 任务与边界

| 方法与路径 | 说明 | 确认 | 口令 |
|---|---|---|---|
| `GET /companions/<cid>/tasks/<task_id>` | 与现有 `clytie task` 的结果相同；`?full=1` 对应 `--full` | | |
| `GET /companions/<cid>/boundary` | 正在暂停的人：`actor_id`、昵称、暂停到什么时候；不含计数和原文 | | |
| `POST /companions/<cid>/boundary/release` | `{actor_id}`，即 `boundary.release`（agent-spec §7.3）；伴侣运行中时转交给子进程执行 | 是 | |

### 4.2a 形象资料

以下路由位于 `/companions/<cid>/appearance`。编号从 1 开始，以最近显示的清单顺序为准。

| 方法与路径 | 说明 | 确认 | 口令 |
|---|---|---|---|
| `GET` | 返回文字描述是否存在、参考图编号、标签、状态、导入后尺寸和上次自检结果 | | |
| `POST /add` | `{content, label, state?}`。content 为图片字节的 Base64 编码，state 默认为 current | 是 | 是 |
| `POST /edit` | `{number, label?, state?}`。至少提供标签或状态之一 | 是 | 是 |
| `POST /remove` | `{number}`。删除一张参考图并保留清单历史 | 是 | 是 |

API 拒绝文件路径参数。CLI 最多读取 20 MiB 图片。保存前显示目标伴侣、操作、参考图传给模型服务商的用途和重启自检的预计 token 数。估算依据为文字大小和受 `vision.max_images` 限制的附图张数，每张图按约 2,000 token 计（2026-11-21 实测长边 2048 像素的图约 1,900 token，Issue #156），实际用量按模型服务商记录。自检关闭或删除后没有资料时，预计用量为零。保存成功后提示“重启伴侣后生效”。详见 `appearance-spec.md` 第 6、8、9 节。

### 4.3 记忆

| 方法与路径 | 说明 | 确认 | 口令 |
|---|---|---|---|
| `POST /companions/<cid>/memory/export` | 与现有 `memory export` 相同；导出口令属于敏感字段 | | |
| `POST /companions/<cid>/memory/thaw` | `{record_id}` | | |
| `POST /companions/<cid>/memory/recovery-code` | 生成恢复码 | 是 | 是 |
| `POST /companions/<cid>/memory/import/plan` | 与现有 `import plan` 相同，只读，生成计划 | | |
| `GET /memory/import/plans/<plan_id>` | 计划元数据，不含内容 | | |
| `POST /memory/import/plans/<plan_id>/content` | `{passphrase \| recovery_code}`，临时解密显示内容（对应现有 `--show-content`，ADR 0008）；只读，不写入日志 | | |
| `POST /memory/import/apply` | `{plan_id, ...}`；执行导入计划或撤销计划 | 是 | `restore` 模式的导入计划和撤销计划 |
| `POST /companions/<cid>/memory/import/undo` | `{import_id}`；只生成撤销计划（`kind = undo`），不执行，与现有 CLI 的两步流程相同 | | |

- **撤销导入分两步**（用户已确认，Issue #56 U2）：`undo` 路由只生成计划，真正的撤销在 `apply` 中执行，确认和口令都在 `apply` 这一步要求。是否需要口令由服务端读取已保存计划的 `kind` 和 `mode` 决定，不信任客户端声明的类型。

- **在哪里执行**：伴侣运行中时，请求转交给那个伴侣的子进程，由它用自己持有的记忆库执行，不与它争抢锁；伴侣停止时，交给独立管理工作进程，用同一组 `MemoryAPI` 函数和业务校验执行；守护进程只协调、跟踪与查询，不执行同步记忆操作。要求伴侣已停止的操作（`restore`，以及按 memory-spec §9.3 执行撤销导入），在运行中时返回 409，错误码 `companion_running`，提示先停止这个伴侣（用户已确认，Issue #56 U1）。`new`、`merge` 模式在运行中由子进程执行。
- 导入导出的规则全部沿用 memory-spec 和 ADR 0007、0008，本文件不改变。

### 4.3a 管理操作的停止与中断恢复（用户已确认，Issue #57）

#### 执行与跟踪

- 同一伴侣的记忆管理操作串行执行；占用时立即返回 `management_busy`，不排队。已接受请求有稳定的 `operation_id`；同一编号重复查询或请求不会再次写入，编号对应的操作不允许更换。运行中仍转交伴侣子进程，停止时使用独立管理工作进程；两条路径复用 MemoryAPI 及原有导入、可信程度、权限校验。restore 与撤销导入仍受第 4.3 节的停止限制。
- 接受操作后先持久记录，再启动执行；跟踪任务独立于 HTTP 请求。HTTP 超时、断线、服务器关闭都不代表业务取消、回滚或成功。超时结果携带操作编号；`GET /companions/<cid>/memory/operations/<operation_id>` 查询阶段、结果码、提交状态和结果送达状态。查询不返回口令、恢复码、密钥或记忆正文。
- 操作记录位于 `companions/<cid>/management/operations/`；记录编号、类型、阶段、执行者进程标识与创建时间、必要的提交证据及明确临时产物。公开状态、审计、错误只含编号、阶段和固定原因码。敏感输入仅经私有进程通道传递，不落入操作记录、命令行或日志。
- 工作进程或未解决的恢复状态存在时拒绝启动该伴侣。检查与启动、管理接受共享跨进程互斥，不能先检查再无锁启动。锁文件保留持有者信息，不只凭 PID 判断身份，也不通过删除锁文件抢占。

#### 停止

- 关窗和前端 EOF 按取消模式开始停止；API stop 按指定模式。进入停止后拒绝新管理操作，已接受的仍被跟踪。其他伴侣并行停止，不等待某个管理操作先完成。
- wait 等待当前管理操作完成；escalate 转为协作取消，安全检查点响应。取消模式从首次进入时计时，重复 stop/escalate 不重置。
- 管理工作进程使用 `supervisor.stop.timeout_seconds`（默认 120 秒）作为“仍在收尾”的提醒阈值，不是自动强杀期限。达到阈值仍如实显示阶段与正在收尾，不声称已停止；不得仅因到时强杀修改数据的工作进程。无操作时正常清理后立即退出，提前完成则提前退出。
- 普通伴侣子进程的总超时和既有迁移保护仍按 supervisor-spec；本例外不扩大为所有子进程都无限等待。管理工作进程不依赖前端存在才能完成必要收尾，也不保证强杀时能完成。

#### 分阶段收尾与提交证据

所有操作在安全检查点检查取消。持久阶段必须先于对应不可逆动作落盘。取消不覆盖已经提交的结果；无法确定结果时报告待核验，不能报告未执行。数据库提交证据与业务写入置于同一事务；文件先写明确临时文件、校验，再原子发布。数据库与文件组合操作按下表顺序处理，不能只依赖 SQLite 事务。

| 操作 | 取消点与提交点 | 持久记录与启动核验 |
|---|---|---|
| 导入计划、撤销计划、计划内容预览 | 读取、解密、导入器准备阶段可取消；计划校验后原子写入才算计划完成；内容预览不持久保存原文 | 记录准备阶段、计划编号与校验信息；中断后只清理记录中的临时产物，不重跑导入器；完整计划可查询，预览未送达不假称已展示 |
| 导入 apply（new/merge）、restore、撤销导入 apply | 快照完整写入并校验后才能修改；事务提交前取消则回滚；已进入必要提交或恢复阶段则先完成；提交证据与修改同一事务提交 | 记录快照校验、事务阶段及提交证据；先核验数据库和快照，有提交证据保留结果，无提交证据核验事务回滚；文件组合修改须核对各文件发布状态；不完整快照不登记有效，不重做原操作 |
| 导出 | 准备与加密阶段可取消；完整临时产物校验后原子发布是文件提交点；提交后保留成果 | 发布前记录目标、临时文件和校验信息；重启核验明确文件是否完整发布，未发布的不算成果；如果同时生成恢复公钥，先记录公钥变更与产物状态，按既定顺序完成或恢复，不因响应丢失再导出 |
| 解冻 | 更新及提交证据在同一事务；提交前取消回滚，提交后保留 | 查询同一事务内证据并核验数据库；不重复执行解冻，不把响应丢失报成没有修改 |
| 生成恢复码（含首次导出附带生成） | 准备阶段可取消；进入公钥替换和审计提交阶段后完成必要提交或恢复；原恢复码继续按既有轮换规则失效 | 先记录旧/新公钥校验与提交阶段，再替换公钥、提交审计；恢复核验公钥与审计是否一致，不能覆盖其他已完成操作的公钥；恢复码原文永不持久化，生成成功但未确认送达单独显示，不自动再生成、轮换或声称已展示 |

- 结果查询区分未提交、已提交、待核验、恢复受阻及送达未确认。恢复码或预览原文只通过当次响应交付，不通过历史结果查询恢复。进程退出码、请求失败和响应丢失都不是操作成功或可以重做的证据。
- 下次启动先核对操作记录、进程身份、OS 锁、事务与文件状态。旧工作进程仍活着并持锁时，不创建第二个写入者；进程已终止才按记录核验。覆盖只杀工作进程、只杀守护进程、杀整个进程树，不依赖 finally 执行。
- 恢复仅执行预先规定的完整性核验、事务回滚、明确临时产物逐个清理和必要提交/恢复收尾，绝不重放原始导入、restore、撤销或其他管理操作。无法确认或恢复失败时持久标记 `management_recovery_blocked`，保留证据，status 提醒并拒绝加载半完成数据或空库；只阻止受影响伴侣。

### 4.4 插件（用户已确认 F1）

| 方法与路径 | 说明 | 确认 | 口令 |
|---|---|---|---|
| `GET /companions/<cid>/plugins` | 插件列表：id、版本、启用状态、启动失败原因码 | | |
| `GET /companions/<cid>/plugins?detail=1` | 清单、权限状态、能力、服务、配置可编辑性和一层关系。伴侣停止时也可查看 | | |
| `GET /companions/<cid>/config/plugins/<pid>` | 配置 Schema、各层及生效值、来源、只读原因和最近五次修改。`bindings` 按绑定顺序给出序号、角色、生效值和各项来源，不含账号或账号逻辑名 | | |
| `POST /companions/<cid>/config/plugins/<pid>/plan` | `{changes, reset}`，路径为相对配置根的 JSON Pointer。校验后返回十分钟有效的计划、差异和生效方式 | | |
| `POST /companions/<cid>/config/apply` | `{plan_id}`，核对文件版本、留副本、写回、按需热加载并记录结果（webui-spec §8） | | |
| `POST /companions/<cid>/plugins/plan` | `{op: enable \| disable \| uninstall \| approve, target, restore_cascaded?}`，调用插件宿主的 `plan_*`，返回只读计划。`approve` 列出插件申请、还没确认的需要确认的权限（image-input-spec §6.3，2026-12-02） | | |
| `POST /companions/<cid>/plugins/apply` | `{plan_id}`，调用宿主的 `apply` | 停用、卸载、确认权限，以及启用带有需要确认的权限的插件时要确认 | 卸载要口令；确认权限在已设置管理口令时要口令 |

- 普通插件列表和插件启停、卸载、确认权限要求该伴侣正在运行，否则返回 409，错误码 `companion_not_running`。宿主计划过期时返回 409 `plan_stale`。
- U1a 的插件详情和配置路由也可在伴侣停止时使用。配置计划过期返回 409 `plan_expired`，文件变更返回 409 `plan_stale`。配置值只进修改记录和配置副本，审计记录插件编号与改动路径。
- **卸载与其他伴侣**（用户已确认，Issue #56 U4）：卸载是实例级的，由守护进程协调。
  - 其他**运行中**的伴侣仍启用这个插件时，按 plugin-host-spec §2 要求先确认它们的停用计划。
  - 其他**已停止**、但配置中仍启用这个插件的伴侣，不阻止卸载，也不修改它们的配置；卸载计划和确认说明中逐个列出这些伴侣，写明"下次启动时这个插件不会加载"。它们下次启动时，按插件已卸载处理并在 `status` 中提醒。
  - 例外：如果这个插件是某个已停止伴侣的**必需插件**（它的平台或模型插件），拒绝卸载，返回 409，错误码 `required_by_stopped_companion`，列出伴侣编号。否则那个伴侣下次会因缺少必需插件而无法启动。
- **写回配置**：`apply` 成功后，守护进程把宿主返回的 `patch` 写回 `companions/<cid>/companion.yaml`：
  - 必须保留文件中没有改动部分的注释、键的顺序和格式。实现可以选用支持保留注释的 YAML 库，写 ADR 说明。文件中用了无法安全保留的写法（例如锚点、合并键）时，**不写入**，返回 `config_not_writable`，并告诉主人需要手动修改哪一项。
  - 写入前先把旧文件复制到 `companions/<cid>/config-history/companion.yaml.<时间>`，然后原子替换。`config-history/` 只保留最近 10 份，更早的逐个删除明确的文件。
  - 写入后，重新按配置校验一次。校验失败时立即用刚才的副本还原，返回 `config_invalid_after_write`。
  - 启用插件时，先用写回后的候选配置校验一次，再交给宿主 `apply`。不通过时返回 `config_invalid`（400），列出文件、字段位置和错误码，不应用、不写入。文件中还没有这个插件时，写入 `enabled` 和 `config: {}`（实现时补充，PR #256）。
  - 运行时已经生效、但写回失败时，返回错误码 `applied_not_saved`，说明"已生效，但没有保存，下次启动会恢复原状"，并在 `status` 中提醒，直到下一次成功写入或伴侣重启。
- 需要重启才能生效的插件（不支持热加载），按宿主的 `restart_required` 返回，由主人决定何时重启伴侣。

For [ordinary startup failures](plugin-host-spec.md#21-plugin-startup-failures-and-explicit-disablement), live `enabled` describes availability. A confirmed disable can change the saved selection without stopping an instance. Show the affected target in `steps`, keep `stopped` empty in this case and save the returned nonempty `patch`. The CLI uses this same plan and confirmation.

### 4.5 管理口令

| 方法与路径 | 说明 | 确认 | 口令 |
|---|---|---|---|
| `POST /admin/password` | `{old_password?, new_password}`；已经设置过口令时必须提供正确的旧口令（CLI 和网页都一样）；成功后所有网页会话失效 | | 是（旧口令） |
| `POST /admin/logout-all` | 使所有网页会话失效 | 是 | |

## 5. 插件提供的路由与面板

- 清单中的 `api_routes` 实际挂在 `/api/v1/companions/<cid>/plugins/<pid>/` 之下：清单里写的 `/plugins/<pid>/<子路径>` 对应 `.../plugins/<pid>/<子路径>`。sdk-spec 中"路径固定在 `/plugins/<id>/` 下"的含义保持不变，只是对外再加上伴侣前缀。
- 请求转交给该伴侣的子进程，由宿主调用插件的 `handler`。处理函数的签名是 `async (request: {method, subpath, query, json}) -> {status, json}`，宿主为它加 10 秒超时，响应大小上限 1 MB。
- 登录、防伪、确认的规则与本体路由相同。非 GET 路由必须在清单中声明 `audit: true`，宿主写审计。SDK 0.20 起，路由可以在清单中声明 `confirm: true` 和可选的 `admin_password: true`，宿主按第 2.3 节执行；没有声明的路由仍然不能作为"确认"或"口令"级操作使用（comic-spec §8.4）。
- 插件导入大文件走本体的临时上传区：`POST /companions/<cid>/uploads`、`PUT .../uploads/<id>/<序号>`、`POST .../uploads/<id>/complete`，每块最多 768 KiB 原始字节，上传编号 10 分钟有效，只交给声明了 `uploads` 的指定插件（comic-spec §8.4）。
- 伴侣没有运行，或者插件没有启用时，返回 404，错误码 `plugin_unavailable`。
- `webui_panels` 的 `data_route` 必须是同一个插件的 GET 路由（现有校验）。A4.2 提供 `GET /companions/<cid>/panels`，返回声明了的面板列表；页面的渲染在阶段三实现。U1 增加面板的 `placement` 和三种新的 `kind`，数据格式由宿主校验（webui-spec §9.2）。`/panels` 是本体路由：U1b 起，伴侣没有运行时返回 409 `companion_not_running`（原为 404 `plugin_unavailable`）；上面的 404 只用于插件自己的路由，包括面板的 `data_route`。
- **插件的 CLI 命令**：`cli_commands` 挂在 `clytie plugin <pid> <命令名>` 之下。只允许加载至少在一个伴侣配置中启用、且没有被卸载的插件（用户已确认，Issue #56 U3）；其他插件的命令不出现在帮助中，调用时以退出码 2 报"插件未启用"。CLI 进程加载插件的清单和模块，只把绑定了 CLI 通行证的 `ApiClient` 交给 `run`，不提供 `ctx`。插件只能通过 API 做事。

## 6. CLI

### 6.1 命令

| 命令 | 对应 |
|---|---|
| `clytie supervisor start [--detach]` | 前端窗口模式（A4.1），或后台模式（第 6.2 节） |
| `clytie webui open` | 从 `run/api.json` 读取端口，打开本机管理页面。未运行时退出码为 3 |
| `clytie supervisor stop [--wait-tasks] [--yes]` | `POST /supervisor/stop` |
| `clytie supervisor status [--json]` | 运行中时调用 `GET /status`，没有运行时读取 `run/health.json`（A4.1 行为） |
| `clytie supervisor silence on\|off [--yes]` | `POST /silence` |
| `clytie supervisor notify-test` | `POST /supervisor/notify-test`（B10） |
| `clytie companion start\|stop\|restart <cid> [--yes]` | 第 4.1 节 |
| `clytie companion proactive <cid> pause\|resume\|status` | `POST /companions/<cid>/proactive`；`status` 读 `GET /status` 中这个伴侣的 `proactive` |
| `clytie companion appearance show <cid>` | 第 4.2a 节的 GET |
| `clytie companion appearance add <cid> <file> --label <标签> [--former]` | 第 4.2a 节的 add |
| `clytie companion appearance edit <cid> <编号> [--label <标签>] [--current \| --former]` | 第 4.2a 节的 edit |
| `clytie companion appearance remove <cid> <编号>` | 第 4.2a 节的 remove |
| `clytie boundary list\|release <cid> [<actor_id>] [--yes]` | 第 4.2 节 |
| `clytie memory ...` | 现有子命令保持原有参数和输出，改为调用第 4.3 节的 API |
| `clytie plugin list\|enable\|disable\|uninstall <cid> [<pid>] [--yes]` | 先请求计划并显示，确认后再 apply |
| `clytie admin set-password \| logout-all` | 第 4.5 节 |
| `clytie task <task_id>` | 守护进程运行中时调用 API；没有运行时按 A3.1 的方式只读打开账本（E4 例外） |
| `clytie status` | 离线检查配置，不需要守护进程（E4 例外） |

- **守护进程没有运行时**：除了上表中的 `supervisor start`、`supervisor status`、`task`、`status`，其他命令一律显示"守护进程没有运行，请先运行 clytie supervisor start"，以退出码 3 退出，不自己打开记忆库或账本（E4）。
- 交互式输入的口令（导出口令、管理口令）不回显，不出现在命令行参数中。
- **调试窗口开头的提示**（用户已确认，2026-10-31）：前端窗口启动时，只显示一次："这是调试模式窗口。命令行操作会直接作用于伴侣的数据，请确认了解每条命令的作用后再执行。关闭这个窗口会安全停止所有伴侣。"它取代 supervisor-spec §1 中原有的单行提示。
- **确认提示写清后果**：第 2.3 节的说明必须写出这次操作的对象和影响，例如"将撤销导入 <编号>，影响 N 条记忆；此操作会写入审计"，不能只问"确定吗"。
- **README**：新增"命令行使用须知"一节，说明哪些操作需要确认、哪些需要口令，以及管理口令的定位（第 2.2 节，一句话带过）。
- 退出码：0 成功；1 操作失败；2 参数错误；3 守护进程没有运行；4 被拒绝（需要确认却没有确认、权限不足）。

### 6.2 后台运行（`--detach`）

- `supervisor start --detach` 以脱离控制台的方式启动守护进程，不显示前端窗口，最多等待 30 秒，直到 API 就绪（`run/api.json` 出现并且 `GET /status` 成功）。之后显示"已在后台运行，用 clytie supervisor stop 停止"，以退出码 0 退出。超时或 API 启动失败时，让刚启动的守护进程安全停止，显示原因，以非 0 退出码退出。
- 后台模式的日志只写 `logs/supervisor/`。停止只能通过 API（CLI 或以后的 WebUI）。注销和关机仍按 supervisor-spec §1 的"尽力停止"处理。
- 已经有守护进程在运行时（不管哪种模式），报"已在运行"并退出，不启动第二个。

### 6.3 双击启动脚本（用户已确认 F2）

- 仓库提供 `scripts/start-clytie.cmd`（Windows）和 `scripts/start-clytie.sh`（Linux）。脚本的作用是：切换到 UTF-8 输出，优先使用仓库内的 `.venv` 中的 Python，运行 `python -m clytie supervisor start`，打开前端窗口。
- 脚本不创建快捷方式、计划任务或系统服务，也不修改系统设置。README 里写明：可以手动把脚本的快捷方式放到桌面。
- WebUI 完成后（阶段三），日常脚本改为"后台启动并打开网页"，命令行窗口作为调试模式保留。到时网页上要有醒目的运行状态和停止按钮，并注明"关闭浏览器不会停止伴侣"。

## 7. 与子进程的转交

- A4.1 的标准输入输出通道增加请求和响应两种消息：
  - `request`：`{id, op, args}`；
  - `response`：`{id, ok, result | error}`。
  
  每个请求都有超时：记忆导出、导入和插件 apply 为 600 秒，其他为 30 秒。超时返回 504，错误码 `companion_timeout`，但不终止子进程。
- A4.1 §2 中"通道消息不含原文"的规则，在这里有一个限定的例外：主人通过 API 明确请求显示的内容（例如临时解密显示的导入内容、导出结果的路径），可以出现在对应的 `response` 中。这些内容不写入日志和审计，也不出现在心跳里。请求中的敏感字段（口令、恢复码）同样不记录。
- 子进程处于 `migrating`、`starting` 或 `stopping` 时，转交的请求返回 409，错误码 `companion_busy`。

## 8. 配置

全局配置新增以下字段，都可以省略：

| 字段 | 类型（默认值） |
|---|---|
| `api.port` | 整数，1024 起的有效 TCP 端口号（8765） |
| `api.session_idle_days` | 整数 1–365（30） |
| `api.reauth_minutes` | 整数 1–1440（15） |
| `api.login_lockout.failures` | 整数 3–20（5） |
| `api.login_lockout.seconds` | 整数 10–3600（60） |

## 9. 数据

| 路径 | 内容 | 备份 |
|---|---|---|
| `run/api.json` | 端口、pid、启动时间 | 否 |
| `run/api-token` | 这次启动的 CLI 通行证 | 否 |
| `secrets/admin.json` | 管理口令的 scrypt 哈希及参数 | 否（凭据） |
| `secrets/sessions.json` | 网页会话（只存标识的哈希） | 否（凭据） |
| `companions/<cid>/config-history/` | 写回配置前的旧文件，最近 10 份 | 是（A4.3） |

## 10. 离线验收

1. **只在本机**：服务只绑定 127.0.0.1；`Host` 是其他值时返回 403；`Origin` 不符时返回 403；配置里没有能改监听地址的字段。
2. **通行证**：没有通行证或通行证错误时返回 401；守护进程重启后，旧通行证失效；使用常数时间比较（检查实现方式）；文件权限在 Linux 上是 0600。
3. **口令与会话**（MockClock）：
   - 口令只以 scrypt 哈希保存；
   - 登录后每次使用都顺延，30 天没用才过期；
   - 守护进程重启后会话仍有效；
   - 连续 5 次错误后锁定 60 秒，到期后可以重试；
   - 修改口令或执行 `logout-all` 后，所有会话失效；
   - Cookie 带 `HttpOnly` 和 `SameSite=Strict`；Cookie 认证的非 GET 请求缺少防伪值时返回 403。
4. **确认与口令**：表中每个标为"确认"的路由，缺少 `confirm` 时都返回 428 和说明；每个标为"口令"的路由，网页会话超过 15 分钟没有输入口令时返回 `reauth_required`；CLI 在设置了口令时同样要求口令（缺少或错误时拒绝，`--yes` 不能跳过），没有设置口令时只要求确认并附建议；口令错误计入锁定。修改口令必须提供正确的旧口令。没有口令时前端窗口显示首次提醒；调试窗口开头的提示只显示一次；确认说明写出对象和影响（逐条断言说明文本包含目标编号）。
5. **审计**：每个非 GET 请求（包括被拒绝的）和登录事件都写审计；用含虚构口令、恢复码和敏感词的请求断言审计、日志和错误信息中都没有这些内容。
6. **守护进程操作**：stop、escalate、silence 与 A4.1 的内部入口行为一致（复用 A4.1 的断言）；静默的开启和解除都要求确认；`GET /status` 和所有 CLI 输出都显示静默提示；单个伴侣的 start、stop、restart 正确，停止后不被自动重启。
7. **记忆**：伴侣运行中时，导出、解冻、导入计划都转交给子进程执行，守护进程不打开记忆库（用锁断言）；停止时由独立管理工作进程执行，守护进程仍能查询状态并协调其他伴侣；`restore` 在运行中返回 `companion_running`；临时解密显示的内容不出现在日志和审计中。
8. **插件**：
   - plan 和 apply 正确；
   - 写回配置时保留注释和键的顺序（用带注释的虚构配置断言前后差异只有目标项）；
   - 写入前有副本，`config-history/` 超过 10 份时逐个删除最旧的；
   - 写后校验失败会还原；
   - 不能安全保留的写法返回 `config_not_writable`；
   - `applied_not_saved` 会有提醒；
   - 伴侣没有运行时返回 `companion_not_running`。
   - Issue #56：卸载时，运行中的其他伴侣需先停用；已停止伴侣不阻止卸载并在说明中列出；是已停止伴侣的必需插件时返回 `required_by_stopped_companion`；两个伴侣跨进程同时启用与卸载时不丢写、无竞态。
7a. **Issue #56 记忆**：运行中撤销导入返回 `companion_running`；`undo` 只生成计划；`apply` 撤销计划时要求确认与口令（由服务端按计划类型判断，伪造类型无效）；`new`、`merge` 运行中由子进程执行。插件 CLI 只加载已启用且未卸载的插件。
9. **插件路由**：挂在伴侣前缀下；非 GET 必须声明 audit 并写审计；超时和响应大小上限生效；插件未启用时返回 404；插件 CLI 命令只能拿到 `ApiClient`。
10. **CLI**：每个管理命令都通过 API 完成（用假 API 服务器断言每条命令对应的请求）；守护进程没有运行时，除了四个例外命令，其他都以退出码 3 退出，并且不打开记忆库或账本；退出码符合第 6.1 节。
11. **后台运行**：`--detach` 等 API 就绪后返回；API 启动失败时守护进程不会留在后台；已经在运行时拒绝；`supervisor stop` 通过 API 安全停止。Windows 和 Linux 都用真实进程做冒烟测试。
12. **转交**：请求超时返回 504，不终止子进程；子进程处于迁移、启动或停止中时返回 `companion_busy`；`response` 之外的通道消息仍然不含原文。
13. **端口占用**：未配置 `api.port` 时，默认端口被占用会顺延到下一个可用端口，`run/api.json` 和 `status` 显示实际端口，CLI 能正常连接；明确配置了 `api.port` 时不顺延；全部候选都不可用时，前端窗口模式下有提醒并继续运行，后台模式下拒绝启动。
14. **启动脚本**：脚本内容只运行 `supervisor start`，不创建快捷方式、计划任务或服务（静态检查脚本文本）。

15. **Issue #57 管理工作进程**：空闲关窗立即完成清理；关窗、API stop、前端 EOF、wait、escalate、重复停止与提醒阈值正确。忽略取消的导入器不阻塞状态查询或其他伴侣停止。同伴侣并发、启动竞争、遗留工作进程持锁均不能产生第二个写入者。覆盖快照生成中断、事务提交前与提交后响应前中断、导出及公钥等非数据库产物边界；分别强杀父进程、工作进程、整个进程树后核验恢复。恢复失败仅阻止对应伴侣，不自动重做操作；提交结果不误报取消，未送达不导致重复执行；状态、审计、错误无敏感内容。时间用 MockClock，Windows/Linux 均使用真实测试进程、临时实例和假后端证明锁与退出行为。

## 11. 需要同步修改的其他文档

| 文档 | 修改 |
|---|---|
| roadmap A4.2 | 范围与验收引用本文件第 10 节 |
| supervisor-spec | §1 后台运行一段指向本文件第 6.2、6.3 节；§1 前台提示改为本文件第 6.1 节的调试窗口提示；§2 加入 `request` / `response` 消息及第 7 节的限定例外 |
| sdk-spec §5、§7.3 | `api_route` 的实际挂载前缀、handler 签名、超时和大小上限；`cli_command` 只拿到 `ApiClient`；路由清单见本文件 |
| config-spec | 第 8 节中的字段 |
| data-and-backup §1 | 第 9 节中的路径 |
| design/webui.md | 原则一节注明登录、确认和口令规则见本文件；静默状态的显眼提示；"关闭浏览器不停止伴侣"的提示 |
| plugin-host-spec | `apply` 返回的 `patch` 由 API 写回配置，写回规则见第 4.4 节 |

## 12. 不在 A4.2 范围

- 完整备份系统、保留策略、副本目录、日志轮转、导出密钥（A4.3）；本里程碑仅实现第 4.3a 节管理操作必需的中断核验与恢复。
- WebUI 页面本身、托盘图标（阶段三）。U1 精简版的页面、新增路由和改配置服务见 `webui-spec.md`。
- 局域网或手机访问（不在计划内）。

## A4.3 备份管理与维护模式（待实现）

以下为已批准的 A4.3 契约，尚未实现、未经验收；完整依据为 `backup-spec.md`，不代表历史里程碑已提供这些能力。

所有路径位于 `/api/v1/backup`；CLI `clytie backup ...` 仅调用 API。

| 路径 / CLI | 行为及保护 |
|---|---|
| GET /status、/list；status、list | 分类别时间、覆盖、占用、缺项、保护阻碍、副本与旧实例，默认不返回私密内容 |
| POST /create；create --scope memory或instance [--companion] | 明确生成 manual 包；返回 operation_id，复用查询/取消，身份去重 |
| GET /operations/<id>；operation <id> | 阶段、提交与校验结果；无密钥或私密内容 |
| POST /operations/<id>/cancel；cancel <id> | 确认；协作取消，不覆盖已提交事实 |
| POST /verify；verify <id> | 独立校验、结果版本和时间，不把模型联网启动当验证 |
| POST /config/plan、/config/apply；config plan/apply | 版本绑定、确认、保留注释，复用 A4.2 配置写回与历史 |
| POST /restore/plan、/restore/apply；restore plan/apply | 源、目标、空间与兼容性计划；跨 home 受管源按 backup-spec §8.7 绑定并确认保护写入；apply 确认及管理口令 |
| GET /plans/<kind>/<plan_id>；plan show <kind> <plan_id> | 恢复预览生命周期、到期时间、关联操作；正常鉴权、不续期 |
| POST /plans/<kind>/<plan_id>/cancel；plan cancel <kind> <plan_id> | 取消未消费预览；鉴权及确认，无额外口令；已接受执行提示原操作编号 |
| POST /restore/source-stopped；restore source-stopped <id> | 目标 maintenance API 登记启动前源停用确认，确认及管理口令；同机源活跃拒绝 |
| POST /restore/acknowledge；restore acknowledge <id> | 正常启动后核验并登记切换完成；确认，不自动改环境变量或启动平台 |
| POST /memory/plan；memory-plan <backup_id> | memory 备份源适配到原记忆计划；跨 home 受管源按 backup-spec §8.7 绑定并确认保护写入；后续沿用原入口与保护 |
| POST /cleanup/plan、/cleanup/apply；cleanup plan/apply | 分类明确的备份/旧实例清理；apply 确认及管理口令，重新核验保护 |
| GET /key/fingerprint；show-key-fingerprint | 只显示指纹/保管确认状态 |
| POST /key/export、/key/verify、/key/acknowledge；export-key、verify-key、acknowledge-key | 导出确认及管理口令；核验不回传密钥；保管声明不等于核验 |

全部非 GET 审计，默认只用逻辑编号/原因码/数量，不把秘密、真实源内容或任意错误原文放入日志。需要展示本机路径时只给已认证管理用户，不传播到外发通知。管理 API 的 plan 根据服务器数据判断保护等级，不能信任客户端声称低风险。
结果至少分开 creation（complete/partial/failed/cancelled）、verification、retention、mirror、restore_readiness；总体成功不能覆盖其中失败。常见原因码含 capture_busy、snapshot_unsupported、snapshot_inconsistent、space_insufficient、retention_protected、mirror_unavailable、mirror_identity_mismatch、restore_incompatible、restore_target_not_empty、restore_recovery_blocked、continuity_unverified。映射沿用 API 的鉴权/确认/冲突规则，ADR 给出完整映射表与 JSON Schema，不用解析自由文本驱动逻辑。

### 维护模式

正常管理继续走 API。旧实例不可启动时，新增显式 `supervisor start --maintenance`：使用用户单独指定的管理 home（通过原 CLYTIE_HOME 选择），只启动本机管理 API，不启动伴侣、平台、插件、自动备份或模型。允许空管理 home，建立最小管理元数据/通行证，不伪造伴侣配置或空记忆。执行 restore apply 的管理目录必须与尚未恢复完成的目标分开。目标已提交 ready_for_switch 后，可以按 §8.4 在目标自身以 maintenance 模式启动 API 完成切换前确认；不能在 incomplete 目标启动任何模式。
这是本里程碑新增的恢复引导模式，不把 CLI 变成绕过 API 的离线业务实现。鉴权、Host/Origin、CSRF、管理口令及停止规则仍与 A4.2 相同；首次没有口令沿用原明确提醒/CLI 确认规则，不声称网页已可登录。恢复源密钥由用户显式提供本机文件路径，后端不记录原文、不通过 URL/CLI 参数接收密钥值，不自动扫描旧私有目录找密钥。

### Issue #64：恢复后的凭据缺项（用户已确认，方案 1A）

`ready_for_switch` 是数据恢复结果，不是普通启动许可。维护模式下的已鉴权 `GET /api/v1/backup/status` 可列出合法凭据缺项并重新进行只读配置校验，分别返回数据恢复状态、缺项与普通启动配置结果；不回传秘密、不加载业务插件、不调用真实平台或模型、不自动启动。显示“数据恢复完成，尚需配置凭据”，不能以单个 ready 状态掩盖配置未通过。
正常启动不新增凭据豁免：全局配置错误仍拒绝整个实例启动，补配后重新校验。恢复校验只接受认证清单与声明式 Schema 精确对应的排除，其他配置错误不能忽略；详见 backup-spec §8.3a。source_stopped 与 switched 的顺序、确认、管理口令、Host/Origin/CSRF 保护不变。

### Issue #66：恢复预览的期限与取消（用户已确认，选项 1）

面向用户称“恢复预览”，内部 plan 保留；不是预约恢复、进程有效期或已恢复目录的有效期。仅完整 instance 恢复与 source_type=backup 的 memory 恢复预览在生成完成后有效 24 小时，不自动续期；重新生成要重新校验。普通记忆包导入/撤销、其他计划原语义不变。
GET /backup/plans/<kind>/<plan_id> 查询状态，POST 同路径 /cancel 鉴权、CSRF及确认后取消未消费预览，不额外要求管理口令。kind 为 instance 或 memory，服务器校验持久来源。过期/取消拒绝新的 apply/内容读取，但已有执行/读取/核验引用不中断。consumed 取消返回 plan_in_use 和原操作编号，不能把取消预览转成取消执行；原执行取消入口与保护不变。
接受执行、到期、取消与轮转须原子协调并持久交接引用；恢复受阻仍需要的源不能因计划期限被删除。状态、幂等、错误码与验收以 backup-spec §8.6、§13 第 16a 项为准。取消不删除源、不撤销恢复，也不改写生成预览的成功事实。

### Issue #67：跨管理目录的源保护（用户已确认，选项 1）

restore/plan 和 memory/plan 使用另一个 home 管理的备份时，用户须明确选择源仓库，提交 source_repository（root、repository_id、backup_id），经服务器核验并 confirm 后，才可写源仓库的保护元数据并读取源包。初次缺少确认/预期仓库身份返回 428 及必要绑定说明，不读取恢复内容。该确认仅授权本次操作及其派生引用，不授权业务数据修改、读取凭据或删除源包；正常鉴权、Host/Origin、CSRF、文件权限均须满足，不提权，不新增登记口令复核，原 apply 口令不变。
源仓库持有唯一权威登记，预览及管理日志仍归发起 home；源在线/离线/重启均依同一持久引用与跨进程锁决定轮转。不能从备份包历史路径推导写权限。A4.3 限同机、可核验身份与锁的本地仓库；只读、不可达、身份不符或登记故障时不开始未受保护的恢复，不退回本地引用，不自动复制。独立副本仅用户显式选择，转出受管源须保护复制过程；详见 backup-spec §8.7。
源与维护 status 显示本方可核验的持有者和待处理原因，失联不得伪装已释放；原 24 小时只限制未消费预览，执行及恢复依赖不自动过期。API 字段、CLI 对应源选择/确认参数和结构化错误映射须写入 ADR 并同步实现文档；验收按 backup-spec §13 第 16b 项，不另建绕过 API 的离线 CLI。

### Issue #68：显式清理候选（用户已确认，选项 1）

cleanup/plan 可接收明确 backup_ids，选择当前管理权限覆盖的常规受管 manual 和日/周/月保留层备份；逐包返回删除后果、保护原因及合格执行集合。cleanup/apply 绑定确认的集合与文件身份，沿用鉴权、确认、管理口令和 CSRF，逐文件重新核验最低三份与源仓库权威引用；发生变化不得强删或替换候选，部分完成如实记录。无需先生成新备份，不修改自动保留配置。外部恢复源的引用登记授权不包含删除权，特殊快照、失败现场、旧实例及记忆导出文件不混入本选择。完整规则与验收见 backup-spec §6.4 及 Issue #68 补充验收。

## Issue #72：存储背压与真实完成（用户已确认）

本体存储使用 storage-spec.md 的有界所有者；普通容量满时，尚未接受的新请求明确返回 storage_busy，不无限排队或暗中重试。已接受的管理/业务操作继续跟踪，必要收尾不能丢失；HTTP 断线、超时和调用方取消不等于线程结束、回滚或提交。原管理鉴权、确认、口令、操作编号与恢复核验不变。

控制查询可显示带观察时点的缓存状态，不冒充最新数据库核验；取消受理与实际结束分开。具体入口的接受点和错误映射须在实现证据中逐项核对，不能假接收后丢弃。原 stopped/online 管理执行位置、单写入者及关闭例外不变。

### Issue #72：跨重启重 I/O 责任（用户已确认）

新控制器开放重 I/O 前核验全实例遗留执行责任，不仅看 pending 或当前伴侣。待核验/未知时明确拒绝冲突新操作，不假接收后丢弃；状态和诊断保持可用。证据更新或执行者退出后支持重新核验，不重做业务。状态显示阻塞操作、固定原因、观察时点和检查步骤，不含内容或异常原文。

原执行者与 recover_only 分立登记，终态不证明资源释放；可靠退出或可信释放且旧资格不可再用，才在跨控制器协调边界解除并审计。数据恢复及受影响伴侣启动限制独立保留。未知/缺失/损坏不静默清除，不增加忽略入口；HTTP 断线、EOF、超时不是解除依据。鉴权、权限、确认和管理口令不变。详细规则及组合验收见 backup-spec 对应章节。
