"""仅暴露声明且授权的方法；外部能力由本体注入。"""

import asyncio
import re
from functools import partial
from random import Random
from types import SimpleNamespace

from clytie.sdk.context import ServiceUnavailable, validate_feed, validate_proactive
from clytie.sdk.immutable import FrozenDict
from clytie.sdk.types import (
    AssetRef,
    FeedStats,
    HttpResponse,
    ModelTurn,
    ProactiveOutcome,
    ProactiveSubmission,
    ProcessResult,
)

from .invocations import AppearanceReader, current_cache, current_frame, current_writes
from .memory import memory_view
from .support import json_copy, timed
from .surface import surface


class BackendUnavailable(ValueError):
    def __init__(self, permission):
        self.permission = permission
        super().__init__("backend_unavailable")


class AssetWriter:
    def __init__(self, backend, cid, pid, host):
        self._backend = backend
        self._host = host
        self._cid, self._pid = cid, pid

    async def put(self, data, media_type, origin):
        cache = current_cache(self._cid, self._pid)
        raw = bytes(data)
        frame = current_frame(self._cid, self._pid) if cache else None
        download = frame.downloads.pop(asyncio.current_task(), None) if frame else None
        # A page GET can turn out to be a direct image. Check before any eviction.
        if cache and media_type.startswith("image/"):
            if len(raw) > self._host.material_image_fetcher(self._cid).max_bytes:
                raise ServiceUnavailable("web_image_too_large")
        ref = AssetRef.model_validate(await (cache or self._backend).put(raw, media_type, origin))
        writes = current_writes(self._cid, self._pid)
        if writes is not None:
            writes[ref.asset_id] = ref
            if download and download[0] == raw:
                frame.image_urls[ref.asset_id] = download[1]
        return ref


class Peer:
    def __init__(self, backend):
        self._backend = backend

    async def send(self, companion_id, kind, payload):
        result = await self._backend.send(companion_id, kind, json_copy(payload))
        if not isinstance(result, str):
            raise ValueError("peer must return a request id")
        return result

    async def request(self, companion_id, kind, payload, timeout_s):
        return json_copy(
            await self._backend.request(companion_id, kind, json_copy(payload), timeout_s)
        )


class Proactive:
    def __init__(self, backend):
        self._backend = backend

    async def submit(
        self, conversation_id, *, topic=None, material=None, parts=None, reason, tools=False
    ):
        validate_proactive(topic=topic, material=material, parts=parts, tools=tools)
        result = await self._backend.submit(
            conversation_id,
            topic=topic,
            material=json_copy(material),
            parts=parts,
            reason=reason,
            tools=tools,
        )
        return ProactiveSubmission.model_validate(result)

    async def result(self, trace_id):
        return ProactiveOutcome.model_validate(await self._backend.result(trace_id))


class Feed:
    def __init__(self, backend):
        self._backend = backend

    async def submit(self, *, topic, reason, tools=False):
        validate_feed(topic=topic, reason=reason, tools=tools)
        result = await self._backend.submit(topic=topic, reason=reason, tools=tools)
        return ProactiveSubmission.model_validate(result)

    async def result(self, trace_id):
        return ProactiveOutcome.model_validate(await self._backend.result(trace_id))

    async def stats(self):
        return FeedStats.model_validate(await self._backend.stats())


class Context(SimpleNamespace):
    def __setattr__(self, name, value):
        raise AttributeError("plugin context is immutable")

    def __delattr__(self, name):
        raise AttributeError("plugin context is immutable")


class ReadAssets:
    def __init__(self, backend, cid, pid):
        self._backend = backend
        self._cid, self._pid = cid, pid

    def _grant(self, asset_id):
        frame = current_frame(self._cid, self._pid, for_assets=True)
        return frame.lookup(asset_id) if frame is not None else None

    def _require(self, asset_id):
        if self._backend is None:
            raise KeyError(asset_id)

    async def info(self, asset_id):
        grant = self._grant(asset_id)
        if grant is not None:
            return grant.ref.model_copy(update={"asset_id": asset_id})
        self._require(asset_id)
        return AssetRef.model_validate(await self._backend.info(asset_id))

    async def read(self, asset_id):
        grant = self._grant(asset_id)
        if grant is not None:
            frame = current_frame(self._cid, self._pid, for_assets=True)
            result = await grant.read()
            frame.check()
            return result
        self._require(asset_id)
        result = await self._backend.read(asset_id)
        if not isinstance(result, bytes):
            raise ValueError("asset backend must return bytes")
        return result

    async def path(self, asset_id):
        if self._grant(asset_id) is not None:
            raise PermissionError("temporary_asset_has_no_path")
        self._require(asset_id)
        path = await self._backend.path(asset_id)
        if not path.is_file() or path.stat().st_mode & 0o222:
            raise ValueError("asset backend path must be read-only")
        return path


class Events:
    def __init__(self, host, companion_id, plugin_id, names):
        self._host, self._companion, self._plugin = host, companion_id, plugin_id
        self._names = tuple(names)

    async def publish(self, name, payload):
        if not name.startswith(self._plugin + "."):
            raise ValueError("event must use plugin prefix")
        if not self._host.matches(name, self._names):
            raise ValueError("event must be declared in the manifest")
        await self._host.emit(self._companion, name, json_copy(payload), self._plugin)


class State:
    def __init__(self, host, runtime):
        self._host, self._runtime = host, runtime
        self._companion, self._plugin = runtime.companion_id, runtime.manifest.id

    async def set(self, payload):
        payload = json_copy(payload)
        if not isinstance(payload, dict):
            raise ValueError("plugin state must be a JSON object")
        # Keep the failed attempt's report even if cleanup publishes another SDK row.
        if not self._runtime.cleaning_start and self._runtime.status != "start_failed":
            self._runtime.reported_state = payload
        self._host.states.setdefault(self._companion, {})[self._plugin] = payload
        await self._host.emit(
            self._companion,
            "companion.state_changed",
            {
                "companion_id": self._companion,
                "plugin_id": self._plugin,
                "state": payload,
            },
        )


class ServiceProxy:
    def __init__(self, host, companion, caller, provider, name, methods):
        self._host, self._companion, self._provider = host, companion, provider
        self._caller = caller
        self._name, self._methods = name, tuple(methods)

    async def call(self, method, args):
        if method not in self._methods:
            raise ValueError("undeclared service method")
        args = json_copy(args)
        if not isinstance(args, dict):
            raise ValueError("service arguments must be a JSON object")
        try:
            result = await self._host.invoke(
                self._companion,
                self._provider,
                "service",
                self._name,
                method,
                args,
                service_caller=current_frame(self._companion, self._caller),
            )
        except self._host.failure_type as exc:
            raise ServiceUnavailable(self._name) from exc
        if not isinstance(result, dict):
            raise ServiceUnavailable(self._name)
        return json_copy(result)


class Services:
    def __init__(self, host, companion, caller, available):
        self._host, self._companion = host, companion
        self._proxies = {
            name: ServiceProxy(host, companion, caller, provider, name, methods)
            for name, (provider, methods) in available.items()
        }

    def get(self, name):
        proxy = self._proxies.get(name)
        if proxy is None or not self._host.is_active(self._companion, proxy._provider):
            return None
        return surface(proxy, ("call",))


class Subprocess:
    def __init__(self, backend, path, clock, pool):
        self._backend, self._path, self._clock = backend, path, clock
        self._pool = pool

    @staticmethod
    def _validate(args, env):
        if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
            raise ValueError("subprocess args must be a nonempty string list")
        if env is not None and (
            not isinstance(env, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())
        ):
            raise ValueError("subprocess environment must contain strings")

    async def start(self, args, *, env=None, max_line_bytes=16 * 1024 * 1024):
        self._validate(args, env)
        if type(max_line_bytes) is not int or max_line_bytes < 1:
            raise ValueError("invalid subprocess line limit")
        handle = await self._pool.start(
            self._backend.start,
            list(args),
            cwd=self._path,
            env=dict(env) if env is not None else None,
            max_line_bytes=max_line_bytes,
        )
        return surface(handle, ("write", "read_line", "stop"), properties=("returncode",))

    async def run(
        self,
        args,
        *,
        timeout_s,
        env=None,
        max_output_bytes=10 * 1024 * 1024,
        input=None,
        inherit_env=True,
    ):
        if input is not None and not isinstance(input, bytes):
            raise TypeError("process input must be bytes")
        if type(inherit_env) is not bool:
            raise TypeError("inherit_env must be a boolean")
        self._validate(args, env)
        if timeout_s <= 0 or max_output_bytes < 0:
            raise ValueError("invalid subprocess budget")
        result = ProcessResult.model_validate(
            await timed(
                self._backend.run(
                    list(args),
                    timeout_s=timeout_s,
                    env=dict(env) if env is not None else None,
                    max_output_bytes=max_output_bytes,
                    cwd=self._path,
                    shell=False,
                    input=input,
                    inherit_env=inherit_env,
                ),
                self._clock,
                timeout_s,
                join_cancelled=True,
            )
        )
        stdout = result.stdout[:max_output_bytes]
        stderr = result.stderr[: max(0, max_output_bytes - len(stdout))]
        return ProcessResult(
            returncode=result.returncode,
            stdout=stdout,
            stderr=stderr,
            truncated=result.truncated or stdout != result.stdout or stderr != result.stderr,
        )


def tool_image_limit(host, cid, pid):
    frame = current_frame(cid, pid)
    if frame is not None and frame.active and frame.parent is None:
        limit = host.material_image_fetcher(cid).max_bytes
        return limit, frame if current_cache(cid, pid) else None
    return None, None


class Http:
    def __init__(self, backend, clock, image_limit=None, *, isolated=None):
        self._isolated = isolated
        self._backend, self._clock = backend, clock
        self._image_limit = image_limit

    async def request(
        self,
        method,
        url,
        *,
        headers=None,
        body=None,
        timeout_s=30,
        max_bytes=None,
        follow_redirects: bool = True,
    ):
        from .http import ResponseTooLarge, media_download_limit

        frame = None
        media_limit = media_download_limit.get()
        if self._image_limit is not None and method.upper() == "GET":
            # Accept controls the byte budget, not which downloads can supply a material image.
            limit, frame = self._image_limit()
            accept = next((v for k, v in (headers or {}).items() if k.lower() == "accept"), "")
            types = {item.strip().lower() for item in accept.split(",")}
            if types <= {"image/png", "image/jpeg", "image/webp", "image/gif"}:
                if limit is not None:
                    media_limit = min(limit, media_limit) if media_limit is not None else limit
        if max_bytes is None:
            max_bytes = media_limit if media_limit is not None else 20 * 1024 * 1024
        elif media_limit is not None:
            max_bytes = min(max_bytes, media_limit)
        if timeout_s <= 0 or max_bytes < 0:
            raise ValueError("invalid HTTP budget")
        operation = self._backend.request(
            method,
            url,
            headers=headers,
            body=body,
            timeout_s=timeout_s,
            max_bytes=max_bytes,
            follow_redirects=follow_redirects,
        )
        if self._isolated is not None:
            operation = self._isolated.plugin.track_http(operation)
        result = HttpResponse.model_validate(await timed(operation, self._clock, timeout_s))
        if len(result.body) > max_bytes:
            raise ResponseTooLarge("HTTP response exceeds max_bytes")
        if frame and frame.active and 200 <= result.status < 300:
            # Parallel downloads may have identical bytes. Bind only this task's actual body.
            frame.downloads[asyncio.current_task()] = (result.body, url)
        return result


class Model:
    def __init__(self, backend, log):
        self._backend, self._log = backend, log

    async def generate(self, req, cancel, *, purpose):
        cancel.raise_if_cancelled()
        if not isinstance(purpose, str) or not re.fullmatch(
            r"[A-Za-z][A-Za-z0-9._-]{0,31}", purpose
        ):
            return ModelTurn(
                finish="error", usage={}, error={"code": "invalid_request", "message": ""}
            )
        self._log.info("model.invoke", purpose=purpose)
        return ModelTurn.model_validate(await self._backend.generate(req, cancel, purpose=purpose))


class WebSocket:
    def __init__(self, backend):
        self._backend = backend

    async def connect(self, url, *, headers=None, timeout_s=10, max_message_bytes=16 * 1024 * 1024):
        connection = await self._backend.connect(
            url, headers=headers, timeout_s=timeout_s, max_message_bytes=max_message_bytes
        )
        methods = surface(connection, ("send_text", "receive", "close"))

        class Connection:
            __slots__ = ()

            def __getattribute__(self, name):
                if name in {"closed", "close_code"}:
                    return getattr(connection, name)
                return getattr(methods, name)

            def __dir__(self):
                return ["close", "close_code", "closed", "receive", "send_text"]

        return Connection()


def build_context(
    host, runtime, config, backends, *, permissions=None, migration=False, state_owner=None
):
    manifest = runtime.manifest
    declared = frozenset(manifest.data["permissions"])
    granted = (
        runtime.granted_permissions if permissions is None else declared & frozenset(permissions)
    )
    values = {
        "plugin_id": manifest.id,
        "companion_id": runtime.companion_id,
        "config": FrozenDict(json_copy(config)),
        "log": host.log,
        "clock": host.clock,
        "random": Random(host.seed),
        "storage": runtime.storage,
        "events": Events(
            host,
            runtime.companion_id,
            manifest.id,
            manifest.data["contributes"].get("events", {}).get("publish", ()),
        ),
        "state": State(host, state_owner or runtime),
        "assets": ReadAssets(backends.get("assets"), runtime.companion_id, manifest.id),
    }
    if "appearance.read" in granted and not migration:
        values["appearance"] = AppearanceReader(host, runtime.companion_id, manifest.id)
    channel = (
        not migration
        and "channel" in manifest.data["contributes"]
        and runtime.unit_role in {None, "channel"}
    )
    if not migration and "uploads" in manifest.data:
        from .uploads import UploadView

        values["uploads"] = UploadView(host.uploads(runtime.companion_id), manifest.id)
    if channel:
        from .credentials import ChannelCredentials

        values["credentials"] = ChannelCredentials(
            host.home, manifest.id, host.credentials, host.accounts.get(runtime.account_ref)
        )
    elif not migration and any(
        manifest.id in entry["plugins"] for entry in host.credentials.values()
    ):
        from .credentials import Credentials

        values["credentials"] = Credentials(host.home, manifest.id, host.credentials)
    options = {
        "assets.write": "asset_writer",
        "peer": "peer",
        "model.invoke": "model",
        "network": "http",
        "network.public": "http",
        "message.proactive": "proactive",
        "feed.submit": "feed",
        "subprocess": "subprocess",
    }
    for permission, name in options.items():
        if permission not in granted:
            continue
        if name not in backends:
            raise BackendUnavailable(permission)
        backend = backends[name]
        if name == "subprocess":
            backend = Subprocess(backend, runtime.storage.path, host.clock, runtime.processes)
        elif name == "http":
            from .registry import requires_sdk_at_least

            image_limit = None
            if (
                permission == "network.public"
                and "assets.write" in granted
                and requires_sdk_at_least(manifest, "0.31")
            ):
                image_limit = partial(tool_image_limit, host, runtime.companion_id, manifest.id)
            isolated = runtime if manifest.id in host._offline_tools else None
            backend = Http(backend, host.clock, image_limit, isolated=isolated)
        elif name == "model":
            backend = Model(backend, host.log)
        elif name == "asset_writer":
            backend = AssetWriter(backend, runtime.companion_id, manifest.id, host)
        elif name == "peer":
            backend = Peer(backend)
        elif name == "proactive":
            backend = Proactive(backend)
        elif name == "feed":
            backend = Feed(backend)
        values[name] = backend
    if not migration and {"network.public", "subprocess"} <= granted:
        from .public_proxy import PublicProxy

        if runtime.public_proxy is None:
            runtime.public_proxy = PublicProxy(host.log)
        values["public_proxy"] = runtime.public_proxy
    if "network" in granted:
        if "websocket" not in backends:
            raise BackendUnavailable("network")
        values["websocket"] = WebSocket(backends["websocket"])
    if any(p.startswith("memory.") for p in granted):
        if "memory" not in backends:
            raise BackendUnavailable("memory")
        values["memory"] = memory_view(
            backends["memory"],
            granted,
            host.private_scenes.get(runtime.companion_id, ("owner_private",)),
        )
    services = {}
    for dependency in manifest.data.get("dependencies", {}):
        provider = host.manifests.get(dependency)
        if provider is not None:
            for declaration in provider.data["contributes"].get("services", ()):
                services[declaration["name"]] = (dependency, declaration["methods"])
    if services and not migration:
        values["services"] = Services(host, runtime.companion_id, manifest.id, services)
    if (
        not migration
        and "channel" in manifest.data["contributes"]
        and runtime.unit_role in {None, "channel"}
    ):
        if "identity" not in backends:
            raise BackendUnavailable("identity")
        values["identity"] = backends["identity"]
    exposed = {
        "log": ("debug", "info", "warning", "error"),
        "clock": ("now", "monotonic", "sleep", "sleep_until", "local_tz"),
        "storage": ("path", "get", "set", "delete", "keys"),
        "events": ("publish",),
        "state": ("set",),
        "assets": ("info", "read", "path"),
        "appearance": ("current",),
        "uploads": ("read", "release"),
        "services": ("get",),
        "public_proxy": ("url",),
        "subprocess": ("run", "start"),
        "http": ("request",),
        "credentials": ("read", "account_secret") if channel else ("read",),
        "websocket": ("connect",),
        "model": ("generate",),
        "asset_writer": ("put",),
        "peer": ("send", "request"),
        "proactive": ("submit", "result"),
        "feed": ("submit", "result", "stats"),
        "identity": (
            "resolve_actor",
            "resolve_conversation",
            "account_for",
            "platform_id_for",
            "self_account",
        ),
    }
    for name, members in exposed.items():
        if name in values:
            values[name] = surface(values[name], members)
    return surface(Context(**values), values)
