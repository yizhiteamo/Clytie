"""Pre-generated private reply notices and their companion-local state."""

import asyncio
import json
from collections import Counter
from random import Random

from clytie.backup.coordination import companion_coordinator, run_sync
from clytie.plugin_host.snapshots import atomic_read, atomic_write, canonical, contained
from clytie.plugin_host.support import finish_cleanup
from clytie.sdk.types import ChatMessage, TextPart

from .background_model import generate
from .judgment import first_object
from .persona import Persona

DEFAULT_TEXT = {
    "network_wait": "网络有点卡，我缓一下就回你。",
    "fallback": "刚刚卡住了，这条没能回上。",
}
INSTRUCTION = (
    "请按给定人设的口吻，为两种情况各写 3 到 5 句备用的私聊提示。只返回 JSON 对象，"
    '格式为 {"network_wait":["…"],"fallback":["…"]}。每句不超过 30 字。'
    "不写名字和称呼，不承诺具体时间，不编造当时在做什么，不声称自己是真人。"
    "network_wait 表达收到了，等网络好了回你。fallback 只表达这条没回上，"
    "不请对方重发，也不承诺之后会回。"
)


def state_path(root):
    return contained(root, root / "state/reply_notices.json")


def read_state(root):
    try:
        value = json.loads(atomic_read(state_path(root)))
        if not isinstance(value, dict) or value.get("version") != 1:
            return {}
        groups = value.get("candidates", {})
        if (
            isinstance(value.get("last_result"), dict)
            and isinstance(groups, dict)
            and all(
                kind in DEFAULT_TEXT
                and isinstance(items, list)
                and len(items) <= 5
                and all(isinstance(item, str) and 1 <= len(item) <= 30 for item in items)
                for kind, items in groups.items()
            )
        ):
            return value
    except (OSError, ValueError):
        pass
    return {}


async def filter_candidates(text, outbound):
    values = first_object(text)
    if (
        not isinstance(values, dict)
        or values.keys() != DEFAULT_TEXT.keys()
        or not all(isinstance(items, list) for items in values.values())
    ):
        raise ValueError("invalid_response")
    candidates, counts = {}, {}
    for kind in DEFAULT_TEXT:
        accepted, reasons = [], Counter()
        for raw in values[kind]:
            reason = None
            if not isinstance(raw, str):
                reason = "type"
            else:
                sentence = raw.strip()
                if not 1 <= len(sentence) <= 30:
                    reason = "length"
                elif raw.splitlines() != [raw] or "<" in raw or ">" in raw:
                    reason = "characters"
                elif sentence in accepted:
                    reason = "duplicate"
                elif len(accepted) == 5:
                    reason = "limit"
                elif await outbound.check(sentence, "stranger_private"):
                    reason = "outbound"
                else:
                    accepted.append(sentence)
            if reason:
                reasons[reason] += 1
        candidates[kind] = accepted
        counts[kind] = dict(
            kept=len(accepted), dropped=sum(reasons.values()), reasons=dict(reasons)
        )
    return candidates, counts


class ReplyNotices:
    def __init__(self, agent, persona_root):
        self.agent, self.persona_root = agent, persona_root
        self.lock = asyncio.Lock()
        self.random = Random(agent.host.seed)
        self.saved = None
        self.last_sent = {}
        self.send_locks = {kind: asyncio.Lock() for kind in DEFAULT_TEXT}

    @property
    def generated(self):
        config = self.agent.config
        return config.get("model_outage", {}).get("enabled", True) and (
            config.get("replies", {}).get("source") == "generated"
        )

    async def select(self, kind):
        configured = self.agent.config.get("replies", {}).get(kind + "_private", DEFAULT_TEXT[kind])
        if not self.generated or not configured:
            return configured
        if self.saved is None:
            saved = await asyncio.to_thread(read_state, self.persona_root.parent)
            if self.saved is None:
                self.saved = saved
        items = self.saved.get("candidates", {}).get(kind, [])
        if not items:
            return configured
        return self.random.choice([s for s in items if s != self.last_sent.get(kind)] or items)

    def sent(self, kind, text):
        self.last_sent[kind] = text

    def _model(self):
        binding = self.agent.config["model"]
        units = self.agent.host.unit_configs.get((self.agent.cid, binding["plugin"]), ())
        config = units[0]["config"] if units else binding.get("config", {})
        return {"plugin": binding["plugin"], "name": config.get("model")}

    async def generate(self, *, force=False):
        async with self.lock:
            agent = self.agent
            saved = await asyncio.to_thread(read_state, self.persona_root.parent)
            self.saved = saved
            if not force and not self.generated:
                return saved
            model = self._model()
            reason = "persona_unavailable"
            try:
                persona = await asyncio.to_thread(Persona, self.persona_root, agent.config)
                if (
                    not force
                    and saved.get("persona_sha256") == persona.sha256
                    and saved.get("model") == model
                    and saved.get("last_result", {}).get("status") == "ok"
                ):
                    return saved
                public = persona.scene_text("stranger_private", public_only=True)
                reason = "model_failed"
                turn = await generate(
                    agent,
                    [
                        ChatMessage(role="system", parts=[TextPart(text=INSTRUCTION)]),
                        ChatMessage(role="user", parts=[TextPart(text=public)]),
                    ],
                    purpose="reply_notice",
                )
                if turn.finish != "stop":
                    raise ValueError
                reason = "invalid_response"
                groups, counts = await filter_candidates(turn.text or "", agent.outbound)
                result = {"status": "ok", "counts": counts}
                saved = {
                    "version": 1,
                    "persona_sha256": persona.sha256,
                    "model": model,
                    "generated_at": agent.clock.now().isoformat(),
                    "candidates": groups,
                    "last_result": result,
                }
            except Exception:
                result = {"status": "failed", "reason": reason}
                saved = {**saved, "version": 1, "last_result": result}

            def persist():
                coordinator = companion_coordinator(agent.host.home, agent.cid, agent.clock)
                with coordinator.commit():
                    atomic_write(state_path(self.persona_root.parent), canonical(saved))

            def audit():
                with agent.ledger.transaction():
                    agent.ledger.audit("reply_notices.generated", **result)

            async def commit():
                await asyncio.to_thread(persist)
                self.saved = saved
                await run_sync(agent.ledger, audit)

            _, cancelled = await finish_cleanup(commit())
            if cancelled:
                raise asyncio.CancelledError
            return saved
