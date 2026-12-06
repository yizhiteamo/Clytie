"""供本机管理页读取的清单信息。伴侣停止时不导入插件代码。"""

from clytie.abilities import ROLE_NAMES, tool_access
from clytie.config import repository_root
from clytie.config.permissions import pending_permissions
from clytie.config.plugin_fields import bindings, editability
from clytie.plugin_host.manifests import discover
from clytie.plugin_host.snapshots import contained
from clytie.supervisor.common import read


def installed(home):
    root = repository_root()
    directories = [root / "plugins"] if root else []
    manifests = discover(*directories, home / "plugins", repo_root=root)
    excluded = read(contained(home, home / "plugins/.host/uninstalled.json"), [])
    return {pid: m for pid, m in manifests.items() if pid not in excluded}


def configured(config, pid):
    return config.get("plugins", {}).get(pid, {}).get("enabled", False) or any(
        binding.get("plugin") == pid for binding in bindings(config)
    )


def _tool(config, manifest, tool):
    def roles(allowed):
        if not allowed:
            return "无人可用"
        if allowed == ROLE_NAMES.keys():
            return "所有人可用"
        return "、".join(name for role, name in ROLE_NAMES.items() if role in allowed) + "可用"

    access = tool_access(config, tool)
    scope = f"私聊里{roles(access.private_roles)}，群里{roles(access.group_roles)}"
    if config.get("tool_scopes", {}).get(tool["name"], {}).get("exclude"):
        scope += "（已排除指定成员）"
    return {
        "id": tool["name"],
        "name": tool.get("ability", {}).get("name", manifest["name"]),
        "scope": scope,
    }


def _relations(rows, manifests, config):
    def node(pid):
        return {key: rows[pid][key] for key in ("id", "name", "enabled")}

    def edge(source, target, kind, reason):
        if target not in rows or source == target:
            return
        attrs = {"kind": kind, "reason": reason}
        rows[source]["relations"].append({"direction": "out", **node(target), **attrs})
        rows[target]["relations"].append({"direction": "in", **node(source), **attrs})

    limits = config.get("proactive", {}).get("tools", {})
    channels = config.get("channels", ())
    feed_account = config.get("feed", {}).get("account")
    for pid, item in manifests.items():
        manifest = item.data
        for dep, spec in manifest.get("dependencies", {}).items():
            if dep.startswith("x-"):
                continue
            optional = spec.get("optional", False)
            fallback = "有它时会用到。" if optional else "缺了它就不能用。"
            edge(
                pid,
                dep,
                "optional" if optional else "required",
                spec.get("reason", fallback + "（插件没有写用途）"),
            )
        for point, name, reason in (
            ("tools", "本体 · 对话", "她在聊天里可以直接用"),
            ("transcriber", "本体 · 听语音", "收到语音时，请它转成文字"),
            ("notifier", "守护进程 · 通知", "有事要告诉主人时，由它发通知"),
        ):
            if manifest["contributes"].get(point):
                rows[pid]["relations"].append(
                    {
                        "direction": "in",
                        "kind": "core",
                        "id": None,
                        "name": name,
                        "enabled": True,
                        "reason": reason,
                    }
                )
        for permission, action, delivery in (
            ("message.proactive", "主动开口", "主动开口"),
            ("feed.submit", "写动态", "发动态"),
        ):
            if permission not in manifest["permissions"]:
                continue
            platforms = {
                channel["plugin"]
                for channel in channels
                if permission == "message.proactive" or channel["account"] == feed_account
            }
            for target in sorted(platforms):
                edge(pid, target, "core", f"通过本体{delivery}，由它发出")
            for target, row in rows.items():
                for tool in row["tools"]:
                    if tool["id"] in limits:
                        daily = limits[tool["id"]]["daily"]
                        edge(pid, target, "proactive", f"{action}时可以用，每天最多 {daily} 次")


def _permissions(declared, setting, enabled, granted):
    pending = pending_permissions(setting, declared)

    def status(name):
        if not enabled:
            return "disabled"
        if name in pending:
            return "pending"
        if granted is not None and name not in granted:
            return "restart"
        return "granted"

    return [{"name": name, "status": status(name)} for name in declared]


def plugin_details(home, cid, report, live):
    manifests = installed(home)
    config = report.plugin_configs.get(cid, {}).get("config", {})
    status = {row["id"]: row for row in live}
    root = repository_root()
    rows = {}
    for pid, item in manifests.items():
        manifest = item.data
        contributes = manifest["contributes"]
        current = status.get(pid, {})
        selected = configured(config, pid)
        enabled = current.get("enabled", selected)
        editable, reason = editability(config, pid, selected, manifest["config"])
        setting = config.get("plugins", {}).get(pid, {})
        category = manifest["category"]
        if category == "model" and "transcriber" in contributes and "model" not in contributes:
            category = "transcriber"
        official = root and item.path.is_relative_to(root / "plugins")
        rows[pid] = {
            "id": pid,
            "name": manifest["name"],
            "summary": manifest["summary"],
            "version": manifest["version"],
            "category": category,
            "source": "official" if official else "third_party",
            "enabled": enabled,
            "reason": current.get("reason"),
            "backup": current.get("backup"),
            "permissions": _permissions(
                manifest["permissions"], setting, enabled, current.get("granted_permissions")
            ),
            "tools": [_tool(config, manifest, t) for t in contributes.get("tools", ())],
            "services": [service["name"] for service in contributes.get("services", ())],
            "hot_reload": manifest.get("hot_reload", False),
            "config_editable": editable,
            "config_reason": reason,
            "relations": [],
        }
    _relations(rows, manifests, config)
    return list(rows.values())
