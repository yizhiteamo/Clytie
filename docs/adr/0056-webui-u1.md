# ADR 0056：WebUI 精简版的页面服务、改配置服务和插件面板

状态：已接受（2026-12-06），U1a 由 PR #309 实现，U1b 由 PR #316 实现。规格见 `docs/architecture/webui-spec.md`，视觉标准见 `docs/design/webui-mockup/index.html`。

## 背景

- A4.2 已经有本机 API、登录、确认和审计，但没有页面。改插件配置只能手动改文件，或者让 Codex 改。
- 用户确认第一期做三个页面：总览、插件与配置、她的作品；风格是水彩、羊皮纸的暖色调（2026-12-05、12-06）。
- 用户以后要让她自己改一部分配置，要求 U1 的改配置服务能接上（2026-12-06）。

## 决定

1. **页面由现有的 API 服务提供**：静态文件放在 `src/clytie/webui/`，不使用前端构建工具，不访问网络。严格的 CSP 禁止内联脚本和外部资源。
2. **新增 `GET /auth/session`**：页面刷新后用 Cookie 取回防伪值。
3. **改配置服务分计划和应用两步**：计划用完整的配置校验检查候选配置，绑定文件的 SHA-256；应用时写回并留副本，热加载的插件立即生效，其余的提示重启。路由放在 `/companions/<cid>/config/` 下，不占用插件路由的命名空间。
4. **修改记录** `config-history/changes.jsonl` 记下谁改的（`actor`）和前后的值。U1 只有 `webui`、`cli`，以后增加 `companion`。
5. **告示牌**：守护进程汇总当前的问题和最近的通知，"告诉你一声"的条目保存在 `supervisor/board.json`，24 小时后撤下。
6. **SDK 0.34 的清单变化**：
   - `dependencies.<id>.reason`：可选的一句用途说明，只用于显示；
   - `webui_panels` 增加 `placement`（`plugin`、`works`、`overview`）和三种 `kind`（`gallery`、`cards`、`schedule`），规定每种的数据格式和上限；
   - 规定 `x-ui` 的键（`groups`、`label`、`help`、`unit`、`widget`、`readonly`、`hidden`）。
7. **图片读取路由**只返回本伴侣资产登记中的图片，缩略图缓存在 `run/` 下，不进备份。

## 不选的方案

- **用前端框架和构建工具**：要装 Node，CI 和审查都变复杂。三个页面用原生 JavaScript 足够。
- **配置路由放在 `/companions/<cid>/plugins/<pid>/config`**：这个前缀是插件路由的命名空间，插件可能声明同名的子路径。
- **为"今天的安排"新增一个扩展点**：已有的 `webui_panel` 加上 `schedule` 种类就能做到，不增加新的扩展点。
- **关系说明由页面写死**：第三方插件的依赖页面不知道。依赖项自己带一句说明，没有时用通用说明。
- **页面上也能改模型和平台插件的配置**：它们有第四层配置，一个插件可能对应多个账号。U1 只读显示。

## 影响

- 公共契约：SDK 0.34 的清单字段都是新增的可选项，旧插件不受影响。`webui_panel` 原有的三种 `kind` 不变。
- API：新增路由见规格第 7 节；`GET /companions/<cid>/plugins` 和 `GET /companions/<cid>/panels` 的返回值增加字段。
- 存储：新增 `config-history/changes.jsonl`、`supervisor/board.json`、`run/webui-thumbs/`。
- 隐私：页面和这些路由都只在本机、需要登录；返回值不含会话编号、平台账号、昵称、聊天原文、记忆和凭据。

## U1a 实现补充（2026-12-06）

页面冒烟使用 pytest 和已有的 aiohttp，通过 Chromium 的 DevTools 协议驱动无界面浏览器。测试只启动临时用户目录中的浏览器和回环服务，使用模拟时钟、虚构数据与假后端。登录、会话和防伪检查走实际 HTTP 服务。浏览器退出后不复用登录态。

测试使用系统已有的 Chrome、Chromium 或 Edge。没有可用浏览器时只跳过浏览器用例，Python 对静态资源、页面结构和安全头的检查仍运行。截图由本机测试按需写到 `.cache/u1a/screenshots/`。不下载浏览器，不新增依赖，不改动 ADR 0003 的锁文件和 CI 安装流程。
