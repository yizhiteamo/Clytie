"""CLI model factory and manual checks. Bindings share one reader per profile."""

import asyncio
import json
import secrets

from clytie.sdk.immutable import thaw

from .checks import checkpoint, environment, fingerprint, key
from .model import Model
from .profiles import profiles
from .quota import Reader, history
from .resident import Resident
from .runner import CheckFailed, clean_stale


class Environment:
    """Share a single version/image lookup per effective profile, never per request."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.retry_at = None
        self.result = None

    async def read(self, ctx, profile):
        clock = ctx.clock
        if self.result is not None or (
            self.retry_at is not None and clock.monotonic() < self.retry_at
        ):
            return self.result
        self.retry_at = clock.monotonic() + 300
        # The host gives start() ten seconds including cancellation and cleanup.
        probe = asyncio.create_task(environment(ctx, profile, {}, startup=True))
        timer = asyncio.create_task(clock.sleep(6))
        try:
            await asyncio.wait([probe, timer], return_when=asyncio.FIRST_COMPLETED)
            if probe.done():
                self.result = probe.result()
        except (CheckFailed, TimeoutError, OSError, ValueError):
            pass
        finally:
            probe.cancel()
            timer.cancel()
            await asyncio.gather(probe, timer, return_exceptions=True)
        return self.result


class Plugin:
    # One host-loaded plugin class for all its bindings in this companion.
    shared = {}

    def __init__(self):
        self.task = None
        self.session = None

    def resident_names(self):
        return {
            name
            for (path, _), state in self.shared.items()
            if path == self.ctx.storage.path
            for binding in state["bindings"]
            for name in binding.resident_profiles
        }

    async def start(self, ctx):
        self.ctx = ctx
        self.profiles = profiles(thaw(ctx.config))
        await asyncio.to_thread(clean_stale, ctx)

        cfg = ctx.config
        name = cfg.get("profile")
        model = cfg.get("model")
        self.shared_key = (ctx.storage.path, name)
        state = self.shared.setdefault(self.shared_key, {"bindings": set(), "environments": {}})
        p = self.profiles.get(name)
        self.backend = Model(
            ctx,
            p,
            name,
            model,
            cfg.get("reasoning_effort"),
            state.setdefault("gate", asyncio.Semaphore(p["max_concurrent"] if p else 1)),
        )
        state["bindings"].add(self.backend)
        self.backend.resident_profiles = {
            key for key, value in self.profiles.items() if value.get("resident")
        }
        residents = self.resident_names()
        if len(residents) > 1:
            peers = [other for (path, _), other in self.shared.items() if path == ctx.storage.path]
            for peer in peers:
                for b in peer["bindings"]:
                    if b.name in residents and b.profile and b.profile.get("resident"):
                        b.blocked = "multiple_resident"
                        b.verify = None
                if "resident" in peer:
                    if "reader" in peer:
                        await peer.pop("reader").stop()
                    await peer.pop("resident").stop()
            if p and p.get("resident"):
                return
        if not p or not model or self.backend.blocked == "unisolated_agent":
            return
        saved = await ctx.storage.get(key(name, model))
        if (
            not saved
            or saved.get("passed") is not True
            or saved.get("scope") != "full"
            or not saved.get("fingerprint")
        ):
            return
        # Pin the approval at startup. A later check must not activate a running binding.
        self.expected = saved["fingerprint"]
        self.probe = state["environments"].setdefault(fingerprint(p, "", "", None), Environment())
        self.backend.blocked = None
        self.backend.verify = self.verify
        await self.verify()
        if self.backend.warning and not self.backend.blocked and not state.get("warned"):
            ctx.log.warning("unisolated_agent", profile=name)
            state["warned"] = True

    async def verify(self):
        backend = self.backend
        async with self.probe.lock:
            if backend.verify is None:
                return
            before = self.ctx.clock.monotonic()
            result = await self.probe.read(self.ctx, backend.profile)
            if result is None:
                return
            image, version = result
            if fingerprint(backend.profile, backend.model, version, image) != self.expected:
                backend.blocked = "check_required"
            else:
                backend.image = image
                state = self.shared[self.shared_key]
                if backend.profile.get("resident"):
                    if "resident" not in state:
                        state["resident"] = Resident(self.ctx, backend.profile, image)
                    backend.resident = state["resident"]
                    # The host bounds the entire plugin start, including the image probe.
                    remaining = 8 - (self.ctx.clock.monotonic() - before)
                    if not await backend.resident.ensure(timeout=max(0, min(6, remaining))):
                        return
                if backend.profile.get("quota"):
                    if "reader" not in state:
                        reader = Reader(
                            self.ctx, backend.name, backend.profile, image, backend.resident
                        )
                        await reader.load()
                        state["reader"] = reader
                    backend.reader = state["reader"]
            backend.verify = None

    def create_model(self):
        return self.backend

    async def stop(self):
        if hasattr(self, "shared_key"):
            state = self.shared[self.shared_key]
            state["bindings"].discard(self.backend)
            if not state["bindings"]:
                del self.shared[self.shared_key]
                if "reader" in state:
                    await state["reader"].stop()
                if "resident" in state:
                    await state["resident"].stop()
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
        residents = self.resident_names()
        for name, profile in self.profiles.items():
            last = await self.ctx.storage.get("checkpoint:" + name)
            snapshots = await history(self.ctx, name)
            state = self.shared.get((self.ctx.storage.path, name), {})
            environments = {}
            for binding in state.get("bindings", ()):
                if not binding.model:
                    continue
                # Another binding of this model may already have verified the shared probe.
                if binding.verify is not None or (
                    not binding.blocked and binding.resident and not binding.resident.connection
                ):
                    environments.setdefault(binding.model, "environment_pending")
                else:
                    environments[binding.model] = binding.blocked or "verified"
            rows[name] = dict(
                environment=next(iter(environments.values()), "unbound")
                if len(set(environments.values())) <= 1
                else environments,
                quota=thaw(snapshots[-1]) if snapshots else "无",
                last_error=await self.ctx.storage.get("last_error:" + name),
                runner=profile["runner"]["kind"],
                agent=profile["agent"],
                checkpoint=thaw(last) if last is not None else None,
            )
            if name in residents:
                service = state.get("resident")
                rows[name]["resident"] = (
                    service.status()
                    if service
                    else dict(uptime_seconds=None, last_rebuild_reason=None)
                )
                if len(residents) > 1:
                    rows[name]["environment"] = "multiple_resident"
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
