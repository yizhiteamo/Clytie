# Clytie

Clytie 是可复用的 AI 伴侣框架：本体提供事件、账本、记忆、边界、插件宿主和守护进程；模型、平台、能力和行为通过插件接入。每个伴侣使用独立的配置、人设与记忆。

**开发中。仓库公开不代表 A4.3 最终验收通过。**

`main` 已合入 A1 至 A4.2：SDK、插件宿主、账本与交付、对话、记忆与回想、守护进程、本机 API 和 CLI。A4.3「备份与维护」仍在未合并的 [PR #71](https://github.com/yizhiteamo/Clytie/pull/71) 中，不能将候选能力视为 `main` 已具备。

截至 2026-11-14，候选 `007a5c923115abda62116e9c9a25ac782303a973` 的第 3/3 轮独立代码复审已通过；Linux、最终候选的 Windows/Linux 功能 CI、正式性能与资源验收尚未完成。本机验证和代码复审不替代最终验收，也不构成合并或部署批准。普通功能 CI 已获准启用，结果仍待完成；preparation 和正式测量继续暂停，正式测量及未来测量证据的保存/公开范围仍需另行授权。

范围与验收标准见 [路线图](docs/roadmap.md)，架构入口见 [架构总览](docs/architecture/overview.md)，候选的历史验证与限制见 [固定候选检查点](https://github.com/yizhiteamo/Clytie/blob/007a5c923115abda62116e9c9a25ac782303a973/docs/implementation/a4-3-review-2-followup.md)。该检查点保留第二轮时点，最新第三轮完整结论见 PR #71；不改写历史记录。真实平台和产品模型接入、部署切换仍需后续阶段及用户授权。

伴侣可以把自己发布的公开动态分享到指定的登记群。默认只分享带漫画的动态。配置见 [social-feed 使用说明](plugins/social-feed/README.md)。

即使白天经常聊天，伴侣也可以想起什么就主动找主人聊聊。`proactive-chat` 默认每天在双方醒着时随机安排 5 次机会。正在聊天时会顺延，伴侣也可以决定不说。配置见 [主动私聊使用说明](plugins/proactive-chat/README.md)。

画图、漫画等委托接单后在后台继续，同一会话可以继续聊天。在伴侣配置中，`agent.max_concurrent_chats` 控制同时处理的对话数（默认 3），`tasks.max_concurrent` 控制同时执行的委托数（默认 2）。

## 安装与离线验证

要求 Python 3.10 或更高版本。本机与 CI 使用相同的 `uv.lock`；首次安装依赖需要网络。

```text
python -m pip install uv==0.9.5
uv sync --locked
uv run --no-sync python -m clytie status --home examples/home
uv run --no-sync python -m clytie status --home examples/home --json
uv run --no-sync pytest -n auto --dist loadgroup
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync python scripts/check_architecture.py
uv run --no-sync python scripts/build_catalog.py --check
```

`status` 离线校验配置、插件清单和人设文件存在状态，并读取已有存储状态以汇总记忆、账本及恢复提醒；不启动运行时服务、不导入插件、不读取人设正文、不连接平台或模型。退出码为：有效 `0`，配置错误 `1`，实例目录不存在 `2`。实例目录优先级为 `--home`、`CLYTIE_HOME`、仓库同级目录。

SDK 规格见 [sdk-spec.md](docs/architecture/sdk-spec.md)，配置格式见 [config-spec.md](docs/architecture/config-spec.md)。插件作者可使用 `clytie.sdk.testing` 中的假实现、`MockClock` 和 `assert_*_contract` 函数；完整样例见 [fake-model](plugins/fake-model/README.md) 与 [fake-channel](plugins/fake-channel/README.md)。

## 打开本机管理页面

1. 启动守护进程。它已经运行时跳过这一步。
2. 首次使用时，在同一实例下运行 `clytie admin set-password` 设置管理口令。
3. 运行 `clytie webui open`，用管理口令登录。也可以双击 Windows 的 `scripts/open-webui.cmd`，或在 Linux 上运行 `sh scripts/open-webui.sh`。

在源码环境中，可以把命令开头的 `clytie` 换成 `uv run --no-sync python -m clytie`。指定实例时用 `clytie webui open --home <实例目录>`。守护进程没有运行时，命令提示先启动并返回退出码 3。

网页只在本机开放。关闭浏览器不会停止伴侣。离开共用电脑时请点“退出”。总览可以查看状态和告示牌，在“插件与配置”里可以核对修改并保存。“她的作品”暂时只显示空页。

## 对比缓存前缀

守护进程运行时，用 `clytie cache report --hours 24` 查看首轮请求的首个变化位置。可查最近 1–168 小时。多个伴侣时加 `--companion <cid>`。伴侣停止后也可查看。报告按会话列出整体和相隔 5 分钟以内、5–30 分钟两组的次数、占比、估算重写量和实记命中、写入均值。用量单位为 token，缺数为 `null`。

伴侣配置中，`vision.image_step` 默认取 10 和 `max_images` 的较小值，`vision.max_extra_images` 默认 20。私有分段指纹保存在伴侣的 `logs/prefix/`，由 `context.prefix_trace_days` 控制保留天数，默认 7，设为 0 关闭记录。

## 开发约定

### 命令行使用须知

管理命令通过本机 API 操作实例；先用 `python -m clytie supervisor start` 启动。加上 `--detach` 可在 API 就绪后返回，停止使用 `python -m clytie supervisor stop`。启动脚本只打开前台窗口，不安装服务或开机自启。

管理通行证只允许本机调用，不能代替对当前系统用户的信任。建议用 `python -m clytie admin set-password` 设置管理口令。设置后，CLI 的最危险操作也要求口令；`--yes` 只跳过确认，不能跳过口令。修改口令需要旧口令；忘记时由用户手动删除实例内的 `secrets/admin.json`，程序不会代删。

确认前请阅读目标编号和影响说明。普通关窗会请求安全停止；已接受的记忆管理操作可能仍在安全收尾。请求断线、超时或进程退出不代表操作成功，也不能据此重新执行；保留操作编号并查询状态。全部静默时 CLI 会显示提示。

### 参与贡献

请先阅读[贡献与审查规范](AGENTS.md)。在[路线图](docs/roadmap.md)中查找相关里程碑和验收条件。新功能先确认范围和设计，已有范围内的缺陷修复可直接给出复现用例和修复证据。

在获准使用实例目录的环境中，先读取其中的 `AGENTS.local.md`（如有）。实例目录由 `CLYTIE_HOME` 指定，未设置时为仓库同级的 `Clytie-home/`。部署配置、真实身份、凭据、人设、聊天和记忆都留在实例目录。

离线测试只使用手写的虚构数据、假模型、假平台和模拟时钟。按里程碑分支提交 PR，说明变更范围、验收证据和已知限制。提交前运行下方检查，满足[贡献与审查规范第 4.5 节](AGENTS.md#45-代码审查)的要求后由项目负责人合并。

## 提交检查

完成依赖安装后，必须安装文件和提交说明检查：

```text
uv run --no-sync pre-commit install --install-hooks
uv run --no-sync pre-commit run --all-files
uv run --no-sync python scripts/audit_history.py
```

安装依赖需要网络，扫描本身离线运行。文件、提交说明和历史始终执行通用扫描。无实例且未启用强制私有扫描时，检查会提示跳过私有名单，无需准备空目录或示例名单。

维护者须启用私有扫描，可在当前仓库运行 `git config --local clytie.requirePrivateScan true`，也可设置 `CLYTIE_REQUIRE_PRIVATE_SCAN=1`。设置了 `CLYTIE_HOME` 或检测到默认实例目录时也会强制执行。多个工作树共用仓库开关，独立克隆需单独配置。

需要私有扫描时，在实例目录准备 UTF-8 的 `private-denylist.txt`，每行一个禁止外传的值。名单不得入库。若主工作树和当前工作树同级各有一个不同的 `Clytie-home/`，请用 `CLYTIE_HOME` 明确指定实例目录。无法确定扫描条件或所需名单不可用时检查失败。

通用检查覆盖疑似密钥、账号与邮箱、禁止类别的文件、二进制文件和单文件大小。规则和限制见 [公开仓库的内容规则](docs/architecture/repository.md)。CI 仅运行通用规则，不能代替本机私有检查。

示例账号预留 `1000000000` 至 `1000000099`，只用于手写虚构数据；真实配置即使使用同样的格式，也必须留在实例目录。通用规则允许保留的示例邮箱域和 GitHub noreply 邮箱，私有名单仍会独立检查这些内容。

## 实现边界

SDK 契约与四层配置见 [A1 实现说明](docs/implementation/a1.md)。A2 宿主使用显式注入的时钟和后端，只在测试临时目录验证状态与升级；不会自行连接真实平台、调用模型或弹出通知。参考插件包括 echo-tool、example-behavior、keyword-retriever、desktop-notifier，验收方法见 [A2 实现说明](docs/implementation/a2.md)。

持久记忆、账本、边界流程与调度、守护进程、本机管理 API 和 CLI 已在 `main` 实现；A4.3 的完整备份、恢复及维护能力属于未合并候选，尚未完成最终验收。官方插件同进程运行，ctx 是能力接口裁剪，不能作为运行任意不可信 Python 代码的安全沙箱。

单独记忆包的资产导入继续预留。

## 许可证

[MIT](LICENSE)。

## A4.3 备份与维护（已有实现候选，最终验收未完成）

实现依据见 [backup-spec.md](docs/architecture/backup-spec.md)。在线备份不停止聊天，允许有界写入协调，不承诺零资源影响。实例 backup 配置默认开启，记忆重要修改合并窗口为 5 分钟，每日实例备份默认当地时间 03:00。

常规自动备份目标默认 20 GiB，不是硬磁盘上限：开始前未超额时允许新包使其超额，下次成功生成并校验后才删除最早的可删除旧包。高频记忆最近十二份与日周月层取并集，最低有效点及恢复引用始终受保护；手动包、特殊快照、失败现场和旧实例不被常规预算顺手删除。配置字段、范围及完整示例语义以规格 §6、§12 为准。

实例备份密钥须另外保管，不进入主包或副本；确认保管不等于验证外部副本。完整恢复到新空目标，经校验、明确源停用和用户切换后才允许正常启动，不自动上线或重放任务。旧实例持续登记，默认不删，清理须计划、确认并核验独有数据、密钥和引用。

候选中的维护与备份入口已接线，但尚不可作为已验收的正式备份保障。Windows 本机功能验证、Linux 验证、GitHub 双平台 CI、正式性能和独立审查分别记录；不能把本机通过写成 CI 或里程碑通过。Issue #72、性能证据及后续审查仍待闭合，当前不启动真实部署。
