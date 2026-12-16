"""Reply-local, provenance-based access to public material images."""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit

from clytie.abilities import RoleAccess, scope_allows_role, tool_access
from clytie.plugin_host.registry import requires_sdk_at_least
from clytie.sdk.types import AssetRef, ReplyImageCandidate, TextPart

from .delivery_parts import asset_part_groups
from .image_context import web_slots


def public_source(url):
    """Never echo opaque query parameters, userinfo, fragments or private endpoints."""
    from ipaddress import ip_address

    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if (
            not host
            or "." not in host
            or parsed.username is not None
            or parsed.scheme not in ("http", "https")
            or parsed.port not in (None, 80, 443)
            or "\\" in url
            or any(c.isspace() for c in url)
        ):
            return None
        try:
            if not ip_address(host).is_global:
                return None
        except ValueError:
            if host.endswith((".local", ".localhost", ".internal")):
                return None
        pairs = parse_qsl(parsed.query)
        # A signed download is not a stable public source.
        if any(
            any(
                secret in key.lower()
                for secret in (
                    "sig",
                    "key",
                    "token",
                    "auth",
                    "expire",
                    "credential",
                    "password",
                    "session",
                )
            )
            for key, _ in pairs
        ):
            return host
        query = urlencode(
            [
                (k, v)
                for k, v in pairs
                if k.lower() in {"id", "page", "p", "v"} and len(v) <= 64 and v.isalnum()
            ]
        )
        return parsed._replace(query=query, fragment="").geturl()
    except (TypeError, ValueError):
        return None


def marked(declaration, call):
    return bool(declaration.get("supports_image_task") and call.arguments.get("image_task") is True)


@dataclass
class Sharing:
    agent: object
    conversation: object
    actor: object
    proactive: bool = False
    offered: dict = field(default_factory=dict)

    backend: str | None = None

    def supported(self, key):
        entries = self.agent.routing.chains["model"]
        pid = next((pid for name, pid, _ in entries if name == key), None)
        manifest = self.agent.host.manifests.get(pid)
        if manifest is not None and not requires_sdk_at_least(manifest, "0.43"):
            return False
        return (
            self.agent.features.supports_image_reply
            if key == "model"
            else key in self.agent.routing.image_replies
        )

    def sources(self):
        a, c, actor = self.agent, self.conversation, self.actor
        config = a.config.get("web_image_sharing", {})
        scope = config.get("scope", {})
        if (
            not config.get("sources")
            or not c.conversation_id
            or not actor
            or not scope_allows_role(scope, actor.role, c.kind)
            or actor.role != "owner"
            and actor.actor_id in scope.get("exclude", ())
            or self.proactive
            and (
                c.kind != "private"
                or actor.role != "owner"
                or a.protection.active
                or a.proactive_actor(c) != actor
            )
        ):
            return set()
        return {
            (pid, name)
            for pid, name, _ in self.providers()
            if (not self.proactive or name in a.config.get("proactive", {}).get("tools", {}))
            and not a.reason(actor, name, c)
        }

    def overview(self):
        scope = self.agent.config.get("web_image_sharing", {}).get("scope", {})
        roles = {"private": set(), "group": set()}
        for _, _, decl in self.providers():
            access = tool_access(self.agent.config, decl)
            for kind, allowed in (("private", access.private_roles), ("group", access.group_roles)):
                roles[kind].update(r for r in allowed if scope_allows_role(scope, r, kind))
        if any(roles.values()):
            return RoleAccess(frozenset(roles["private"]), frozenset(roles["group"]))

    def providers(self):
        a, c = self.agent, self.conversation
        config = a.config.get("web_image_sharing", {})
        if (
            not config.get("sources")
            or not a.features.supports_images
            or not a.features.supports_tools
        ):
            return
        if self.backend is not None:
            if not self.supported(self.backend):
                return
        else:
            entries, _ = a.routing.order("model", "chat", c.scene, c.conversation_id)
            first = next(
                (
                    key
                    for key, _, _ in entries
                    if key not in a.routing.disabled and not a.routing.cooldown(key)
                ),
                None,
            )
            if not self.supported(first):
                return
        channel = a.kernel.delivery.channels.get(c.channel_id)
        if (
            not channel
            or not channel.features().max_images_per_message
            or not channel.features().media_limits.get("image")
        ):
            return
        registrations = a.host.registrations(a.cid, "tool")
        selected = a.declarations()
        for entry in config["sources"]:
            pid, name = entry["plugin"], entry["tool"]
            runtime = a.host.runtimes.get((a.cid, pid))
            if not runtime or not {"network.public", "assets.write"}.issubset(
                runtime.granted_permissions
            ):
                continue
            for reg in registrations:
                if (
                    reg.plugin_id == pid
                    and reg.key == name
                    and selected.get(name, (None,))[0] == pid
                    and reg.declaration.get("web_image_source")
                ):
                    yield pid, name, reg.declaration

    def can_task(self, pid):
        return (
            not self.proactive
            and (not self.agent.protection.active or self.actor and self.actor.role == "owner")
            and any(p == pid for p, _ in self.sources())
        )

    async def admitted(self):
        if self.proactive and (await self.agent.proactive_pause.status())["paused"]:
            return False
        return not await self.agent.admission.checked_reason(self.conversation, self.actor)

    def fits(self, ref):
        features = self.agent.kernel.delivery.channels[self.conversation.channel_id].features()
        limits = features.media_limits.get("image")
        return bool(
            limits
            and features.max_images_per_message
            and ref.size <= limits["max_bytes"]
            and ref.media_type in {"image/jpeg", "image/png", "image/webp"}
            and ref.media_type in limits["formats"]
        )

    def live(self, pairs):
        # Storage-owner callback. Return only the matching provenance and safe citation.
        a, c = self.agent, self.conversation
        days = a.config.get("ledger", {}).get("content_retention_days")
        valid = {}
        for key, ref in pairs:
            inv = a.ledger.get("invocation", key[0])
            if not inv or not inv.get("web_images_shareable"):
                continue
            source = dict(invocation_id=key[0], source_offset=key[1])
            if not a.ledger.web_image_matches(
                source, ref, dict(channel_id=c.channel_id, conversation_id=c.conversation_id)
            ):
                continue
            r = a.ledger.get("record", inv["trace_id"])
            if (
                not a.context.visible(r, c)
                or days
                and datetime.fromisoformat(inv["finished_at"]) + timedelta(days=days)
                <= a.clock.now()
            ):
                continue
            link = public_source(inv["result"]["material"]["url"])
            if link:
                valid[key] = (inv["plugin_id"], inv["tool"], link)
        return valid

    async def candidates(self, snapshot, messages, finalization):
        self.offered.clear()
        if not snapshot.web_messages or not self.sources() or not await self.admitted():
            return []
        position = 0
        submitted = {}
        for message in messages:
            slots = iter(
                slot
                for slot in snapshot.web_messages.get(id(message), ())
                if slot.key in snapshot.images.attached
            )
            for part in message.parts:
                if part.type != "image":
                    continue
                position += 1
                slot = next(slots, None)
                if slot and part.asset == slot.asset and slot.key not in submitted:
                    submitted[slot.key] = (position, slot)
        if not submitted:
            return []
        valid = await finalization.read(
            self.live, [(k, s.asset) for k, (_, s) in submitted.items()]
        )
        sources = self.sources()
        candidates = []
        for k, (index, slot) in submitted.items():
            if k in valid and valid[k][:2] in sources and self.fits(slot.asset):
                n = snapshot.images.numbers[k]
                candidates.append(ReplyImageCandidate(number=n, image_index=index))
                self.offered[n] = slot
        return candidates


@dataclass
class Selection:
    scope: Sharing
    slots: list
    sources: dict = field(default_factory=dict)
    notice: str | None = None
    guarded: set = field(default_factory=set)
    failed: bool = False

    def grant(self, intent, token):
        from clytie.assets.store import web_image_access

        pid = next(
            b["plugin"]
            for b in self.scope.agent.config["channels"]
            if b["account"] == intent.channel_id
        )
        return web_image_access(intent.companion_id, pid, [p.asset for p in intent.parts], token)

    def verify_files(self):
        store = self.scope.agent.host.asset_store
        snapshot = store.snapshot()
        for slot in self.slots:
            ref = slot.asset
            resolved = store.resolve(snapshot, self.scope.agent.cid, ref.asset_id)
            if resolved.registration.appearance_only or resolved.registration.size != ref.size:
                return False
            store.verify_resolved(resolved)
        return True

    async def valid(self, finalization):
        if (
            self.failed
            or not self.slots
            or len(self.slots) > 4
            or None in self.slots
            or len({s.asset.asset_id for s in self.slots}) != len(self.slots)
            or not await self.scope.admitted()
        ):
            return False
        try:
            if not await asyncio.to_thread(self.verify_files):
                return False
        except (OSError, ValueError, KeyError):
            return False
        valid = await finalization.read(self.scope.live, [(s.key, s.asset) for s in self.slots])
        allowed = self.scope.sources()
        return all(
            s.key in valid and valid[s.key][:2] in allowed and self.scope.fits(s.asset)
            for s in self.slots
        )

    async def append(self, record, kind, intents):
        a, c = self.scope.agent, self.scope.conversation
        positions = [str(i) for i, s in enumerate(self.slots, 1) if s.animated]
        if positions:
            text = "第" + "、".join(positions) + "张是动图，只发了第一帧。"
            if await a.outbound.check(text, c.scene):
                return False
            notice = a.intent(record, [TextPart(text=text)], kind=kind)
            self.notice = notice.intent_id
            intents.append(notice)
        features = a.kernel.delivery.channels[c.channel_id].features()
        slots = iter(self.slots)
        for group in asset_part_groups([s.asset for s in self.slots], features):
            intent = a.intent(record, group, kind=kind)
            links = []
            for _ in group:
                key = next(slots).key
                links.append(dict(invocation_id=key[0], source_offset=key[1]))
            self.sources[intent.intent_id] = links
            intents.append(intent)
        return True

    async def allow_send(self, intent, finalization):
        if intent.intent_id not in self.guarded:
            return True
        if self.notice and intent.intent_id in self.sources:
            row = await finalization.read(self.scope.agent.ledger.get, "intent", self.notice)
            if not row or row["status"] != "sent":
                return False
        if not await self.valid(finalization):
            self.failed = True
            return False
        return True


def previous_shares(scope, ledger, events, shown, reference, offsets):
    """Project only trusted quote targets or receipts in this visible history window."""
    c = scope.conversation
    allowed = scope.sources()
    if not allowed:
        return reference
    records = {
        r["trace_id"]: r
        for r in ledger.rows("record")
        if r["channel_id"] == c.channel_id
        and r["conversation_id"] == c.conversation_id
        and scope.agent.context.visible(r, c)
        and not r["cancelled"]
    }
    originals = {r["source_event_id"]: k for k, r in records.items() if r["source_event_id"]}
    quoted = set()
    groups = set()
    for event in events:
        ref = event.message.reply_to if event.message else None
        if not ref or (ref.channel_id, ref.conversation_id) != (c.channel_id, c.conversation_id):
            continue
        row = ledger.inbound_by_ref.get(
            (ref.channel_id, ref.conversation_id, ref.platform_message_id)
        )
        if row and (row.get("message") or {}).get("parts"):
            quoted.add(row.get("merged_into") or originals.get(row["event_id"]))
        for attempt in ledger.attempts_by_platform_message.get(ref.platform_message_id, ()):
            if attempt["receipt"]["status"] == "sent":
                groups.add(attempt["intent_id"])
    quoted.intersection_update(records)
    intents = [
        i
        for i in ledger.rows("intent")
        if i["trace_id"] in records
        and i.get("web_image_sources")
        and i["status"] in ("sent", "unknown")
    ]
    explicit = [i for i in intents if i["intent_id"] in groups]
    traces = quoted or {i["trace_id"] for i in intents if i["intent_id"] in shown}
    cleared = {
        i["trace_id"]
        for i in ledger.rows("intent")
        if i["trace_id"] in traces
        and i["status"] in ("sent", "unknown")
        and not i.get("status_reaction")
        and i["parts"] is None
    }
    if not explicit and not traces:
        return reference
    days = scope.agent.config.get("ledger", {}).get("content_retention_days")
    slots = {}
    links = {}
    referenced = {
        source["invocation_id"]
        for item in (explicit or intents)
        if item["intent_id"] in shown or item["trace_id"] in quoted or item["intent_id"] in groups
        for source in item["web_image_sources"]
        if source
    }
    for inv in ledger.rows("invocation"):
        if inv["trace_id"] not in quoted and inv["invocation_id"] not in referenced:
            continue
        if (
            not inv.get("web_images_shareable")
            or inv["status"] != "ok"
            or inv["trace_id"] not in records
            or (inv["plugin_id"], inv["tool"]) not in allowed
            or days
            and datetime.fromisoformat(inv["finished_at"]) + timedelta(days=days)
            <= scope.agent.clock.now()
        ):
            continue
        material = (inv["result"] or {}).get("material")
        if not material or not (url := public_source(material["url"])):
            continue
        key = inv["invocation_id"]
        links[key] = url
        for slot in web_slots(
            key,
            urlsplit(material["url"]).hostname,
            [AssetRef.model_validate(x) for x in material["images"]],
            inv["material_first_frames"],
        ):
            slots[slot.key] = (inv["trace_id"], slot)
    pieces = []
    size = len(reference)

    def add(text, slot=None):
        nonlocal size
        pieces.append(text)
        size += len(text)
        if slot:
            offsets.append((size, slot))
            citation = "[图片]（发现于 " + links[slot.key[0]] + "）"
            pieces.append(citation)
            size += len(citation)

    if explicit:
        targets = [("引用的这条分享", [i]) for i in explicit]
    else:
        targets = [
            (
                "引用请求的分享" if t in quoted else "此前分享",
                [i for i in intents if i["trace_id"] == t],
            )
            for t in records
            if t in traces
        ]
    if len(targets) > 1:
        add("\n有多组分享，指代不清时先问，不要猜。")
    for label, rows in targets:
        if not rows:
            continue
        if not explicit and rows[0]["trace_id"] in cleared:
            add("\n部分消息已清理，次序无法确定，先问对方。")
            continue
        add("\n" + label + "（按实际送达顺序）")
        n = 0
        for item in rows:
            if not explicit and not quoted and item["intent_id"] not in shown:
                if item["status"] == "unknown":
                    add("次序无法确定，先问对方。")
                    break
                n += len(item["web_image_sources"])
                continue
            if item["status"] == "unknown":
                add("后面的次序无法确定，先问对方。")
                break
            for pos, source in enumerate(item["web_image_sources"]):
                n += 1
                slot = None
                if source:
                    key = (source["invocation_id"], source["source_offset"])
                    pair = slots.get(key)
                    if pair and pair[1].asset.model_dump(mode="json") == item["parts"][pos].get(
                        "asset"
                    ):
                        slot = pair[1]
                add(f" 第{n}张：" + ("" if slot else "已失效"), slot)
    for trace, slot in slots.values():
        if trace in quoted and not any(s.key == slot.key for _, s in offsets):
            add("\n引用请求当时读到的图：", slot)
    return reference + "".join(pieces)
