"""在实例时区安排写动态的机会，持久化时间和收据引用。"""

import asyncio
from copy import copy
from datetime import datetime, time, timedelta, timezone

from clytie.sdk.context import ServiceUnavailable

LABELS = {"minimum": "保底动态", "chance": "想发就发", "comic": "小剧场"}
GENRES = ("冒险探索", "悬疑解谜", "比赛对决", "节日活动", "某个角色的单人故事", "日常小事")
TOPICS = {
    "main": (
        "今天是你的主线更新日。接着画主线的下一话，发到动态；"
        "主线已经完结或者没有主线，就画一个番外。没想好就不画。"
    ),
    "comic": "你有点想画个小剧场发到动态。可以是独立的短篇，也可以接着画你的连载；没什么想画的就不画。",
    "minimum": "今天可以发一条动态，写写在做的事、想到的事或看到的东西，也可以配张自己画的图。",
    "chance": "你有点想发条动态。想发就发，没什么想说的就不发。",
}


def minutes_since(start, wall):
    return ((wall.hour - start.hour) * 60 + wall.minute - start.minute) % (24 * 60)


class Plugin:
    async def start(self, ctx):
        self.ctx = ctx
        self.lock = asyncio.Lock()
        self.comic_days = ctx.config.get("comic_days_per_week", 3)
        self.main_days = min(self.comic_days, ctx.config.get("main_days_per_week", 0))
        self.genres = list(dict.fromkeys(ctx.config.get("comic_genres", GENRES)))
        # 题材使用独立的随机序列，保持原有排期的抽取顺序。
        self.genre_random = copy(ctx.random)
        self.minimum = ctx.config.get("min_daily", 1)
        self.maximum = ctx.config.get("max_daily", 5)
        self.gap = timedelta(minutes=ctx.config.get("min_gap_minutes", 120))
        self.retry = timedelta(minutes=ctx.config.get("retry_minutes", 90))
        self.topics = {**TOPICS, **ctx.config.get("topics", {})}
        self.error = None
        self.state = await ctx.storage.get("schedule") or {}
        hours = ctx.config.get("active_hours", {})
        self.start_hour = time.fromisoformat(hours.get("from", "10:00"))
        self.end_hour = time.fromisoformat(hours.get("to", "23:00"))
        self.comic_start, self.comic_end = self.start_hour, self.end_hour
        if window := ctx.config.get("comic_window"):
            self.comic_start = time.fromisoformat(window["start"])
            self.comic_end = time.fromisoformat(window["end"])
        # 从活跃时段起点算偏移量，跨午夜时也要检查完整区间。
        offset = minutes_since(self.start_hour, self.comic_start)
        duration = minutes_since(self.comic_start, self.comic_end)
        if (
            self.minimum > self.maximum
            or not duration
            or offset + duration > minutes_since(self.start_hour, self.end_hour)
        ):
            self.error = "invalid_configuration"
            return
        now = ctx.clock.now()
        self.started_at = now
        previous_panel = self.state.get("panel")
        self.refresh(now, starting=True)
        if self.state["panel"] is previous_panel:
            for slot in self.state["queue"]:
                if self.at(slot) < now:
                    previous_panel["past"].append(self.panel_slot(slot, "skipped"))
        self.state["queue"] = [s for s in self.state["queue"] if self.at(s) >= now]
        await self.save()

    async def stop(self):
        async with self.lock:
            if not self.error:
                await self.save()

    async def save(self):
        self.state["panel"]["queue"] = [self.panel_slot(s, "planned") for s in self.state["queue"]]
        await self.ctx.storage.set("schedule", self.state)

    def panel_slot(self, slot, state):
        at = self.at(slot).astimezone(self.ctx.clock.local_tz).strftime("%H:%M")
        return {"at": at, "kind": slot["kind"], "state": state}

    @staticmethod
    def at(slot):
        return datetime.fromisoformat(slot["at"])

    def active(self, instant, kind=None, *, since=None):
        wall = instant.astimezone(self.ctx.clock.local_tz).time()
        start, end = self.start_hour, self.end_hour
        if kind == "comic":
            start, end = self.comic_start, self.comic_end
        if start < end:
            return start <= wall < end
        # 同一自然日里，凌晨的机会不能推迟到当晚的新一段小剧场时段。
        if kind == "comic" and since and "comic_window" in self.ctx.config:
            if since.astimezone(self.ctx.clock.local_tz).time() < end <= wall:
                return False
        return wall >= start or wall < end

    def choose_days(self, previous, candidates, count, today):
        # 重启保留排期。修改天数时只抽增减的部分，不给过去的日期新增安排。
        if len(previous) > count:
            past = [d for d in previous if d < today][:count]
            future = [d for d in previous if d >= today]
            return sorted(past + self.ctx.random.sample(future, count - len(past)))
        available = [d for d in candidates if d >= today and d not in previous]
        extra = min(len(available), count - len(previous))
        return sorted(previous + self.ctx.random.sample(available, extra))

    def refresh(self, now, *, starting=False):
        tz = self.ctx.clock.local_tz
        day = now.astimezone(tz).date()
        monday = (day - timedelta(days=day.weekday())).isoformat()
        new_week = self.state.get("week") != monday
        today = day.isoformat()
        if new_week or starting:
            remaining = [(day + timedelta(days=i)).isoformat() for i in range(7 - day.weekday())]
            comics = [] if new_week else self.state.get("comic_days", [])
            main = [] if new_week else self.state.get("main_days", [])
            self.state["week"] = monday
            comics = self.choose_days(comics, remaining, self.comic_days, today)
            self.state["comic_days"] = comics
            self.state["main_days"] = self.choose_days(
                [d for d in main if d in comics], comics, self.main_days, today
            )
        same_day = self.state.get("day") == today
        if not same_day or "panel" not in self.state:
            self.state["panel"] = {"past": [], "pending": None, "queue": []}
        comic_day = today in self.state["comic_days"]
        if same_day and "comic_at" in self.state:
            if not starting:
                return
            queued = next((s for s in self.state["queue"] if s["kind"] == "comic"), None)
            if (
                comic_day
                and self.state["comic_at"]
                and (not queued or self.at(queued) < now or self.active(self.at(queued), "comic"))
            ):
                return
            for key in ("queue", "schedule"):
                self.state[key] = [s for s in self.state[key] if s["kind"] != "comic"]
            self.state["comic_at"] = None
            panel = self.state["panel"]
            if (
                not comic_day
                or (panel["pending"] and panel["pending"]["kind"] == "comic")
                or any(s["kind"] == "comic" for s in panel["past"])
            ):
                return
        first = datetime.combine(day, time(), tz).astimezone(timezone.utc)
        end = datetime.combine(day + timedelta(days=1), time(), tz).astimezone(timezone.utc)
        # 在 UTC 轴上枚举当天实际存在的分钟，涵盖夏令时切换和跨午夜的活跃时段。
        minutes = []
        while first < end:
            if self.active(first):
                minutes.append(first)
            first += timedelta(minutes=1)
        if not same_day:
            self.state.update(
                day=today,
                schedule=[],
                queue=[],
                submitted=0,
                declined=0,
                pending=None,
                comic_genre=None,
            )
        schedule = []
        if minutes and not same_day:
            if self.minimum:
                instant = self.ctx.random.choice(minutes[: (len(minutes) + 1) // 2])
                schedule.append({"kind": "minimum", "at": instant.isoformat()})
            for _ in range(self.ctx.config.get("chances_per_day", 3)):
                instant = self.ctx.random.choice(minutes)
                schedule.append({"kind": "chance", "at": instant.isoformat()})
        self.state["comic_at"] = None
        comic_minutes = [m for m in minutes if self.active(m, "comic")] if comic_day else []
        if comic_minutes:
            instant = self.ctx.random.choice(comic_minutes)
            self.state["comic_at"] = instant.isoformat()
            schedule.append({"kind": "comic", "at": instant.isoformat()})
        for key in ("schedule", "queue"):
            self.state[key] = sorted([*self.state[key], *schedule], key=self.at)

    def reschedule(self, instant, kind="minimum", *, retried=False):
        local = instant.astimezone(self.ctx.clock.local_tz)
        if (
            instant >= self.started_at
            and self.active(instant, kind, since=self.ctx.clock.now())
            and local.date().isoformat() == self.state["day"]
        ):
            slot = {"kind": kind, "at": instant.isoformat()}
            if kind == "comic":
                self.state["comic_at"] = slot["at"]
                if retried:
                    slot["retried"] = True
            self.state["queue"].append(slot)
            self.state["queue"].sort(key=self.at)

    async def reconcile(self, now):
        pending = self.state["pending"]
        outcome = await self.ctx.feed.result(pending["trace"])
        if outcome.status == "pending":
            return
        stats = await self.ctx.feed.stats()
        self.state["pending"] = None
        panel = self.state["panel"]
        if panel["pending"] is not None:
            entry = panel["pending"]
            entry["state"] = "done" if outcome.status in {"sent", "unknown"} else "skipped"
            panel["past"].append(entry)
            panel["pending"] = None
        if outcome.status == "declined":
            self.state["declined"] += 1
        if pending["kind"] == "minimum" and stats.sent_today < self.minimum:
            if outcome.status in {"sent", "unknown"}:
                self.reschedule((stats.last_sent_at or now) + self.gap)
            elif outcome.status != "not_found":
                self.reschedule(now + self.retry)
        await self.save()
        return stats

    def topic(self, kind):
        if kind != "comic":
            return self.topics[kind]
        if self.state["day"] in self.state["main_days"]:
            return self.topics["main"]
        if not self.genres:
            return self.topics["comic"]
        # 同一次机会的忙碌重试沿用原题材，只有成功交给她才会影响下一次。
        if self.state.get("comic_genre") not in self.genres:
            choices = [g for g in self.genres if g != self.state.get("last_genre")]
            self.state["comic_genre"] = self.genre_random.choice(choices or self.genres)
        return self.topics["comic"] + "这次可以试试：" + self.state["comic_genre"]

    async def on_tick(self, tick):
        async with self.lock:
            if self.error:
                return
            now = self.ctx.clock.now()
            old_day = self.state.get("day")
            self.refresh(now)
            if self.state["day"] != old_day:
                await self.save()
            if self.state["pending"]:
                stats = await self.reconcile(now)
                if stats is None:
                    return
            else:
                stats = await self.ctx.feed.stats()
            queue = self.state["queue"]
            while queue and self.at(queue[0]) <= now:
                slot = queue.pop(0)
                panel = self.state["panel"]
                panel["past"].append(self.panel_slot(slot, "skipped"))
                await self.save()  # 提交前消费该机会，崩溃后不重放。
                if stats.sent_today >= self.maximum or not self.active(
                    now, slot["kind"], since=self.at(slot)
                ):
                    continue
                minimum = slot["kind"] == "minimum"
                if minimum and stats.sent_today >= self.minimum:
                    continue
                if (
                    (not minimum or stats.sent_today)
                    and stats.last_sent_at
                    and now < stats.last_sent_at + self.gap
                ):
                    if minimum or slot["kind"] == "comic":
                        self.reschedule(
                            stats.last_sent_at + self.gap,
                            slot["kind"],
                            retried=slot.get("retried", False),
                        )
                        await self.save()
                    continue
                try:
                    submission = await self.ctx.feed.submit(
                        topic=self.topic(slot["kind"]),
                        reason=slot["kind"],
                        tools=True,
                    )
                except ValueError:
                    self.error = "invalid_configuration"
                    return
                except ServiceUnavailable:
                    if minimum:
                        self.reschedule(now + self.retry)
                        await self.save()
                    return
                self.state["submitted"] += 1
                if submission.status == "accepted":
                    if (
                        slot["kind"] == "comic"
                        and self.state["day"] not in self.state["main_days"]
                        and self.genres
                    ):
                        self.state["last_genre"] = self.state["comic_genre"]
                    self.state["pending"] = {"kind": slot["kind"], "trace": submission.trace_id}
                    panel["past"].pop()
                    panel["pending"] = self.panel_slot(slot, "planned")
                elif minimum:
                    self.reschedule(now + self.retry)
                elif (
                    slot["kind"] == "comic"
                    and submission.status in {"busy", "paused"}
                    and not slot.get("retried")
                ):
                    self.reschedule(now + self.retry, "comic", retried=True)
                await self.save()
                return

    async def schedule_panel(self, request):
        async with self.lock:
            result = {"items": [], "bands": [], "quotas": []}
            if not self.error:
                day = self.state["day"]
                self.refresh(self.ctx.clock.now())
                if day != self.state["day"]:
                    await self.save()
                panel = self.state["panel"]
                slots = [*panel["past"]]
                if panel["pending"]:
                    slots.append(panel["pending"])
                slots.extend(panel["queue"])
                result["items"] = [
                    {"at": slot["at"], "label": LABELS[slot["kind"]], "state": slot["state"]}
                    for slot in sorted(slots[-30:], key=lambda s: s["at"])
                ]
                comic_day = self.state["day"] in self.state["comic_days"]
                result["bands"].append(
                    {
                        "start": self.start_hour.strftime("%H:%M"),
                        "end": self.end_hour.strftime("%H:%M"),
                        "label": "小剧场日 · 活跃时间" if comic_day else "活跃时间",
                    }
                )
            stats = await self.ctx.feed.stats()
            result["quotas"].append(
                {"label": "动态", "used": stats.sent_today, "limit": self.maximum}
            )
            return {"status": 200, "json": result}

    async def status(self, request):
        async with self.lock:
            if not self.error:
                day = self.state["day"]
                self.refresh(self.ctx.clock.now())
                if day != self.state["day"]:
                    await self.save()
            stats = await self.ctx.feed.stats()
            queue = self.state.get("queue", [])
            return {
                "status": 200,
                "json": {
                    "comic_days": self.state.get("comic_days", []),
                    "main_days": self.state.get("main_days", []),
                    "comic_at": self.state.get("comic_at"),
                    "schedule": self.state.get("schedule", []),
                    "submitted_today": self.state.get("submitted", 0),
                    "sent_today": stats.sent_today,
                    "declined_today": self.state.get("declined", 0),
                    "next_at": queue[0]["at"] if queue else None,
                    "configuration_error": self.error,
                },
            }
