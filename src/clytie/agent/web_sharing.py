"""Reply-local, provenance-based access to public material images."""

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

from clytie.abilities import RoleAccess, scope_allows_role, tool_access
from clytie.assets.policy import current as web_policy
from clytie.kernel.ledger import WebImageReads
from clytie.plugin_host.registry import requires_sdk_at_least
from clytie.plugin_host.support import CaptionCommits
from clytie.sdk.types import AssetRef, ReplyImageCandidate, TextPart

from .delivery_parts import asset_part_groups
from .image_context import web_slots

# Inspect nested escapes as well as literal path segments. Do not decode the
# public URL itself: changing separators can point a citation at another resource.
_PRIVATE_PATH = re.compile(
    r"(?:^|[^a-z0-9])(?:token|auth(?:orization|key)?|sig(?:nature|ned)?|expires?|"
    r"credentials?|password|(?:j|php)?session(?:[_-]?id)?|sid|secret|temp(?:orary)?|tmp|key|policy|"
    r"bearer|access[_-]?(?:key|token)|api[_-]?key|private)(?:$|[^a-z0-9])"
    r"|[a-z0-9_-]{40,}|eyJ[a-z0-9_-]+\.[a-z0-9_-]+\.",
    re.I | re.ASCII,
)


def _unsafe_location(value, *, path=False):
    for _ in range(5):
        if _PRIVATE_PATH.search(value):
            return True
        if "%" not in value:
            # Only cite plain public path components. Matrix parameters and
            # other delimiters can carry arbitrary keys, even very short ones.
            return path and any(not (c.isalnum() or c in "/-._~ ") for c in value)
        if path and re.search(r"%2f", value, re.I):
            return True
        value = unquote(value)
    return True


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
            if not re.fullmatch(r"[\w.-]+", host) or host.endswith(
                (".local", ".localhost", ".internal")
            ):
                return None
        if _unsafe_location(parsed.path, path=True) or _unsafe_location(parsed.query):
            return host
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


@dataclass(frozen=True)
class WebSource:
    """Storage-owner evidence for one position, never authority to read by itself."""

    key: tuple
    asset: AssetRef
    trace: str
    finished: datetime
    scene: str
    conversation_id: str
    provider: tuple
    link: str | None

    acquired: str | None

    def active(self, scope):
        a = scope.agent
        record = dict(scene=self.scene, conversation_id=self.conversation_id)
        return a.context.visible(record, scope.conversation) and web_policy(a).allows(
            self.acquired, self.finished, a.clock.now()
        )

    def current(self, scope, slot):
        origin = slot.key if slot.web_host else slot.delivery_source
        return (
            self.trace not in scope.reads.revoked
            and self.key == origin
            and self.asset == slot.asset
            and self.active(scope)
        )


@dataclass
class Sharing:
    agent: object
    conversation: object
    actor: object
    proactive: bool = False
    offered: dict = field(default_factory=dict)

    backend: str | None = None
    trace: str | None = None
    reads: WebImageReads = field(default_factory=WebImageReads)
    pause_revision: CaptionCommits | None = None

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
        if self.proactive:
            revision = await self.agent.proactive_pause.unpaused_revision()
            if revision is None or (
                self.pause_revision is not None and revision is not self.pause_revision
            ):
                return False
            self.pause_revision = revision
        return not await self.agent.admission.checked_reason(self.conversation, self.actor)

    def still_admitted(self):
        return self.agent.admission.still_allows(self.conversation, self.actor)

    def current_request(self):
        return self.trace not in self.reads.revoked and (
            not self.proactive or self.agent.proactive_pause.still_unpaused(self.pause_revision)
        )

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

    def live(self, pairs, sharing=True):
        # Storage-owner callback. Return only the matching provenance and safe citation.
        a, c = self.agent, self.conversation
        valid = {}
        if self.trace and (current := a.ledger.get("record", self.trace)):
            a.ledger.watch_web_reads(self.reads, current)
        for key, ref in pairs:
            inv = a.ledger.get("invocation", key[0])
            if not inv or sharing and not inv.get("web_images_shareable"):
                continue
            source = dict(invocation_id=key[0], source_offset=key[1])
            if not a.ledger.web_image_matches(
                source,
                ref,
                dict(channel_id=c.channel_id, conversation_id=c.conversation_id),
                sharing=sharing,
            ):
                continue
            r = a.ledger.get("record", inv["trace_id"])
            if not inv.get("finished_at"):
                continue
            link = (
                public_source(inv["result"]["material"]["url"])
                if inv.get("web_images_shareable")
                else None
            )
            if link or not sharing:
                try:
                    finished = datetime.fromisoformat(inv["finished_at"])
                except (ValueError, TypeError):
                    continue
                evidence = WebSource(
                    key,
                    ref,
                    inv["trace_id"],
                    finished,
                    r["scene"],
                    r["conversation_id"],
                    (inv["plugin_id"], inv["tool"]),
                    link,
                    inv.get("web_images_acquired_at", inv["finished_at"]),
                )
                if evidence.active(self):
                    a.ledger.watch_web_reads(self.reads, r)
                    valid[key] = evidence
        return valid

    def _delivered(self, row, index, ref):
        """On the storage owner, follow one delivered position, never a content hash."""
        links = row.get("web_image_sources") or ()
        parts = row.get("parts") or ()
        c = self.conversation
        if (
            row.get("status") != "sent"
            or row["channel_id"] != c.channel_id
            or row["conversation_id"] != c.conversation_id
            or index >= len(links)
            or not (source := links[index])
            or index >= len(parts)
            or parts[index].get("asset") != ref.model_dump(mode="json")
        ):
            return None
        key = (source["invocation_id"], source["source_offset"])
        return self.live([(key, ref)]).get(key)

    def delivery_source(self, row, index, ref):
        source = self._delivered(row, index, ref)
        return source.key if source else None

    def readable(self, slots):
        # Ordinary material reads (including V3) don't require sharing consent.
        valid = self.live([(s.key, s.asset) for s in slots if s.web_host], False)
        for slot in slots:
            if slot.delivery_source:
                intent, index = slot.key
                row = self.agent.ledger.get("intent", intent)
                if row and (source := self._delivered(row, index, slot.asset)):
                    if source.key == slot.delivery_source:
                        valid[slot.key] = source
        return valid

    async def check_picks(self, images, numbers, finalization):
        slots = [
            s
            for k, s in images.slots.items()
            if (s.web_host or s.delivery_source) and images.numbers[k] in numbers
        ]
        return not slots or len(await finalization.read(self.readable, slots)) == len(slots)

    async def prepare_images(self, snapshot, finalization):
        """Read provenance before queuing the model. This grants no access."""
        if not snapshot.web_messages and not snapshot.delivery_message:
            return {}, {}
        attached = {
            mid: [s for s in slots if s.key in snapshot.images.attached]
            for mid, slots in snapshot.web_messages.items()
        }
        if snapshot.delivery_message:
            mid, slots = snapshot.delivery_message
            attached[mid] = [s if s.delivery_source else None for s in slots]
        checked = [s for slots in attached.values() for s in slots if s]
        return attached, await finalization.read(self.readable, checked) if checked else {}

    def read_check(self, slots, sources):
        by_asset = {}
        for slot in slots:
            if slot and slot.key in sources:
                by_asset.setdefault(slot.asset.asset_id, []).append((sources[slot.key], slot))

        def valid(asset_id):
            if asset_id not in by_asset:
                return None
            return (
                self.current_request()
                and self.still_admitted()
                and any(source.current(self, slot) for source, slot in by_asset[asset_id])
            )

        return valid

    def prepare_request(self, snapshot, request, evidence, handoff):
        """Filter inside the dispatch task, immediately before binding the grants."""
        self.offered.clear()
        attached, valid = evidence
        checked = [s for slots in attached.values() for s in slots if s]
        sources = {
            provider: self.agent.host.runtimes[self.agent.cid, provider[0]].caption_commits
            for provider in (self.sources() if snapshot.sharing else ())
        }
        eligible = {s.key for s in checked if s.web_host and sources and self.fits(s.asset)}
        if not self.still_admitted():
            return None
        # The caller releases this after binding the exact filtered request,
        # before calling the backend. No plugin or storage call inside.
        handoff.enter_context(self.reads.lock)
        position = 0
        candidates = []
        messages = []
        for message in request.messages:
            slots = iter(attached.get(id(message), ()))
            parts = []
            for part in message.parts:
                if part.type == "image":
                    slot = next(slots, None)
                    if slot:
                        n = snapshot.images.numbers[slot.key]
                        source = valid.get(slot.key)
                        if not source or not source.current(self, slot) or part.asset != slot.asset:
                            # web_message emits a label directly before each image.
                            parts[-1] = TextPart(text=f"[网页图片 #{n}，已失效]")
                            continue
                        if (
                            slot.web_host
                            and source.link
                            and source.provider in sources
                            and not sources[source.provider].retired.is_set()
                            and n not in self.offered
                            and slot.key in eligible
                        ):
                            candidates.append(
                                ReplyImageCandidate(number=n, image_index=position + 1)
                            )
                            self.offered[n] = (slot, source, sources[source.provider])
                    position += 1
                parts.append(part)
            messages.append(
                message
                if len(parts) == len(message.parts)
                else message.model_copy(update={"parts": parts})
            )
        return request.model_copy(
            update={"messages": messages, "reply_image_candidates": candidates}
        )


@dataclass
class Selection:
    scope: Sharing
    slots: list
    origins: dict
    gates: frozenset
    sources: dict = field(default_factory=dict)
    notice: str | None = None
    card: str | None = None
    guarded: set = field(default_factory=set)
    failed: bool = False

    @classmethod
    def from_reply(cls, scope, numbers):
        if any(n not in scope.offered for n in numbers):
            return None
        picks = [scope.offered[n] for n in numbers]
        gates = {gate for _, _, gate in picks}
        if scope.proactive:
            if scope.pause_revision is None:
                return None
            gates.add(scope.pause_revision)
        return cls(
            scope,
            [s for s, _, _ in picks],
            origins={s.key: origin for s, origin, _ in picks},
            gates=frozenset(gates),
        )

    def matches(self, sources):
        # Only evidence from this exact request can authorize its remaining intents.
        return (
            not self.failed
            and all(sources.get(k) == v for k, v in self.origins.items())
            and not any(g.retired.is_set() for g in self.gates)
        )

    def grant(self, intent, token):
        from clytie.assets.store import web_image_access

        pid = next(
            b["plugin"]
            for b in self.scope.agent.config["channels"]
            if b["account"] == intent.channel_id
        )
        check = self.scope.read_check(self.slots, self.origins)
        return web_image_access(
            intent.companion_id,
            pid,
            [p.asset for p in intent.parts],
            token,
            web_valid=lambda aid: self.matches(self.origins) and check(aid),
        )

    def verify_files(self):
        store = self.scope.agent.host.asset_store
        snapshot = store.snapshot()
        for slot in self.slots:
            ref = slot.asset
            resolved = store.resolve(snapshot, self.scope.agent.cid, ref.asset_id)
            if (
                resolved.registration.appearance_only and not resolved.registration.web
            ) or resolved.registration.size != ref.size:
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
        return self.can_share(valid)

    def pin_caption(self, stack):
        # On the owner, after all writes and before the final commit decision.
        _, sources = self.delivery_state(self.scope.trace)
        for gate in sorted(self.gates, key=id):
            stack.enter_context(gate.lock)
        policy = web_policy(self.scope.agent)
        matched = self.matches(sources)
        return lambda now: (
            matched
            and all(policy.allows(v.acquired, v.finished, now) for v in self.origins.values())
            and not any(g.retired.is_set() for g in self.gates)
        )

    def delivery_state(self, trace):
        # Snapshot cancellation and the exact source positions together after
        # platform admission. No further wait between checking this and send.
        record = self.scope.agent.ledger.get("record", trace)
        return record, self.scope.live([(s.key, s.asset) for s in self.slots])

    def can_share(self, valid):
        a = self.scope.agent
        allowed = {
            p
            for p in self.scope.sources()
            if a.host.runtimes[a.cid, p[0]].caption_commits in self.gates
        }
        return (
            all(
                s.key in valid and valid[s.key].provider in allowed and self.scope.fits(s.asset)
                for s in self.slots
            )
            and self.scope.still_admitted()
            and self.current(valid)
        )

    def current(self, valid):
        return (
            self.matches(valid)
            and self.scope.current_request()
            and all(valid[s.key].current(self.scope, s) for s in self.slots)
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
        if intent.intent_id == self.card:
            # A standalone card for a pure image task needs an actual delivery.
            for key in self.sources:
                row = await finalization.read(self.scope.agent.ledger.get, "intent", key)
                if row and row["status"] == "sent":
                    break
            else:
                return False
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
    policy = web_policy(scope.agent)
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
            or not policy.active(inv, scope.agent.clock.now())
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
