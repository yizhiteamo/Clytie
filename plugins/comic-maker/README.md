# comic-maker 漫画工具

启用本插件和 `image-gen` 后，模型可以用 `draw_comic` 把分镜画成多页漫画。每页调用一次 `image.render`，尺寸为 1024×1536，画质沿用画图后端配置。所有页都成功才会按顺序交付。各页的角色设定和参考图会随请求发给画图服务商。

接单后可以在同一会话继续聊天。漫画排队等委托名额的时间不计入截止期限。完成后，漫画页随这次回复连续发出。

## 角色与参考图

服装或姿势遮住角色特征时，在对应格的分镜中写清楚。插件逐页判断是否附有参考图。带图的页会在参考图列表后提示画图服务按每格的服装、姿势和视角自然表现遮挡。

`self` 表示本伴侣当前的形象。其他角色由主人登记。下面的命令以虚构角色为例，文件路径指向运行 CLI 的机器。

```sh
clytie plugin comic-maker character-import '{"companion_id":"companion_a","character_id":"sprout","name":"嫩芽","description":"蓝色花冠，绿色围裙","keywords":["花店"],"personality":"说话喜欢押韵","relation":"老搭档","file":"sprout.png"}'
clytie plugin comic-maker character-import '{"companion_id":"companion_a","character_id":"sprout","file":"sprout-side.png"}'
clytie plugin comic-maker character-set '{"companion_id":"companion_a","character_id":"sprout","conversations":["test_group"],"attribution":"虚构示例"}'
```

第一条命令会展示图像尺寸和检查结果，再由本机 API 请求确认。请勿导入真人照片。动画会完整解码，只保留第一帧。导入时去掉元数据，长边最多保留 2048 像素。每个角色最多六张图，第一张是主参考图。

角色可只登记文字，在 `character-set` 中填写 ID、名字和外观描述即可。ID 只用小写字母、数字和连字符，`self` 为保留名。尚未设置 `conversations` 的角色可以出现在任何会话中。修改已有角色时，仅更新命令中给出的字段。

角色性格和说话方式填在 `personality`（最多 200 字），和伴侣的关系填在 `relation`（最多 100 字）。两者都可通过 `character-set` 更新或清空。编剧时各展示前 40 字，画图时只传外观资料。

## 舞台设定

在实例的 `plugins.comic-maker.config` 下可以填写 `stage`，最多 400 字。例如，一个虚构的舞台可以这样写：

```yaml
stage: 纸港建在一张浮动的海图上。每逢潮涨，灯塔就把当天的新闻折成纸船，送往各座小岛。
```

舞台设定会出现在群聊和写动态的上下文中，请勿填写私密内容。小剧场默认在这里上演，独立短篇和每日一报可以换场景。编剧能看到舞台设定，画图服务收到的场景由分镜指定。

有舞台或当前主线时，漫画段落合计最多 2200 字。空间不足时，先把主线回顾缩到上一话，再将基本设定和本卷大纲各截到前 120 字。接着依次省略连载梗概、角色性格和关系，把舞台缩到前 150 字，最后角色只列名字，主线只留进度行。仍然放不下时省略舞台及说明，回到 1200 字预算。没有舞台和主线时沿用原来的段落。

## 字体和页眉页脚

```sh
clytie plugin comic-maker font-import '{"companion_id":"companion_a","purpose":"title","file":"comic-title.otf"}'
clytie plugin comic-maker font-import '{"companion_id":"companion_a","purpose":"caption","file":"comic-caption.ttf"}'
```

上传单个 TTF 或 OTF（最多 30 MiB）。预览会显示字体名称、用途和常用简体中文字符检查结果。请核对所用版本的许可证，确认允许这样使用后再提交。插件保存在本机确认许可证的时间。`sfx` 用途可提前导入，留给以后的排版。

可按用途查找以下字体，获取时核对该版本随附的 SIL OFL 许可证。

| 用途 | 可选字体 |
| --- | --- |
| 标题和说明 | 思源黑体（Noto Sans CJK SC） |
| 圆润的对话风格 | 资源圆体 |
| 手写风格的旁白 | 霞鹜文楷 |
| 醒目的标题 | 站酷快乐体、站酷庆科黄油体、得意黑 |

同时导入标题和说明字体后，每页上方排标题和页码，下方排本地日期及 `footer_text`。程序保留整张漫画的画面。任一用途还没有字体时，直接使用生成的原页。把 `header_footer` 设为 `false` 可以关闭排版。

## 分镜与权限

对方指定了页数或格数时按要求画。没说页数时按内容决定，通常 1–4 页，每页 1–10 格，通常 4–9 格。铺垫可以多用小格，开场、高潮或反转可以用整页一格。没指定内容时参考当前会话最近画过的五部漫画，换个题材和场景。插件按会话保存日期、标题、第一页第一格场景的前 20 字和每页格数。

每页的 `panels` 至少有一格。每格用 `scene` 写清场景、动作和表情，用 `characters` 列出角色 ID，用 `dialogue` 列出每句的 `speaker` 和 `text`，可加拟声词 `sfx`。没有对白时传空列表。台词要短，准确的数字、产品名和来源放在配文中。真人用文字提到或画不露脸的剪影。可在工具参数中传 `style` 覆盖插件的默认画风。

每页可写 `layout`（最多 100 字），每格可用 `size` 标记全宽 `wide`、竖长 `tall`、大格 `large`、小格 `small`、插入格 `inset` 或无边框 `borderless`。插入格压在上一格的一角，只能从本页第二格开始使用。每页最好不超过四个角色，以便分配参考图。

先画第 1 页。后续页若延续上一页的场景，写 `"continues": true`，插件会等上一页画好并用它作参考。换场景、换话题的页可省略这个字段，它们以第 1 页为画风参考，可以同时画。第一页会忽略这个字段。从第 2 页起，每页的提示词都会带上上一页最后一格的场景和台词，用于衔接。

## 连载和主线

短篇和连载都可以画。开普通连载时，在分镜外层加上 `"series":{"new":{"title":"纸船游记","premise":"一艘纸船去找港口"},"synopsis":"纸船发现了第一座灯塔"}`。续画用 `"series":{"id":"s1","synopsis":"纸船找到了港口"}`。每次的 `title` 是本话标题。续画时按时间顺序附上最近三话梗概，不足三话时全部附上。能读取上一话末页时，也会用它作为首页画风参考。

主人可以用插件 CLI 预先创建连载。带卷纲（`outline`）的连载就是主线。每个地方最多有一部连载中或暂停的主线。主线和普通连载共用 `max_active_series` 的名额。暂停后再次续画会恢复连载中。

```sh
clytie plugin comic-maker series-create '{"companion_id":"companion_a","where":"feed","title":"纸船游记","premise":"一艘纸船去找港口","outline":[{"title":"顺流","summary":"寻找河口的灯塔","episodes":3},{"title":"靠岸","summary":"跟着潮水进港"}]}'
clytie plugin comic-maker series-list '{"companion_id":"companion_a"}'
clytie plugin comic-maker series-set '{"companion_id":"companion_a","id":"s1","arc":2}'
clytie plugin comic-maker series-set '{"companion_id":"companion_a","id":"s1","status":"paused"}'
```

- `where` 填 `feed`（动态）或会话编号。编号为 1–128 字，不能含空白或以 `feed:` 开头。创建时不查会话是否存在。首话成功前可以用 `series-set` 改归属，列表显示“动态”或编号和“类型待定”。首话成功后绑定具体动态账号、私聊或群，只能在原处续画。
- 连载名最多 30 字，基本设定最多 300 字。卷纲共 1–12 卷，每卷有卷名（最多 30 字）、大纲（最多 300 字），还可填写计划话数（1–20）。主线的基本设定和当前卷纲会出现在归属地上下文里，请勿写入私密内容。主人私聊只显示其他地方的连载名、类型、话数和主线标记，类型待定时显示“未开始”。
- 新建时为第 1 卷、0 话。列表显示归属、话数、最后更新日期和主线卷次。用 `series-set` 的 `outline` 整体替换卷纲，卷数不能少于当前卷号。用 `arc` 跳到指定卷。状态可选 `active`、`paused`、`finished`。
- 主线续画时，画图提示词额外附上当前卷名，省略卷纲正文。本卷最后一话在 `series` 中加 `"arc_end":true`，整话画完才保存本话所属卷次并进入下一卷。最后一卷结束时自动完结。任何连载也可用 `"finale":true` 完结。

## 她的作品

本机 WebUI 的“漫画”按完成时间展示升级后画完的最近 20 部作品。插件另存标题、完成时间、页数、用时、场景类别、所属连载编号和名字，以及已登记的成品页图编号。早期的会话摘要和连载末页不能还原整部作品，升级后继续用于创作。清理页图后仍保留作品记录。

“连载”显示编号、名字、状态、话数和上一话梗概。“角色表”只引用每个角色的第一张参考图，性格和关系各显示前 80 字。限定会话的角色只显示会话数量。

| 插件配置 | 默认值 | 用途 |
| --- | --- | --- |
| `stage` | 空 | 小剧场共用的舞台设定，最多 400 字 |
| `max_active_series` | 3 | 同时连载中的部数，范围 1–10 |
| `max_pages` | 10 | 单次最大页数 |
| `max_parallel_pages` | 2 | 同时画 1–4 页；设为 1 时按页码逐页画 |
| `max_panels` | 10 | 每页最多格数 |
| `max_dialogue_chars` | 30 | 每句最多字数 |
| `style` | 浅色 Q 版二次元 | 整页画风 |
| `header_footer` | `true` | 使用已导入的字体排页眉页脚 |
| `footer_text` | 空 | 日期旁的说明文字 |

默认由主人调用。向群友开放时，`permissions` 和 `tool_scopes` 需同时允许在当前会话使用 `draw_comic` 与 `draw_image`。保障模式下只有主人能用这项重任务能力。允许主动开口时画漫画，可以配置 `proactive.tools.draw_comic.daily: 2`。每次成功执行的漫画页数由分镜决定，调用画图服务会产生费用。

每次漫画任务最长 3600 秒，实例的 `limits.max_task_seconds` 可以进一步缩短这个时间。任一页失败时，插件取消其他正在画的页，整本漫画不交付。已发出的请求可能产生费用，失败或限流都不会自动重试。账号每分钟出图额度较低时，可以把 `max_parallel_pages` 设为 1。
