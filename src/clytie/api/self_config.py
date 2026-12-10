"""守护进程中的习惯调整。一次请求使用同一份配置和最近 200 条修改。"""

import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from clytie.config import load_home, thaw
from clytie.config.plugin_history import plugin_entry
from clytie.config.self_config import adjustable_fields, adjustable_nodes, in_range, limits
from clytie.plugin_host.snapshots import contained

from .auth import APIError
from .plugin_config import _history, digest_for
from .plugin_details import installed


def value_at(values, pointer):
    for part in pointer[1:].split("/"):
        if not isinstance(values, dict):
            return None
        values = values.get(part.replace("~1", "/").replace("~0", "~"))
    return values


def latest(rows, pid, path, *, actor=None):
    return next(
        (
            row
            for entry in reversed(rows)
            if (row := plugin_entry(entry, pid))
            and (actor is None or row["actor"] == actor)
            and any(edit["path"] == path for edit in row["changes"])
        ),
        None,
    )


class Rules:
    def __init__(self, config, records, zone, now):
        self.limits = limits(config)
        self.zone = zone
        self.today = now.astimezone(zone).date()
        self.records = records
        self.remaining = {
            "owner": self.limits["owner_asked_per_day"],
            "companion": self.limits["own_idea_per_day"],
        }
        for row in records:
            if (
                row["actor"] == "companion"
                and row["result"] != "saved"
                and self.day(row) == self.today
            ):
                self.remaining[row.get("requested_by", "companion")] -= 1

    def day(self, row):
        return datetime.fromisoformat(row["at"]).astimezone(self.zone).date()

    def blocked(self, pid, path, rule, asked):
        if not asked and rule.get("ask_first"):
            return {"error": "ask_first"}
        dates = {}
        if not asked:
            last = latest(self.records, pid, path)
            if last and (last["actor"] in ("webui", "cli") or last.get("requested_by") == "owner"):
                dates["owner_recent"] = self.day(last) + timedelta(
                    days=self.limits["owner_lock_days"]
                )
            own = latest(self.records, pid, path, actor="companion")
            if own:
                dates["cooldown"] = self.day(own) + timedelta(days=self.limits["cooldown_days"])
        if self.remaining["owner" if asked else "companion"] <= 0:
            dates["daily_limit"] = self.today + timedelta(days=1)
        for code, day in dates.items():
            if day > self.today:
                return {"error": code, "until": max(dates.values()).isoformat()}
        return {}


class Settings:
    def __init__(self, home, cid, now):
        self.source = contained(home, home / "companions" / cid / "companion.yaml").read_bytes()
        self.instance = contained(home, home / "clytie.local.yaml").read_bytes()
        report = load_home(
            home, _companion_source=(cid, self.source), _instance_source=self.instance
        )
        if cid not in report.plugin_configs or not report.valid:
            raise APIError("config_invalid")
        settings = report.plugin_configs[cid]
        config = thaw(settings["config"].get("self_config", {}))
        self.allow = config.get("allow", {})
        self.values = settings["plugins"]
        _, self.rows = _history(home, cid)
        self.rules = Rules(config, self.rows, ZoneInfo(report.instance.get("timezone", "UTC")), now)
        self.manifests = installed(home)
        self.fields = {}
        self.recent = []
        for row in reversed(self.rows):
            if row["actor"] != "companion" or row["result"] == "saved":
                continue
            pid = row["plugin_id"]
            (edit,) = row["changes"]
            path = edit["path"]
            if path not in self.fields_for(pid):
                continue
            # 同一条记录跨多次 list 编号不变，防止并发修改使序号错位。
            self.recent.append(
                dict(
                    plugin=pid,
                    path=path,
                    label=self.fields[pid][path]["label"],
                    number=int(row["plan_id"][:8], 16) + 1,
                    at=row["at"],
                    requested_by=row.get("requested_by", "companion"),
                    before=edit["before"],
                    after=edit["after"],
                )
            )
            if len(self.recent) == 5:
                break

    def fields_for(self, pid):
        if pid not in self.fields:
            self.fields[pid] = (
                adjustable_fields(self.manifests[pid].data["config"])
                if pid in self.manifests
                else {}
            )
        return self.fields[pid]

    def describe(self, *, web, running, live):
        items = []
        for pid, paths in self.allow.items():
            values = thaw(self.values.get(pid, {}))
            for path, rule in paths.items():
                field = self.fields_for(pid).get(path)
                if not field:
                    continue
                bounds = {**field["range"], **rule}
                item = dict(
                    plugin=pid,
                    path=path,
                    label=field["label"],
                    ask_first=bounds.pop("ask_first", False),
                    range=bounds,
                )
                value = value_at(values, path)
                if running or not web:
                    item["value"] = value
                active = live.get(pid, {})
                if path not in active:
                    item["status_note"] = "已保存"
                elif active[path] != value:
                    last = latest(self.rows, pid, path)
                    failed = last and last["result"] == "saved_not_applied"
                    note = "已保存，但没能生效，" if failed else "已保存，重启伴侣后生效；"
                    item["status_note"] = f"{note}现在仍按 {active[path]} 运行"
                if web:
                    item["plugin_name"] = self.manifests[pid].data["name"]
                else:
                    block = self.rules.blocked(pid, path, rule, False)
                    item.update(can_adjust=not block, reason=block.get("error"))
                    if "until" in block:
                        item["until"] = block["until"]
                items.append(item)
        result = dict(items=items, recent=self.recent)
        if web:
            result["limits"] = self.rules.limits
        else:
            result["remaining"] = max(0, self.rules.remaining["companion"])
        return result

    def resolve(self, args):
        if args.get("action") == "change":
            return args.get("plugin"), args.get("path"), args.get("value")
        if args.get("action") == "revert" and type(args.get("number")) is int:
            matches = [row for row in self.recent if row["number"] == args["number"]]
            if len(matches) == 1:
                row = matches[0]
                return row["plugin"], row["path"], row["before"]
        raise APIError("not_allowed")

    async def mutate(self, api, cid, args, private, target):
        pid, path, value = self.resolve(args)
        if not isinstance(pid, str) or not isinstance(path, str):
            raise APIError("not_allowed")
        rule = self.allow.get(pid, {}).get(path)
        if rule is None or path not in self.fields_for(pid):
            raise APIError("not_allowed")
        target.update(pid=pid, paths=[path])
        asked, reason = args.get("asked_by_owner"), args.get("reason")
        if (
            type(asked) is not bool
            or not isinstance(reason, str)
            or not reason.strip()
            or len(reason) > 100
            or (args["action"] == "change" and "value" not in args)
        ):
            raise APIError("config_invalid")
        if not asked and not private:
            raise APIError("own_idea_only_in_private")
        manifest = self.manifests[pid]
        node = adjustable_nodes(manifest.data["config"])[path]
        if not in_range(node, rule, value):
            raise APIError("out_of_range")
        if value_at(thaw(self.values[pid]), path) == value:
            raise APIError("unchanged")
        denial = self.rules.blocked(pid, path, rule, asked)
        if denial:
            return denial

        def check(actor, companion, plugin, edits):
            if (
                (actor, companion, plugin) != ("companion", cid, pid)
                or len(edits) != 1
                or (edits[0]["path"] != path or edits[0]["after"] != value)
            ):
                raise APIError("not_allowed")

        preview = await api.plugin_config.plan(
            cid,
            pid,
            {"changes": {path: value}},
            actor="companion",
            check=check,
            expected=digest_for(self.source, self.instance, manifest),
        )
        if not api.running(cid):
            raise APIError("unavailable")
        outcome = await api.plugin_config.apply(
            cid,
            {"plan_id": preview["plan_id"]},
            actor="companion",
            check=check,
            requested_by="owner" if asked else "companion",
            reason=reason,
        )
        edit = preview["changes"][0]
        return dict(before=edit["before"], after=edit["after"], result=outcome["result"])


async def describe(api, cid, *, web):
    settings = await asyncio.to_thread(Settings, api.home, cid, api.clock.now())
    running = api.running(cid)
    live = {}
    if running and any(settings.allow.values()):
        try:
            live = await api.transfer(
                cid,
                "config/current",
                {"paths": {pid: list(paths) for pid, paths in settings.allow.items()}},
            )
        except (APIError, OSError):
            pass
    return settings.describe(web=web, running=running, live=live)
