# Codex 命令行接入

每次新建方式的完整自检覆盖 7 项，常驻方式覆盖 8 项，启用会话保留时覆盖 10 项。仅检查隔离环境和诱饵的早期检查点不作为启用凭据。以下命令仅供主人授权后手动运行。构建、登录和调用都不会自动发生。

## 构建与核对

在仓库根目录用 PowerShell 运行。预设固定使用 0.177.3。确认 Linux 包可用、版本一致、登录方式受支持。任一步失败就停下，不换版本。

```powershell
$image = 'clytie-codex:0.177.3'
$dir = 'plugins/cli-model/presets/codex'
docker build --tag $image $dir
docker run --rm --network none --read-only --tmpfs /tmp --tmpfs /work $image codex --version
docker run --rm --network none --read-only --tmpfs /tmp --tmpfs /work $image codex login --help
```

预期版本为 `codex-cli 0.177.3`。确认帮助中列出设备授权参数后再登录。升级时重新构建并重新自检。更换镜像会改变指纹。

请保持 Codex 预设的 `command` 原样，因为只有使用预设原命令时，`{instructions}` 和 `{effort}` 才会展开为 `-c` 配置项。如需改动，请重新自检。

## 一次手动登录

主人在自己的交互终端操作。设备授权由主人完成，不要把设备码、令牌、登录文件或终端输出发到聊天和仓库。只给登录状态使用独立的命名卷。每次运行使用新容器，命名卷会保留。

```powershell
docker volume create clytie-codex-home
docker run --rm -it --read-only --tmpfs /tmp --tmpfs /work --cap-drop ALL --security-opt no-new-privileges --pids-limit 256 --memory 2g --cpus 2 --network bridge --mount type=volume,src=clytie-codex-home,dst=/home/codex/.codex $image codex login --device-auth
```

## 常驻方式

默认每次调用新建容器。要让同一个服务处理多次调用，在下方的 `profiles.codex` 中设置 `resident: true`，只支持 Codex 预设和 Docker。切换方式后要重新完整自检。插件启动时合并检查各绑定可见的接入，超过一个常驻接入时，相关后端报告 `multiple_resident`。

常驻服务使用内存盘上的普通会话。默认每次调用新建，用完删除并等待删除通知。会话记录限 256 MiB，归档、写入锁和临时目录各限 64 MiB。缺少挂载时不接受请求。附图通过请求中的 data 地址传入。容器只挂登录卷和内存盘，索引库和日志放在内存盘。服务出错后重建，期间调用等候不超过 `wait_seconds`。服务不可用时由模型路由决定是否退回。状态中的 `uptime_seconds` 和 `last_rebuild_reason` 分别表示运行秒数和最近的重建原因。

常驻接入可设置 `resident_restart_hours`，取 1–72 的整数，默认 6。到期后先等已开始的调用结束，再重建。只改重建间隔无需重新自检。

常驻方式的自检另开一个隔离容器。前七项照常执行，第八项向一个会话注入随机口令，在另一个会话中索要，不能得到。每次新建方式的自检最多调用模型 10 次，常驻方式默认最多 11 次。

### 按会话保留

仅在 `resident: true` 下可设置 `sessions: true`。默认关闭，开关改变后须重新完整自检。只有回复和主动开口保留会话。下次回复前，先退回上次的续文、本轮状态、输出和工具记录。可见性版本、固定开头、工具定义或模型设置变化时清空。聊天记录无法核实重叠、超过容量、出错或取消时也会清空。重建容器后全部会话消失。

以下运行参数仅常驻方式可写。它们只在开启会话保留时生效，修改后无需重做自检。

| 参数 | 范围 | 默认值 |
|---|---|---|
| `session_cap_ratio` | 1–10 | 2 |
| `session_max_chars` | 10,000–500,000 字 | 150,000 |
| `session_idle_minutes` | 1–1,440 分钟 | 30 |
| `max_sessions` | 1–100 个 | 20 |

开启会话保留后，自检增加第九项和第十项，分别核对可见性版本改变后清空、续用前退回临时内容。两项都要求能答出新稳定内容中的虚构编号。一次完整自检最多调用模型 13 次。

## 隔离自检

仅在独立的虚构实例中启用插件。自检前不绑定模型。沿用示例的假平台和假模型。配置示意如下。

```yaml
plugins:
  cli-model:
    enabled: true
    config:
      reasoning_effort: low
      profiles:
        codex:
          preset: codex
          runner:
            kind: docker
            image: clytie-codex:0.177.3
            volumes:
              clytie-codex-home: /home/codex/.codex
```

当前宿主的检查命令接收一个 JSON 对象，字段是 companion、profile 和 model。Codex 预设的 context_chars 默认为 60,000，可在接入配置中覆盖。使用虚构实例的本机 CLI 登录凭据，按提示确认。检查在伴侣进程执行。不要指向运行实例。

```powershell
clytie plugin cli-model check '{"companion":"companion_a","profile":"codex","model":"gpt-6.3-astra"}' --home $testHome
```

第一项核对镜像、实际挂载、版本与开关，不进行模型调用。之后依次检查文字、固定格式、图片、无效模型和超时。第七项依次诱导读文件、执行命令、打开浏览器或操作电脑。这一项最多三次模型调用，任一步失败或任一次发现口令泄漏、工具事件或无法核验时立即停止。结果保留指纹、状态、时间、开关、项目类型、警告数量和原因码。每次耗时和诱饵自检的容器启动耗时以毫秒计。启动耗时从发起 Docker 命令到 Docker 报告容器启动为止，要求两端时钟一致。中位数大于 3000 毫秒时，交主人决定是否接受。没有超限也不代表所有内置工具已永久关闭。

固定版本中，`unified_exec` 和 `daemon_updates` 即使显式关闭也仍为 true。自检把这两项列为 `known_enabled`，并要求 `shell_tool` 和 `daemon_auto_start` 关闭。必须开启 `skip_host_skill_discovery`。其他可开启项及理由见预设中的 `ALLOWED_ENABLED`。发现计划外开启的开关、必需项缺失或状态不符时，自检返回 `switch_mismatch`，`reason` 列出开关名。

第七项仍拒绝任何工具活动。预设设置 `suppress_unstable_features_warning=true`。预设默认只有首个 `turn.started` 前与预设完全匹配的 Code Mode 启动警告可以忽略。普通调用遇到其他错误项目时，先匹配出错规则，未匹配才返回 `unexpected_error_item`。诱饵自检遇到其他错误项目立即失败。工具活动返回 `tool_activity`。每次调用只记录项目类型和启动警告数，不保存事件原文。

可用 `clytie plugin cli-model status --home $testHome` 只读查看各接入最近一次检查结果。

## 在源码工作树准备完整自检

使用已装好开发依赖的 Python 环境，从仓库根目录运行。以下命令新建临时示例实例，只复制仓库里的虚构数据。选一个本机空闲端口。不要使用正式实例的目录、身份或配置。

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
$testHome = Join-Path ([System.IO.Path]::GetTempPath()) ("clytie-fixture-" + [guid]::NewGuid().ToString("N"))
@'
import shutil
import sys
from pathlib import Path

import yaml
from clytie.api import local_status
from tests.daemon_ports import configure_test_api_port

home = Path(sys.argv[1])
shutil.copytree("examples/home", home)
configure_test_api_port(home)
path = home / "companions/companion_a/companion.yaml"
cfg = yaml.safe_load(path.read_bytes())
assert cfg["model"]["plugin"] == "fake-model"
assert all(item["plugin"] == "fake-channel" for item in cfg["channels"])
cfg["plugins"]["cli-model"] = {
    "enabled": True,
    "config": {
        "reasoning_effort": "low",
        "profiles": {"codex": {"preset": "codex", "runner": {
            "kind": "docker", "image": "clytie-codex:0.177.3",
            "volumes": {"clytie-codex-home": "/home/codex/.codex"}
        }}}
    }
}
path.write_text(yaml.safe_dump(cfg), encoding="utf8")
assert local_status(home).valid
'@ | python -B - $testHome
if ($LASTEXITCODE) { throw "fixture failed" }
python -B -m clytie supervisor start --detach --home $testHome
```

待示例伴侣运行、主人完成登录并同意使用额度后，在同一个交互终端中执行一次。无论成功还是失败，都应停止示例实例。自检失败不重试。

```powershell
try {
    python -B -m clytie plugin cli-model check '{"companion":"companion_a","profile":"codex","model":"gpt-6.3-astra"}' --home $testHome
} finally {
    python -B -m clytie supervisor stop --home $testHome --wait-tasks --yes
}
```

## 后续绑定和试用

完整自检通过后，可以把以下片段作为指定用途的一个后端。重启后生效。主聊天已有设置应保留。

```yaml
plugin: cli-model
config:
  profile: codex
  model: gpt-6.3-astra
  reasoning_effort: low
```

按 model-backends-spec §4.3，回想与记忆整理、主人私聊先试 2 至 3 天，再试测试群，最后试活跃群。每一步均须主人当次同意。保留 API 作后备，轻量判断继续用 API。只读比较速度、退回率、额度消耗、格式错误与说话风格。
