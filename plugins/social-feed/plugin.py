"""在实例时区安排写动态的机会，持久化时间和收据引用。"""

import asyncio
from datetime import datetime, time, timedelta, timezone

from clytie.sdk.context import ServiceUnavailable

TOPICS = {
    "minimum": "今天可以发一条动态，写写在做的事、想到的事或看到的东西，也可以配张自己画的图。",
    "chance": "你有点想发条动态。想发就发，没什么想说的就不发。",
}


class Plugin:
    async def start(self, ctx):
        self.ctx = ctx
        self.lock = asyncio.Lock()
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
        if self.minimum > self.maximum or self.start_hour == self.end_hour:
            self.error = "invalid_configuration"
            return
        now = ctx.clock.now()
        self.started_at = now
        self.refresh(now)
        self.state["queue"] = [s for s in self.state["queue"] if self.at(s) >= now]
        await self.save()

    async def stop(self):
        async with self.lock:
            if not self.error:
                await self.save()

    async def save(self):
        await self.ctx.storage.set("schedule", self.state)

    @staticmethod
    def at(slot):
        return datetime.fromisoformat(slot["at"])

    def active(self, instant):
        wall = instant.astimezone(self.ctx.clock.local_tz).time()
        if self.start_hour < self.end_hour:
            return self.start_hour <= wall < self.end_hour
        return wall >= self.start_hour or wall < self.end_hour

    def refresh(self, now):
        tz = self.ctx.clock.local_tz
        day = now.astimezone(tz).date()
        if self.state.get("day") == day.isoformat():
            return
        first = datetime.combine(day, time(), tz).astimezone(timezone.utc)
        end = datetime.combine(day + timedelta(days=1), time(), tz).astimezone(timezone.utc)
        # 在 UTC 轴上枚举当天实际存在的分钟，涵盖夏令时切换和跨午夜的活跃时段。
        minutes = []
        while first < end:
            if self.active(first):
                minutes.append(first)
            first += timedelta(minutes=1)
        schedule = []
        if minutes:
            if self.minimum:
                instant = self.ctx.random.choice(minutes[: (len(minutes) + 1) // 2])
                schedule.append({"kind": "minimum", "at": instant.isoformat()})
            for _ in range(self.ctx.config.get("chances_per_day", 3)):
                instant = self.ctx.random.choice(minutes)
                schedule.append({"kind": "chance", "at": instant.isoformat()})
        schedule.sort(key=self.at)
        self.state = dict(
            day=day.isoformat(),
            schedule=schedule,
            queue=list(schedule),
            submitted=0,
            declined=0,
            pending=None,
        )

    def schedule_minimum(self, instant):
        local = instant.astimezone(self.ctx.clock.local_tz)
        if (
            instant >= self.started_at
            and self.active(instant)
            and local.date().isoformat() == self.state["day"]
        ):
            self.state["queue"].append({"kind": "minimum", "at": instant.isoformat()})
            self.state["queue"].sort(key=self.at)

    async def reconcile(self, now):
        pending = self.state["pending"]
        outcome = await self.ctx.feed.result(pending["trace"])
        if outcome.status == "pending":
            return
        stats = await self.ctx.feed.stats()
        self.state["pending"] = None
        if outcome.status == "declined":
            self.state["declined"] += 1
        if pending["kind"] == "minimum" and stats.sent_today < self.minimum:
            if outcome.status in {"sent", "unknown"}:
                self.schedule_minimum((stats.last_sent_at or now) + self.gap)
            elif outcome.status != "not_found":
                self.schedule_minimum(now + self.retry)
        await self.save()
        return stats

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
                await self.save()  # 提交前消费该机会，崩溃后不重放。
                if not self.active(now) or stats.sent_today >= self.maximum:
                    continue
                minimum = slot["kind"] == "minimum"
                if minimum and stats.sent_today >= self.minimum:
                    continue
                if (
                    (not minimum or stats.sent_today)
                    and stats.last_sent_at
                    and now < stats.last_sent_at + self.gap
                ):
                    if minimum:
                        self.schedule_minimum(stats.last_sent_at + self.gap)
                        await self.save()
                    continue
                try:
                    submission = await self.ctx.feed.submit(
                        topic=self.topics[slot["kind"]],
                        reason=slot["kind"],
                        tools=True,
                    )
                except ValueError:
                    self.error = "invalid_configuration"
                    return
                except ServiceUnavailable:
                    if minimum:
                        self.schedule_minimum(now + self.retry)
                        await self.save()
                    return
                self.state["submitted"] += 1
                if submission.status == "accepted":
                    self.state["pending"] = {"kind": slot["kind"], "trace": submission.trace_id}
                elif minimum:
                    self.schedule_minimum(now + self.retry)
                await self.save()
                return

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
                    "schedule": self.state.get("schedule", []),
                    "submitted_today": self.state.get("submitted", 0),
                    "sent_today": stats.sent_today,
                    "declined_today": self.state.get("declined", 0),
                    "next_at": queue[0]["at"] if queue else None,
                    "configuration_error": self.error,
                },
            }
