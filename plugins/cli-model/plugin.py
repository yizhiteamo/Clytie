"""CLI model factory and manual checks. Bindings share one reader per profile."""

import asyncio
import json
import secrets

from clytie.sdk.immutable import thaw

from .checks import checkpoint, environment, fingerprint, key
from .model import Model
from .profiles import profiles
from .quota import Reader, history
from .runner import CheckFailed, clean_stale


class Plugin:
    # One host-loaded plugin class for all its bindings in this companion.
    shared = {}

    def __init__(self):
        self.task = None
        self.session = None

    async def start(self, ctx):
        self.ctx = ctx
        self.profiles = profiles(thaw(ctx.config))
        await asyncio.to_thread(clean_stale, ctx)

        cfg = ctx.config
        name = cfg.get("profile")
        model = cfg.get("model")
        self.shared_key = (ctx.storage.path, name)
        state = self.shared.setdefault(self.shared_key, {"refs": 0})
        state["refs"] += 1
        p = self.profiles.get(name)
        self.backend = Model(
            ctx,
            p,
            name,
            model,
            cfg.get("reasoning_effort"),
            state.setdefault("gate", asyncio.Semaphore(p["max_concurrent"] if p else 1)),
        )
        if not p or not model or self.backend.blocked == "unisolated_agent":
            return
        try:
            image, version = await environment(ctx, p, {}, startup=True)
        except (CheckFailed, TimeoutError, OSError, ValueError):
            self.backend.blocked = "unavailable"
            return
        saved = await ctx.storage.get(key(name, model))
        if (
            not saved
            or not saved.get("passed")
            or saved.get("scope") != "full"
            or saved.get("fingerprint") != fingerprint(p, model, version, image)
        ):
            return
        self.backend.image = image
        self.backend.blocked = None
        if p.get("quota"):
            if "reader" not in state:
                state["reader"] = Reader(ctx, name, p, image)
                await state["reader"].load()
            self.backend.reader = state["reader"]

    def create_model(self):
        return self.backend

    async def stop(self):
        if hasattr(self, "shared_key"):
            state = self.shared[self.shared_key]
            state["refs"] -= 1
            if not state["refs"]:
                del self.shared[self.shared_key]
                if "reader" in state:
                    await state["reader"].stop()
            del self.shared_key
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def check(self, request):
        data = request.get("json") or {}
        if not isinstance(data, dict) or set(data) - {"profile", "model"}:
            return {"status": 400, "json": {"code": "invalid_request"}}
        name = data.get("profile")
        model = data.get("model", self.ctx.config.get("model"))
        if (
            not isinstance(name, str)
            or name not in self.profiles
            or not isinstance(model, str)
            or not model.strip()
            or model.startswith("-")
        ):
            return {"status": 400, "json": {"code": "invalid_request"}}
        if self.task and not self.task.done():
            return {"status": 409, "json": {"code": "busy"}}
        self.session = secrets.token_hex(16)
        self.task = asyncio.create_task(checkpoint(self.ctx, self.profiles[name], name, model))
        return {"status": 200, "json": {"session": self.session}}

    async def progress(self, request):
        if not self.task or (request.get("query") or {}).get("session") != self.session:
            return {"status": 404, "json": {"code": "unknown_check"}}
        job = self.task
        if not job.done():
            await self.ctx.clock.sleep(0.5)
        if not job.done():
            return {"status": 200, "json": {"state": "checking"}}
        if job.cancelled() or job.exception():
            return {"status": 409, "json": {"code": "check_failed"}}
        return {"status": 200, "json": {"state": "done", "report": job.result()}}

    async def status(self, request):
        rows = {}
        for name, profile in self.profiles.items():
            last = await self.ctx.storage.get("checkpoint:" + name)
            snapshots = await history(self.ctx, name)
            rows[name] = dict(
                quota=thaw(snapshots[-1]) if snapshots else "无",
                last_error=await self.ctx.storage.get("last_error:" + name),
                runner=profile["runner"]["kind"],
                agent=profile["agent"],
                checkpoint=thaw(last) if last is not None else None,
            )
        return {"status": 200, "json": {"profiles": rows}}

    async def status_cli(self, args, api):
        if "companion" in args:
            companions = [args["companion"]]
        else:
            response = await api.request("GET", "/api/v1/status")
            if not response.json.get("ok"):
                return 1
            companions = response.json["result"]["companions"]
        results = {}
        for cid in companions:
            response = await api.request(
                "GET", f"/api/v1/companions/{cid}/plugins/cli-model/status"
            )
            if response.json.get("ok"):
                results[cid] = thaw(response.json["result"])
        print(json.dumps(results, ensure_ascii=False))
        return int(not results)

    async def check_cli(self, args, api):
        path = f"/api/v1/companions/{args['companion']}/plugins/cli-model/check"
        response = await api.request(
            "POST", path, json={k: v for k, v in args.items() if k != "companion"}
        )
        if not response.json.get("ok"):
            return 1
        query = {"session": response.json["result"]["session"]}
        while True:
            response = await api.request("GET", path + "/status", query=query)
            if not response.json.get("ok"):
                return 1
            result = response.json["result"]
            if result["state"] == "done":
                report = thaw(result["report"])
                print(json.dumps(report, ensure_ascii=False))
                return int(not report["passed"])
