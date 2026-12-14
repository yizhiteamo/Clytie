"""告示牌只消费结构化的问题键。通知正文和安全带的会话编号不进入记录。"""

from datetime import datetime, timedelta
from uuid import uuid4

from clytie.config.permissions import missing_upload_notice, permission_notice
from clytie.plugin_host.snapshots import identifier

from .common import read, write

PROBLEMS = {"blocked", "restart_stopped", "auth_invalid", "quota_exhausted"}
NOTICES = PROBLEMS | {"stop_killed", "platform_offline", "safety_belt"}
LABELS = {
    "setting_adjusted": "调整了习惯",
    "blocked": "伴侣启动受阻",
    "restart_stopped": "连续失败，已暂停重启",
    "auth_invalid": "登录已失效",
    "quota_exhausted": "额度已用完",
    "stop_killed": "安全停止超时，已强制停止",
    "platform_offline": "平台已离线",
    "model_outage": "模型连接中断",
    "video_fetcher_unavailable": "看链接的插件不可用，暂时不能看链接里的视频",
    "video_fetcher_disabled": "看链接的插件没有启用，暂时不能看链接里的视频",
    "video_reader_unavailable": "找不到 ffmpeg，暂时不能看视频",
    "safety_belt": "触发了群聊安全带",
    "plugin_permission_pending": "有权限等你确认",
    "applied_not_saved": "改动已生效，但没有保存",
    "saved_not_applied": "配置已保存，但没有生效",
    "undelivered": "有通知未送达",
}


def _parts(key):
    kind, cid, *extra = key.split(":")
    if kind not in LABELS:
        raise ValueError("unknown_board_kind")
    if kind == "undelivered":
        return kind, None, None
    detail = None
    if kind in {
        "auth_invalid",
        "platform_offline",
        "plugin_permission_pending",
        "saved_not_applied",
    }:
        detail = identifier(extra[0]) if extra else None
    elif kind == "blocked" and extra:
        from .service import FATAL

        detail = extra[0] if extra[0] in FATAL else None
    return kind, identifier(cid), detail


def _item(record, level):
    kind, cid, detail = _parts(record["key"])
    action = None
    if level == "act":
        if kind == "plugin_permission_pending":
            action = {"type": "plugin", "plugin": detail}
        elif kind in {"blocked", "restart_stopped", "saved_not_applied"}:
            action = {"type": "restart"}
        else:
            action = {"type": "cli", "command": "clytie supervisor status"}
    text = " · ".join(part for part in (cid, detail, LABELS[kind]) if part)
    if kind == "model_outage" and level == "act":
        text = (
            f"她连不上模型服务已 {record['minutes']} 分钟，请检查这台机器的网络；"
            "恢复后她会补回没回上的消息"
        )
        action = {"type": "cli", "command": "clytie status"}
    if kind == "plugin_permission_pending":
        suffix = record["key"].split(":")[3:]
        if suffix == ["video_undeclared"]:
            text = missing_upload_notice(cid, detail, "video")["message"]
            if level == "act":
                action = {"type": "cli", "command": "clytie status"}
        elif suffix == ["video"]:
            text = permission_notice(cid, detail, "video.upload")["message"]
        elif suffix == ["undeclared"]:
            text = missing_upload_notice(cid, detail)["message"]
            if level == "act":
                action = {"type": "cli", "command": "clytie status"}
        elif record.get("audio_pending"):
            text = permission_notice(cid, detail, "audio.upload")["message"]
    if kind == "setting_adjusted":
        text = f"{cid} · {record.get('summary', LABELS[kind])}"
    if record.get("resolved"):
        text = "已解决 · " + text
    return dict(
        id=record["id"],
        level=level,
        kind=kind,
        companion=cid,
        text=text,
        since=record["since"],
        action=action,
    )


class Board:
    def __init__(self, home, clock, log):
        self.path = home / "supervisor/board.json"
        self.clock, self.log = clock, log
        self.active = {}
        self.info = []
        self.dirty = False
        try:
            saved = read(self.path, [])
            for record in saved[-50:]:
                _parts(record["key"])
                if datetime.fromisoformat(record["since"]).tzinfo is not None and isinstance(
                    record["id"], str
                ):
                    self.info.append(record)
        except (ValueError, KeyError, TypeError, OSError):
            self.log.warning("supervisor.board_read_failed")

    def _record(self, key, resolved=False):
        return dict(id=uuid4().hex, key=key, since=self.clock.now().isoformat(), resolved=resolved)

    def _flush(self):
        cutoff = self.clock.now() - timedelta(hours=24)
        fresh = [r for r in self.info[-50:] if datetime.fromisoformat(r["since"]) > cutoff]
        if self.dirty or len(fresh) != len(self.info):
            self.info = fresh
            try:
                write(self.path, self.info)
                self.dirty = False
            except OSError:
                # A board write must not interrupt notification cooldown or companion recovery.
                self.dirty = True
                self.log.warning("supervisor.board_write_failed")

    def sent(self, key):
        if key.partition(":")[0] not in NOTICES:
            return
        try:
            kind, cid, detail = _parts(key)
        except ValueError:
            return
        self.info.append(self._record(":".join(v for v in (kind, cid, detail) if v)))
        self.dirty = True
        self._flush()

    def _sync(self, previous, current):
        for key in sorted(previous - current):
            del self.active[key]
            self.info.append(self._record(key, resolved=True))
            self.dirty = True
        for key in sorted(current - previous):
            self.active[key] = self._record(key)
        self._flush()

    def _select(self, kinds):
        return {key for key in self.active if key.partition(":")[0] in kinds}

    def health(self, problems, undelivered, rows):
        keys = set()
        for key in problems:
            if key.partition(":")[0] in PROBLEMS:
                try:
                    kind, cid, detail = _parts(key)
                except ValueError:
                    continue
                keys.add(":".join(v for v in (kind, cid, detail) if v))
        if undelivered:
            keys.add("undelivered:instance")
        elapsed = {}
        now = self.clock.now()
        for cid, row in rows.items():
            if "video_fetcher_unavailable" in (row.get("warnings") or []):
                keys.add(f"video_fetcher_unavailable:{cid}")
            if "video_reader_unavailable" in (row.get("warnings") or []):
                keys.add(f"video_reader_unavailable:{cid}")
            if outage := row.get("model_outage"):
                duration = now - datetime.fromisoformat(outage["started_at"])
                if duration > timedelta(minutes=10):
                    elapsed[f"model_outage:{cid}"] = duration // timedelta(minutes=1)
        self._sync(
            self._select(
                PROBLEMS
                | {
                    "undelivered",
                    "model_outage",
                    "video_reader_unavailable",
                    "video_fetcher_unavailable",
                }
            ),
            keys | elapsed.keys(),
        )
        for key, minutes in elapsed.items():
            self.active[key]["minutes"] = minutes

    def permissions(self, notices):
        keys = set()
        self._sync(
            self._select({"video_fetcher_disabled"}),
            {
                "video_fetcher_disabled:" + n["companion_id"]
                for n in notices
                if n["code"] == "video_fetcher_disabled"
            },
        )
        audio = set()
        for notice in notices:
            if notice["code"] not in {
                "plugin_permission_pending",
                "audio_upload_undeclared",
                "video_upload_undeclared",
            }:
                continue
            key = f"plugin_permission_pending:{notice['companion_id']}:{notice['plugin_id']}"
            if notice["permission"] == "video.upload":
                keys.add(
                    key
                    + (
                        ":video"
                        if notice["code"] == "plugin_permission_pending"
                        else ":video_undeclared"
                    )
                )
            elif notice["code"] == "plugin_permission_pending":
                keys.add(key)
                if notice["permission"] == "audio.upload":
                    audio.add(key)
            else:
                keys.add(key + ":undeclared")
        self._sync(self._select({"plugin_permission_pending"}), keys)
        for key in keys:
            self.active[key]["audio_pending"] = key in audio

    def unsaved(self, companions):
        self._sync(
            self._select({"applied_not_saved"}), {f"applied_not_saved:{c}" for c in companions}
        )

    def setting_adjusted(self, cid, plugin, label, edit, requested_by):
        origin = "你让她改的" if requested_by == "owner" else "她自己的想法"
        record = self._record(f"setting_adjusted:{cid}")
        record["summary"] = f"{plugin} · {label}：{edit['before']} → {edit['after']} · {origin}"
        self.info.append(record)
        self.dirty = True
        self._flush()

    def config_result(self, cid, pid, result):
        key = f"saved_not_applied:{cid}:{pid}"
        if result == "saved_not_applied":
            self.active.setdefault(key, self._record(key))
        elif result == "applied":
            self._sync({key} & self.active.keys(), set())

    def restarted(self, cid):
        keys = {
            k
            for k in self.active
            if k.startswith(f"saved_not_applied:{cid}:") or k == f"applied_not_saved:{cid}"
        }
        self._sync(keys, set())

    def items(self):
        self._flush()
        return [_item(row, "act") for row in self.active.values()] + [
            _item(row, "info") for row in reversed(self.info)
        ]

    def dismiss(self, item_id):
        self._flush()
        for record in self.info:
            if record["id"] == item_id:
                keep = [row for row in self.info if row is not record]
                write(self.path, keep)
                self.info = keep
                return True
        return False
