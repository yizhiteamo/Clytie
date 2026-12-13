"""OneBot 正向连接、请求对应和有界入站队列。"""

import asyncio
import json
from collections import OrderedDict
from urllib.parse import urlsplit

from clytie.sdk import (
    Cancelled,
    CancelToken,
    ChannelUnavailable,
    CredentialUnavailable,
    MediaTooLarge,
)
from clytie.sdk.immutable import thaw
from clytie.sdk.types import (
    ChannelFeatures,
    ChannelState,
    ErrorInfo,
    FeedFeatures,
    MediaContent,
    Receipt,
)

from .audio import RecordFetcher
from .capture import Capture
from .forward import with_forwards
from .history import read_history
from .mapping import _number, encode_media, encode_parts, normalize_event

_NOT_SENT = object()
_FEED_RIGHTS = {"public": 1, "friends": 4, "self": 64}
_FEED = FeedFeatures(max_chars=2000, max_images=9, visibilities=list(_FEED_RIGHTS))


class OneBotChannel:
    def __init__(self, ctx):
        self.ctx = ctx
        self._config = ctx.config
        self.capture = Capture(ctx.identity, ctx.clock)
        self._audio = RecordFetcher(ctx)
        self._expected = ctx.identity.self_account()
        self._channel_id = (
            ctx.identity.resolve_actor(self._expected).channel_id
            if self._expected is not None
            else None
        )
        self._state = ChannelState(status="offline", since=ctx.clock.now())
        self._counts = {"self_id_mismatch": 0, "queue_overflow": 0, "malformed": 0}
        self._queue = asyncio.Queue(maxsize=self._config.get("queue_limit", 128))
        self._pending = {}
        self._observed_groups = {}
        self._mention_names = OrderedDict()
        self._membership_revision = 0
        self._sequence = 0
        self._ws = self._reader = self._heartbeat = self._manager = None
        self._opening = None
        self._stop = asyncio.Event()
        self._cancel = CancelToken()
        self._auth_invalid = False
        self._history_enabled = self._config.get("history", False)
        self._reaction_enabled = self._configured_reactions()
        self._remove_enabled = self._config.get("react_remove", False)
        self._last_heartbeat = ctx.clock.monotonic()

    def _configured_reactions(self):
        ids = self._config.get("emoji_ids", {})
        return all(
            isinstance(ids.get(emoji), (str, int)) and str(ids[emoji]) for emoji in "👌⏳✅❌"
        )

    def state(self):
        return self._state

    async def _publish(self, status=None, code=None):
        if status is not None:
            self._state = ChannelState(status=status, since=self.ctx.clock.now(), code=code)
        await self.ctx.state.set(
            {"status": self._state.status, "code": self._state.code, **self._counts}
        )

    def features(self):
        return ChannelFeatures(
            feed=_FEED,
            supports_history=self._history_enabled,
            max_text_chars=self._config.get("max_text_chars", 4000),
            max_images_per_message=self._config.get("max_images_per_message", 4),
            supports_react=self._reaction_enabled,
            react_kinds=["group"],
            supports_react_remove=self._reaction_enabled and self._remove_enabled,
            supports_quote=True,
            supports_media_fetch=True,
            supports_video_fetch=self._config.get("inbound_video", False),
            supports_audio_fetch=self._config.get("inbound_audio", False),
            supports_membership=True,
            supports_card=False,
            media_limits=thaw(self._config.get("media_limits", {})),
        )

    async def fetch_media(self, part, cancel, *, max_bytes=10 * 1024 * 1024):
        cancel.raise_if_cancelled()
        raw = part.raw_ref
        if part.type == "audio":
            if not self._config.get("inbound_audio", False) or self._stop.is_set():
                raise ValueError("unsupported")
            return await self._audio.fetch(raw, cancel, max_bytes)
        if part.type == "video":
            if not self._config.get("inbound_video", False) or self._stop.is_set():
                raise ValueError("unsupported")
            try:
                if raw and "://" not in raw and not any(c in raw for c in "\\:"):
                    raw = await self._audio.video(raw, max_bytes, cancel)
                    cancel.raise_if_cancelled()
                    if isinstance(raw, MediaContent):
                        return raw
                if not isinstance(raw, str):
                    raise ValueError("failed")
                return await self._download(raw, cancel, max_bytes)
            except (MediaTooLarge, Cancelled):
                raise
            except Exception:
                raise ValueError("failed") from None
        if part.type != "image" or not raw or "://" not in raw:
            raise ValueError("unsupported")
        return await self._download(raw, cancel)

    async def _download(self, raw, cancel, max_bytes=None):
        if "\\" in raw or any(ord(ch) < 33 or ord(ch) == 127 for ch in raw):
            raise ValueError("failed")
        url = urlsplit(raw)
        host = url.hostname
        allowed = self._config.get("inbound_media", {}).get("allowed_hosts", ())
        if (
            url.scheme != "https"
            or not host
            or url.username is not None
            or url.password is not None
            or host not in {item.lower() for item in allowed}
        ):
            if (
                max_bytes is None
                and host
                and host.isascii()
                and all(ch.isalnum() or ch in ".-" for ch in host)
            ):
                self.ctx.log.warning("media.host_denied", hostname=host)
            raise ValueError("failed")
        options = {"max_bytes": max_bytes} if max_bytes is not None else {}
        response = await self.ctx.http.request(
            "GET", raw, timeout_s=15, follow_redirects=False, **options
        )
        if max_bytes is not None and len(response.body) > max_bytes:
            raise MediaTooLarge()
        cancel.raise_if_cancelled()
        if not 200 <= response.status < 300:
            raise ValueError("failed")
        return MediaContent(
            data=response.body,
            media_type=response.headers.get("Content-Type", "application/octet-stream"),
        )

    async def connect(self):
        await self.ctx.clock.sleep(0)
        if self._auth_invalid:
            raise ChannelUnavailable("auth_invalid")
        if self._manager is not None and not self._manager.done():
            return
        self._stop.clear()
        self._cancel = CancelToken()
        self._opening = asyncio.current_task()
        try:
            await self._open()
        except asyncio.CancelledError:
            await self._disconnect()
            raise
        except ChannelUnavailable:
            await self._disconnect()
            raise
        except Exception:
            await self._disconnect()
            await self._publish("offline")
        finally:
            self._opening = None
        self._manager = asyncio.create_task(self._maintain())

    async def _open(self):
        await self._publish("connecting")
        try:
            credential_value = await self.ctx.credentials.account_secret()
        except (CredentialUnavailable, AttributeError):
            await self._invalid_auth()
        if self._expected is None or not credential_value:
            await self._invalid_auth()
        headers = {}
        headers["Authorization"] = "Bearer " + credential_value
        self._ws = await self.ctx.websocket.connect(
            self._config["url"],
            headers=headers,
            timeout_s=self._config.get("connect_timeout_s", 10),
            max_message_bytes=self._config.get("max_message_bytes", 16 * 1024 * 1024),
        )
        self._reader = asyncio.create_task(self._read(self._ws))
        result = await self._request("get_login_info", {}, self._cancel)
        if not isinstance(result, dict) or result.get("status") != "ok":
            raise ConnectionError("login unavailable")
        data = result.get("data")
        if not isinstance(data, dict) or str(data.get("user_id")) != self._expected:
            await self._invalid_auth()
        self._reaction_enabled = self._configured_reactions()
        self._remove_enabled = self._config.get("react_remove", False)
        self._last_heartbeat = self.ctx.clock.monotonic()
        self._history_enabled = self._config.get("history", False)
        await self._publish("online")
        self._heartbeat = asyncio.create_task(self._watch_heartbeat(self._ws))

    async def _invalid_auth(self):
        self._auth_invalid = True
        await self._publish("auth_invalid", "auth_invalid")
        raise ChannelUnavailable("auth_invalid")

    async def _maintain(self):
        try:
            while not self._stop.is_set():
                if self._reader is not None:
                    await self._reader
                await self._disconnect()
                if self._stop.is_set():
                    return
                if self._state.status != "unknown":
                    await self._publish("offline")
                delays = self._config.get("reconnect_delays", (1, 2, 4, 8, 16, 30))
                attempt = 0
                while not self._stop.is_set():
                    await self.ctx.clock.sleep(delays[min(attempt, len(delays) - 1)])
                    if self._stop.is_set():
                        return
                    try:
                        await self._open()
                    except ChannelUnavailable:
                        await self._disconnect()
                        return
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        await self._disconnect()
                        await self._publish("offline")
                        attempt = min(attempt + 1, len(delays) - 1)
                        continue
                    break
        except asyncio.CancelledError:
            raise
        finally:
            await self._disconnect()

    async def _watch_heartbeat(self, ws):
        timeout = self._config.get("heartbeat_timeout_s", 60)
        while not self._stop.is_set():
            remaining = timeout - (self.ctx.clock.monotonic() - self._last_heartbeat)
            if remaining <= 0:
                await self._publish("unknown", "heartbeat_timeout")
                await ws.close()
                return
            await self.ctx.clock.sleep(remaining)

    async def _read(self, ws):
        try:
            while not self._stop.is_set():
                raw = await ws.receive(self._cancel)
                try:
                    payload = json.loads(raw)
                except (ValueError, TypeError):
                    self._counts["malformed"] += 1
                    await self._publish()
                    continue
                if not isinstance(payload, dict):
                    self._counts["malformed"] += 1
                    await self._publish()
                    continue
                if "echo" in payload and "post_type" not in payload:
                    echo = payload["echo"]
                    future = self._pending.get(echo) if isinstance(echo, str) else None
                    if future is not None and not future.done():
                        future.set_result(payload)
                    continue
                if str(payload.get("self_id")) != self._expected:
                    self._counts["self_id_mismatch"] += 1
                    await self._publish()
                    continue
                if (
                    payload.get("post_type") == "meta_event"
                    and payload.get("meta_event_type") == "heartbeat"
                ):
                    self._last_heartbeat = self.ctx.clock.monotonic()
                    continue
                if self._state.status != "online":
                    continue
                if (
                    payload.get("post_type") == "notice"
                    and payload.get("notice_type") == "group_msg_emoji_like"
                ):
                    self.capture.feed(payload)
                    continue
                mention_accounts = {}
                forwards = {}
                event, malformed = normalize_event(
                    self.ctx,
                    payload,
                    self._expected,
                    mention_accounts=mention_accounts,
                    forwards=forwards,
                )
                self._counts["malformed"] += malformed
                if event is not None:
                    group = None
                    if event.conversation.kind == "group":
                        group = _number(payload.get("group_id"))
                        if group is not None:
                            self._observed_groups[event.conversation.conversation_id] = group
                            if event.notice is not None:
                                self._membership_revision += 1
                                self._mention_names.pop((group, _number(payload["user_id"])), None)
                    try:
                        self._queue.put_nowait((event, group, mention_accounts, forwards))
                    except asyncio.QueueFull:
                        self._counts["queue_overflow"] += 1
                        self.ctx.log.warning(
                            "qq.queue_overflow", count=self._counts["queue_overflow"]
                        )
                if malformed or event is not None:
                    await self._publish()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            for future in tuple(self._pending.values()):
                if not future.done():
                    future.set_result(None)

    async def _request(self, action, params, cancel, *, timeout_s=None):
        cancel.raise_if_cancelled()
        ws = self._ws
        if ws is None or ws.closed:
            return _NOT_SENT
        self._sequence += 1
        echo = str(self._sequence)
        future = asyncio.get_running_loop().create_future()
        self._pending[echo] = future

        async def exchange():
            await ws.send_text(
                json.dumps({"action": action, "params": params, "echo": echo}, ensure_ascii=False)
            )
            return await future

        operation = asyncio.create_task(exchange())
        timeout = self._config.get("request_timeout_s", 30)
        if timeout_s is not None:
            timeout = min(timeout, timeout_s)
        timer = asyncio.create_task(self.ctx.clock.sleep(timeout))
        cancelled = asyncio.create_task(cancel.wait())
        try:
            done, _ = await asyncio.wait(
                (operation, timer, cancelled), return_when=asyncio.FIRST_COMPLETED
            )
            cancel.raise_if_cancelled()
            result = await operation if operation in done else None
            return result
        except asyncio.CancelledError:
            raise
        except Exception:
            return None
        finally:
            self._pending.pop(echo, None)
            for task in (operation, timer, cancelled):
                task.cancel()
            await asyncio.gather(operation, timer, cancelled, return_exceptions=True)

    def _receipt(self, intent_id, status, code=None, message_id=None):
        return Receipt(
            intent_id=intent_id,
            status=status,
            at=self.ctx.clock.now(),
            platform_message_id=message_id,
            error=ErrorInfo(code=code, message=code) if code else None,
        )

    def _log_result(self, action, result):
        status = result.get("status") if isinstance(result, dict) else None
        retcode = result.get("retcode") if isinstance(result, dict) else None
        self.ctx.log.info(
            "qq.action",
            action=action,
            status=status if status in ("ok", "failed", "async") else None,
            retcode=retcode if type(retcode) is int else None,
        )

    async def is_member(self, conversation_id, actor_id):
        group = self.ctx.identity.platform_id_for(conversation_id) or self._observed_groups.get(
            conversation_id
        )
        account = self.ctx.identity.account_for(actor_id)
        if self._state.status != "online" or _number(group) is None or _number(account) is None:
            return None
        if (
            self.ctx.identity.resolve_conversation("group", group).conversation_id
            != conversation_id
        ):
            return None
        data = await self._member_info(group, account, self._cancel, no_cache=True)
        return True if data is not None else None

    async def _member_info(self, group, account, cancel, *, no_cache, timeout_s=None):
        result = await self._request(
            "get_group_member_info",
            {"group_id": group, "user_id": account, "no_cache": no_cache},
            cancel,
            timeout_s=timeout_s,
        )
        if (
            not isinstance(result, dict)
            or result.get("status") != "ok"
            or type(result.get("retcode")) is not int
            or result["retcode"] != 0
        ):
            return None
        data = result.get("data")
        if not isinstance(data, dict):
            return None
        if _number(data.get("group_id")) != group or _number(data.get("user_id")) != account:
            return None
        return data

    async def _mention_name(self, group, account, cancel):
        if self._state.status != "online":
            return None
        cache = self._mention_names
        now = self.ctx.clock.monotonic()
        while cache and next(iter(cache.values()))[0] <= now:
            cache.popitem(last=False)
        key = (group, account)
        if key in cache:
            return cache[key][1]
        revision = self._membership_revision
        try:
            data = await self._member_info(group, account, cancel, no_cache=False, timeout_s=1)
        except Cancelled:
            # 由整条消息在全部查询退出后传播 SDK 取消，历史读取仍可返回已取得的行。
            return None
        name = None
        if data is not None:
            for field in ("card", "nickname"):
                value = data.get(field)
                if isinstance(value, str) and value.strip():
                    name = value.strip()
                    break
        self.ctx.log.info(
            "qq.action", action="get_group_member_info", result="found" if name else "unavailable"
        )
        # 成员通知和重连都可能先于查询回包，旧结果不能重新填回缓存。
        if self._membership_revision == revision:
            cache[key] = (self.ctx.clock.monotonic() + 600, name)
            cache.move_to_end(key)
        return name

    async def _with_mention_names(self, event, group, accounts, cancel):
        if not accounts:
            return event
        unique = list(dict.fromkeys(accounts.values()))
        names = await asyncio.gather(
            *(self._mention_name(group, account, cancel) for account in unique)
        )
        cancel.raise_if_cancelled()
        by_account = dict(zip(unique, names))
        parts = list(event.message.parts)
        for index, account in accounts.items():
            name = by_account[account]
            if name is not None:
                parts[index] = parts[index].model_copy(update={"display_name": name})
        message = event.message.model_copy(update={"parts": parts})
        return event.model_copy(update={"message": message})

    async def history(self, conversation_id, *, after, limit, cancel):
        return await read_history(self, conversation_id, after, limit, cancel)

    async def send(self, intent, cancel):
        cancel.raise_if_cancelled()
        await self.ctx.clock.sleep(0)
        if self._state.status != "online":
            return self._receipt(intent.intent_id, "failed", "transient")
        platform_id = self.ctx.identity.platform_id_for(
            intent.conversation_id
        ) or self._observed_groups.get(intent.conversation_id)
        if intent.channel_id != self._channel_id or platform_id is None:
            return self._receipt(intent.intent_id, "failed", "invalid_request")
        kind = next(
            (
                kind
                for kind in ("group", "private")
                if self.ctx.identity.resolve_conversation(kind, platform_id).conversation_id
                == intent.conversation_id
            ),
            None,
        )
        if kind is None:
            return self._receipt(intent.intent_id, "failed", "invalid_request")
        try:
            features = self.features()
            parts = await encode_parts(
                self.ctx, intent, features.media_limits, features.max_images_per_message
            )
        except ValueError as error:
            code = (
                str(error)
                if str(error) in {"invalid_request", "media_limit"}
                else "invalid_request"
            )
            return self._receipt(intent.intent_id, "failed", code)
        cancel.raise_if_cancelled()
        action = f"send_{kind}_msg"
        result = await self._request(
            action,
            {"group_id" if kind == "group" else "user_id": platform_id, "message": parts},
            cancel,
        )
        return self._action_receipt(intent.intent_id, action, result, id_field="message_id")

    def _action_receipt(self, intent_id, action, result, *, id_field=None, confirmed_id=None):
        if result is _NOT_SENT:
            return self._receipt(intent_id, "failed", "transient")
        self._log_result(action, result)
        if isinstance(result, dict):
            if result.get("status") == "failed" and type(result.get("retcode")) is int:
                code = self._config.get("retcode_classes", {}).get(
                    str(result["retcode"]), "permanent"
                )
                return self._receipt(intent_id, "failed", code)
            if result.get("status") == "ok":
                data = result.get("data")
                identifier = confirmed_id
                if id_field and isinstance(data, dict):
                    identifier = data.get(id_field)
                if type(identifier) in (str, int) and str(identifier):
                    return self._receipt(intent_id, "sent", message_id=str(identifier))
        return self._receipt(intent_id, "unknown")

    async def post_feed(self, intent_id, text, images, visibility, cancel):
        cancel.raise_if_cancelled()
        if self._state.status != "online":
            return self._receipt(intent_id, "failed", "transient")
        if (
            not text.strip()
            or len(text) > _FEED.max_chars
            or len(images) > _FEED.max_images
            or visibility not in _FEED_RIGHTS
        ):
            return self._receipt(intent_id, "failed", "invalid_request")
        params = {"content": text, "ugc_right": _FEED_RIGHTS[visibility]}
        if images:
            limits = self.features().media_limits
            try:
                params["images"] = [
                    await encode_media(self.ctx, ref, "image", limits) for ref in images
                ]
            except ValueError as exc:
                return self._receipt(intent_id, "failed", str(exc))
        cancel.raise_if_cancelled()
        action = "send_qzone_msg"
        result = await self._request(action, params, cancel)
        return self._action_receipt(intent_id, action, result, id_field="tid")

    async def delete_feed(self, intent_id, post_id, cancel):
        cancel.raise_if_cancelled()
        if not post_id:
            return self._receipt(intent_id, "failed", "invalid_request")
        if self._state.status != "online":
            return self._receipt(intent_id, "failed", "transient")
        action = "delete_qzone_msg"
        result = await self._request(action, {"tid": post_id}, cancel)
        return self._action_receipt(intent_id, action, result, confirmed_id=post_id)

    async def react(self, intent, cancel):
        cancel.raise_if_cancelled()
        await self.ctx.clock.sleep(0)
        if self._state.status != "online":
            return self._receipt(intent.intent_id, "failed", "transient")
        if not self._reaction_enabled or intent.emoji not in self._config.get("emoji_ids", {}):
            return self._receipt(intent.intent_id, "failed", "unsupported")
        if (
            intent.channel_id != self._channel_id
            or intent.target is None
            or intent.target.channel_id != self._channel_id
            or intent.target.conversation_id != intent.conversation_id
        ):
            return self._receipt(intent.intent_id, "failed", "invalid_request")
        if (
            self.features().supports_react_remove
            and intent.replaces_emoji in self._config["emoji_ids"]
        ):
            removed = await self._request(
                "set_msg_emoji_like",
                {
                    "message_id": intent.target.platform_message_id,
                    "emoji_id": self._config["emoji_ids"][intent.replaces_emoji],
                    "set": False,
                },
                cancel,
            )
            self._log_result("set_msg_emoji_like", removed)
            if (
                isinstance(removed, dict)
                and removed.get("status") == "failed"
                and removed.get("retcode") == 1404
            ):
                self._remove_enabled = False
                self.ctx.log.warning("qq.reaction_remove_unsupported", retcode=1404)
        result = await self._request(
            "set_msg_emoji_like",
            {
                "message_id": intent.target.platform_message_id,
                "emoji_id": self._config["emoji_ids"][intent.emoji],
            },
            cancel,
        )
        if result is _NOT_SENT:
            return self._receipt(intent.intent_id, "failed", "transient")
        self._log_result("set_msg_emoji_like", result)
        if isinstance(result, dict) and result.get("status") == "ok":
            return self._receipt(
                intent.intent_id, "sent", message_id=intent.target.platform_message_id
            )
        if (
            isinstance(result, dict)
            and result.get("status") == "failed"
            and result.get("retcode") == 1404
        ):
            self._reaction_enabled = False
            self.ctx.log.warning(
                "qq.reaction_unsupported", action="set_msg_emoji_like", retcode=1404
            )
        return self._receipt(intent.intent_id, "unknown")

    async def events(self):
        while not self._stop.is_set():
            read = asyncio.create_task(self._queue.get())
            stopped = asyncio.create_task(self._stop.wait())
            try:
                await asyncio.wait((read, stopped), return_when=asyncio.FIRST_COMPLETED)
                if self._stop.is_set():
                    return
                event, group, accounts, forwards = await read
                # 在队列的消费端查询；读连接的协程仍能接收动作回包和心跳。
                try:
                    event = await self._with_mention_names(event, group, accounts, self._cancel)
                    event = await with_forwards(self, event, forwards, self._cancel)
                except asyncio.CancelledError:
                    if self._stop.is_set():
                        return
                    raise
                yield event
            finally:
                read.cancel()
                stopped.cancel()
                await asyncio.gather(read, stopped, return_exceptions=True)

    async def _disconnect(self):
        self._membership_revision += 1
        self._mention_names.clear()
        tasks = tuple(task for task in (self._heartbeat, self._reader) if task is not None)
        self._heartbeat = self._reader = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._ws is not None:
            await self._ws.close()
            self._ws = None

    async def close(self):
        await self.ctx.clock.sleep(0)
        self._stop.set()
        self._cancel.cancel()
        await self._audio.close()
        if self._opening is not None and self._opening is not asyncio.current_task():
            self._opening.cancel()
            await asyncio.gather(self._opening, return_exceptions=True)
        if self._manager is not None:
            self._manager.cancel()
            await asyncio.gather(self._manager, return_exceptions=True)
            self._manager = None
        await self._disconnect()
        if not self._auth_invalid:
            await self._publish("offline")
