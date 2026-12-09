# ADR 0059：模型连不上时的回复

状态：已接受（2026-12-09）。规格：model-outage-spec（B21），webui-spec §14.6（U1c）。

## 问题

机器短暂断网时，回复调用模型失败后立即放弃，私聊里每条消息都发一句"刚刚没接上，可以再说一次吗？"。网络恢复后，没回上的消息不会再回，主人只能重说。其实这些消息都在账本中，不需要重说。

## 决定

1. 回复的工具循环中，模型返回 `transient` 或 `rate_limited` 时，在同一条记录内按间隔重试（默认 5 秒、15 秒，总等待不超过 60 秒）。已执行的工具不再执行。
2. 重试后仍失败，记录的 `error.code` 为新的 `model_unreachable`，伴侣进入"连不上"状态。任意一次模型调用成功即结束。原来按 `model_error` 处理的地方一并适用。
3. 私聊提示分两句：
   - `replies.network_wait_private`：会补回时用，同一次断网、同一会话只发一次；
   - `replies.fallback_private`：其他失败时用，默认文本改为不请主人重发、不承诺之后会回。
4. 提示有两种来源 `replies.source`：
   - `custom`：主人写的文字；
   - `generated`：按人设预先生成的候选。只输入对外场景的人设层，保存在伴侣目录 `state/reply_notices.json`，在人设或聊天模型改过、或主人要求时重新生成，`purpose = reply_notice`。
   - 选择 `generated` 即同意这些调用。
5. 恢复后，没执行过能力、在时限内的 `model_unreachable` 记录按 catch-up-spec §16.2 的做法补回，账本沿用 ADR 0043 的两个字段，不新增字段。群里只补叫过她的。补回的记录再次连不上时由它继承，原记录不重复补回。
6. 是否恢复，由真实的补回尝试（间隔 1、2、4、8、15 分钟，之后每 15 分钟）和其他模型调用的结果判断。只在有待补回的消息时尝试。
7. 新增 API：`GET /companions/<cid>/replies/notices`、`POST /companions/<cid>/replies/notices/generate`。U1c 在 WebUI 中提供入口，改配置服务可以写 `replies.source`、`replies.network_wait_private`、`replies.fallback_private`。她不能改这些项。

## 不选的方案

- **完全不提示，恢复后直接补回**：QQ 私聊看不到任务表情，断网时间长时主人不知道她收到了没有（用户 2026-12-09 选择保留一句提示）。
- **断网时当场生成提示**：连不上模型，生成不了。
- **单独的连通性探测**（例如每 30 秒连一次服务商）：要给模型插件新增 SDK 接口；服务商返回 5xx 时连接能通但模型不可用，探测结果也不可靠。真实的补回尝试在断网时通常在连接阶段就失败，不产生费用。
- **重试 `deadline`**：已经等了一整次调用的时间，再等会让主人等太久。
- **补回执行过能力的任务**：会重复画图等有费用的操作（同 ADR 0043）。
- **生成提示时带上私密人设**：提示也会发到非主人的私聊。

## 影响

- 伴侣配置新增 `model_outage` 段，`replies` 新增 `source`、`network_wait_private`，`fallback_private` 改默认值。已经写了原文的实例不变。
- 新错误码 `model_unreachable`；`model.usage` 的 `purpose` 新增 `reply_notice`；新增审计 `model.retry`、`model_outage.started`、`model_outage.ended`、`model_outage.re_reply`、`reply_notices.generated`。
- 伴侣目录新增 `state/reply_notices.json`，不需要迁移。
- SDK 不变。
