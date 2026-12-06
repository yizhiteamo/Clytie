# 她自己调整习惯（B20）

状态：规格待确认。决策记录见 ADR 0057。依据：用户 2026-12-06 确认的四点（她可以自己起意改；按项决定要不要先问；只有主人能让她改；第一批开放的项）。

## 1. 为什么做、已确认的事

- 她的一部分行为由插件配置决定，例如每周画几次小剧场、多久没聊会主动找主人、群里接话积极不积极。现在只有主人能改（WebUI、命令行或者手改文件）。
- 用户希望她能自己调整这些"习惯"：主人说"以后动态少发点"，她直接改；她自己最近总想画画，也可以把小剧场的天数调多一点。
- 改配置的底层已经由 U1 做好（webui-spec 第 8 节）：校验、写回、留副本、修改记录、热加载。本里程碑只加三样：她用的工具、"她能改哪些"的范围检查、改完后的告知和改回。

用户确认的四点（2026-12-06）：

1. 她可以自己起意改，但有次数和间隔限制，改完要告诉主人。
2. 要不要先问主人，按项决定。在开放的范围内，大部分项改完再说；标了"先问"的项，她只能提议，主人同意后再改。
3. 只有主人能让她改。群友让她改，她婉拒。
4. 第一批开放的项见第 9 节。

## 2. 范围

做：

- 本体工具 `core_adjust_setting`（第 5 节）；
- 插件配置 Schema 的标记 `x-companion`（SDK 0.35，第 3 节）；
- 伴侣配置的 `self_config` 一节：主人开放哪些项、范围多大（第 4 节）；
- 次数、间隔和主人优先的规则（第 6 节）；
- 上下文段落"你可以调整的习惯"（第 7 节）；
- 修改记录、告示牌和 WebUI 上的显示与改回（第 8 节）；
- 官方插件标出第一批可调整的项（第 9 节）。

不做：

- 她改插件配置以外的东西：人设、记忆规则、`proactive.tools`、`tool_scopes`、模型、平台、凭据、准入、边界、插件的启用和停用、插件权限。
- 她改 `self_config` 本身，也就是不能给自己扩大范围。
- 在 WebUI 上编辑 `self_config`。本期由主人手改伴侣配置，WebUI 只读显示（第 8.3 节）。
- 改模型和平台插件的配置（它们有第四层配置，webui-spec 第 8.4 节）。
- 复杂形状的项：任意长度的列表、自由文本、对象的整体替换。

规模预估：约 3–4 天。

## 3. 插件标出哪些项适合她改（SDK 0.35）

- 插件配置 Schema 的任意节点上可以写 `x-companion: {adjustable: true}`。没有这个标记的项，主人在 `self_config` 中写了也不生效，配置校验报错。
- 标记写在对象节点上时，表示它下面所有可以调整的叶子都适合她改（例如 `active_hours` 下的 `from`、`to`）。
- 能调整的叶子只限以下形状：
  - `integer`、`number`；
  - `boolean`；
  - 带 `enum` 的 `string`；
  - 时刻 `"HH:MM"`（`pattern` 为时刻格式，或 `x-ui.widget = time`）；
  - 固定长度的数字数组（`minItems = maxItems`，例如 `silence_hours: [2, 3]`）。
- 标了凭据引用或 `x-ui.readonly` 的节点不能同时标 `x-companion`，清单校验报错。
- `x-companion` 只影响她能不能改，不影响页面和其他行为。旧插件没有这个标记，不受影响。

## 4. 主人开放哪些项：`self_config`

伴侣配置新增可选的一节：

```yaml
self_config:
  own_idea_per_day: 1      # 她自己起意每天最多改几次
  owner_asked_per_day: 10  # 主人让她改，每天最多几次（防止来回循环）
  cooldown_days: 3         # 同一项，她两次修改之间至少隔几天
  owner_lock_days: 7       # 主人亲自定的值，她多少天内不能自己改掉
  allow:
    social-feed:
      /comic_days_per_week: {min: 1, max: 4}
      /min_daily: {min: 0, max: 2}
      /active_hours/from: {earliest: "08:00", latest: "12:00"}
    proactive-chat:
      /companion_rest/workday/from: {earliest: "00:00", latest: "02:00", ask_first: true}
    chat-timing:
      /activity: {values: [low, medium]}
```

- 没有这一节，或者 `allow` 为空时，她什么都不能改，工具也不出现（第 5.3 节）。
- `allow` 下按插件 id 列出路径。路径是 JSON Pointer，相对插件配置的根，必须指向第 3 节允许的叶子，并且在标了 `x-companion` 的节点之下。
- 每项可以收窄范围，不写就用 Schema 自己的范围：
  - 数字和数字数组：`min`、`max`（数组的每一项都要在范围内）；
  - `enum`：`values`，必须是 Schema `enum` 的子集；
  - 时刻：`earliest`、`latest`，按一天之内的先后比较；
  - `boolean`：没有范围。
- `ask_first: true`：这一项她只能提议，不能自己起意改（第 6 节）。
- 范围比 Schema 更宽、路径不存在、插件没有在这位伴侣上启用时，配置校验报错，错误带路径。
- 四个数字的默认值如上；`own_idea_per_day` 可以设为 0，表示只在主人让她改时改。

## 5. 本体工具 `core_adjust_setting`

### 5.1 参数

- `action`：`list`、`change` 或 `revert`。
- `change` 时：
  - `plugin`：插件 id；
  - `path`：`self_config.allow` 中的路径；
  - `value`：新的值；
  - `asked_by_owner`：`true` 表示主人让她改，`false` 表示她自己的想法；
  - `reason`：一句话理由，最多 100 字。
- `revert` 时：`number`，即 `list` 结果中"你最近的修改"的编号；以及 `asked_by_owner`、`reason`。

### 5.2 返回

- `list`：开放的每一项的插件、路径、名称（`x-ui.label`）、当前值、允许的范围、是否 `ask_first`、现在能不能自己改（不能时写原因和到哪天为止）；今天自己起意还剩几次；她最近 5 次修改，带编号、时间、改前和改后的值。
- `change`、`revert` 成功时：改前和改后的值，以及生效方式：
  - `applied`：已经生效；
  - `restart_required`：插件不支持热加载，下次重启伴侣后生效；
  - `saved_not_applied`：已保存，但插件按新配置启动失败，已按旧配置继续运行（webui-spec 第 8.3 节），告示牌提示主人处理。
- 失败时返回固定的原因码，不改动任何东西：

| 原因码 | 情况 |
|---|---|
| `not_owner` | 说话人不是主人 |
| `not_allowed` | 这一项不在 `self_config.allow` 中 |
| `out_of_range` | 值超出允许的范围 |
| `unchanged` | 值与当前相同 |
| `ask_first` | 这一项要先问主人，而她是自己起意 |
| `own_idea_only_in_private` | 不在主人私聊中自己起意 |
| `cooldown` | 这一项她刚改过，还在间隔期内 |
| `owner_recent` | 主人最近亲自定过这一项 |
| `daily_limit` | 今天的次数用完 |
| `config_invalid` | 完整校验没通过（例如跨字段规则：每天至少大于每天最多） |
| `busy` | 配置文件正在被别处修改（`plan_stale`），可以稍后再试 |
| `unavailable` | 守护进程或改配置服务暂时不可用 |

- 返回值不含其他插件的配置，也不含凭据。

### 5.3 什么时候有这个工具

- `self_config.allow` 不为空时，这个工具在各对话场景固定的 `tools` 中；只有本轮说话人是主人时才列入 `callable_tools`（prompt-cache-spec 第 8 节，同 `core_post_feed`）。群友说话时她看得到工具，但调用会被拒，返回 `not_owner`。
- 主动开口、写动态、委托执行等没有说话人的模型调用中不提供。
- 不是 `heavy`，不升级为任务。
- 工具说明（固定文字，大意）：
  - 只在想法是持续的、不是一时的心情时才改；
  - 主人让你改时 `asked_by_owner` 填 `true`，你自己想改时填 `false`；
  - 改完用自己的话告诉主人改了什么、从多少改到多少、为什么；
  - 标了"先问"的项，先问主人，主人同意后再用 `asked_by_owner = true` 改；
  - 群友让你改时不要调用，告诉对方这要主人同意。

### 5.4 执行

- 本体检查第 6 节的规则，通过后用 U1 的改配置服务生成计划并应用，`actor` 为 `companion`。完整校验、写回、留副本、热加载、失败还原都与 WebUI 相同，不另写一套。
- 计划和应用由守护进程执行，与 WebUI 共用同一把锁。伴侣进程向守护进程发起这次调用的方式由实现决定，写进 PR。热加载需要转回伴侣进程，等待期间不能持有对话或工具循环需要的锁。
- `revert` 把这一项改回那次修改之前的值，按一次新的修改处理：同样检查范围和第 6 节的规则。原来的值已经不在当前允许的范围内时返回 `out_of_range`，她应当告诉主人到页面上改。
- 写审计（api-spec 第 3 节）：`actor = companion`，只记插件 id、路径和结果，不记值和理由。

## 6. 次数、间隔和主人优先

| 规则 | 自己起意（`asked_by_owner = false`） | 主人让她改（`true`） |
|---|---|---|
| 在哪里 | 只在主人私聊 | 主人说话的任何会话 |
| 每天次数 | `own_idea_per_day`，默认 1 | `owner_asked_per_day`，默认 10 |
| 同一项的间隔 | `cooldown_days` 内她改过就不行 | 不受限 |
| 主人亲自定的值 | `owner_lock_days` 内不能改 | 不受限 |
| `ask_first` 的项 | 不能改 | 可以改 |

- "主人亲自定的值"：这一项最近一次修改的 `actor` 是 `webui` 或 `cli`，或者是主人让她改的那一次。
- 次数按实例时区的日期计算，只统计成功写回的修改（`applied`、`restart_required`、`saved_not_applied`）。
- 计算用到的事实都从修改记录（webui-spec 第 8.5 节）读出。修改记录超过 200 条被截掉的部分按"没有修改过"处理。
- `asked_by_owner = true` 由她自己判断，本体只核实本轮说话人是主人，不判断主人是否真的提出了要求。主人随时能看到并改回，所以这样就够了。

## 7. 上下文段落"你可以调整的习惯"

- 只在主人私聊的普通回复中出现，`self_config.allow` 为空时不出现。
- 每项一行：名称、当前值、范围，标出"先问主人"或"暂时不能自己改（到某天）"。最后一行写今天自己起意还剩几次。
- 预算 600 字，超出时只列前面的项，并写明"还有 N 项，用工具查看"。
- 按 prompt-cache-spec 第 4 节，放在变化少的段落一起；只在配置改动或跨日时变化。
- 群里主人让她改时，她可以用 `list` 查看当前值和范围。

## 8. 修改记录、告示牌和 WebUI

### 8.1 修改记录

- `config-history/changes.jsonl`（webui-spec 第 8.5 节）的每条加两个可选字段：`requested_by`（`owner` 或 `companion`，只在 `actor = companion` 时有）和 `reason`（她给的理由）。旧记录没有这两个字段，照常读取。
- 理由只存在这个文件里，随备份保存，不进日志、审计和告示牌。

### 8.2 告示牌

- 她每次成功修改，告示牌加一条"告诉你一声"：插件名、项的名称、改前和改后的值、"她自己的想法"或"你让她改的"。24 小时后撤下（webui-spec 第 4.6 节）。
- `saved_not_applied` 照原规则显示为"要你处理"。

### 8.3 WebUI

- 配置表单中：
  - 开放给她的项旁边标"她可以在 1–4 之间调整"，标了 `ask_first` 的写"她会先问你"；
  - 最近一次修改是她做的，显示"她改的"或"你让她改的"，鼠标停留显示她的理由；
  - 最近修改列表中，她的修改旁边有"改回"按钮。点了以后按 `webui` 生成一次改回原值的计划，走现有的计划和确认流程。
- `GET /companions/<cid>/config/plugins/<pid>` 的返回值增加：每个开放项的范围和 `ask_first`；修改记录中的 `requested_by` 和 `reason`。
- `self_config` 本身在页面上只读，本期不在页面上编辑。

## 9. 第一批开放的项（官方插件标 `x-companion`）

| 插件 | 路径 | 名称 |
|---|---|---|
| `social-feed` | `/comic_days_per_week` | 每周小剧场 |
| `social-feed` | `/min_daily` | 每天至少 |
| `social-feed` | `/chances_per_day` | 每天自由发挥的机会 |
| `social-feed` | `/active_hours`（`from`、`to`） | 活跃时段 |
| `proactive-chat` | `/silence_hours` | 多久没聊再开口 |
| `proactive-chat` | `/companion_rest`（工作日和休息日的 `from`、`to`） | 她的休息时间 |
| `proactive-chat` | `/morning_jitter_minutes` | 早安时间浮动 |
| `chat-timing` | `/activity` | 接话积极程度 |

- 不标的项，例如 `social-feed` 的 `max_daily`、`proactive-chat` 的 `max_openings_per_day`：这些决定画图次数和模型用量，属于费用，由主人决定。`comic-maker` 的画风和舞台影响所有漫画，以后单独讨论。
- 三个插件的版本按改动升级，`requires.sdk` 下限改为 0.35。
- 实例的 `self_config` 在部署时由主人确认后写入，仓库只给虚构示例（`examples/home/`）。

## 10. 和其他规则的关系

- 不改变 U1 的改配置服务，只加 `actor = companion` 的调用方和第 6 节的检查（webui-spec 第 8.6 节预留的接口）。
- 不改变准入、边界、出站检查、保障模式。她告诉主人改了什么，是普通回复，照常经过出站检查。
- 不列入能力感知的"你会做的事"（ability-spec 第 4 节）：它是她调整自己的方式，不是对别人提供的能力。

## 11. 离线验收

只用临时实例、虚构数据、假模型、假平台和 MockClock。

1. **清单和配置校验**：
   - `x-companion` 写在允许的形状上通过；写在凭据引用、`x-ui.readonly` 节点上，或者形状不允许时报错；
   - `self_config.allow` 中路径不存在、没有标记、范围比 Schema 宽、`values` 不是子集、插件没有启用时报错，错误带路径；
   - 没有 `self_config` 的旧配置照常通过。
2. **工具的出现**：`allow` 为空时不在 `tools` 中；不为空时在各场景的 `tools` 中，只在说话人是主人时列入 `callable_tools`；主动开口和写动态时不提供。
3. **`list`**：返回开放项、当前值、范围、能不能自己改及原因、剩余次数和最近 5 次修改；不含其他配置和凭据。
4. **`change`**：
   - 主人私聊中自己起意改，成功，热加载后插件按新值运行，修改记录有 `actor = companion`、`requested_by = companion` 和理由；
   - 群里主人让她改，成功；群里自己起意，返回 `own_idea_only_in_private`；
   - 群友说话时返回 `not_owner`，配置文件不变；
   - 第 5.2 节表中每个失败原因码各有用例，失败时配置文件、副本和修改记录都不变；
   - 跨字段校验失败返回 `config_invalid`；
   - 插件不支持热加载时返回 `restart_required`。
5. **规则**：
   - 自己起意第 2 次返回 `daily_limit`，跨日后恢复；
   - 同一项在 `cooldown_days` 内自己起意返回 `cooldown`，主人让她改不受限；
   - 主人通过 WebUI 改过的项，`owner_lock_days` 内自己起意返回 `owner_recent`；
   - `ask_first` 的项自己起意返回 `ask_first`，主人让她改成功；
   - `owner_asked_per_day` 用完返回 `daily_limit`。
6. **`revert`**：改回原值成功；原值已不在范围内返回 `out_of_range`；改回也按一次修改计入次数和间隔。
7. **上下文段落**：只在主人私聊出现；预算内；`allow` 为空时没有；配置不变时同一天内文字不变。
8. **记录、告示牌和页面**：
   - 修改记录的新字段；旧记录照常读取；理由不出现在日志、审计和告示牌中；
   - 每次成功修改有一条"告诉你一声"；
   - 配置接口返回范围、`ask_first`、`requested_by`、`reason`；页面显示"她改的""你让她改的"，"改回"走现有的计划流程（浏览器冒烟测试）。
9. **官方插件**：第 9 节的项都标了 `x-companion`，其余没有；`examples/home/` 的示例 `self_config` 通过校验。
10. 线上模型调用和平台发送为 0。

## 12. 部署

- 合并后，经主人当次同意部署：更新代码，守护进程和伴侣都按安全流程重启（改配置服务在守护进程中，工具和插件在伴侣进程中）。
- 部署时按主人确认的范围写入实例的 `self_config`，配置校验通过后再重启。没有写入 `self_config` 时，这个功能不会启用。

## 13. 以后

- 在 WebUI 上编辑 `self_config`。
- 开放更多项，例如画风、舞台，以及各插件以后新增的习惯类设置。
- 按一段时间的修改记录，看她改得是否合理，再决定要不要调整默认的次数和间隔。
