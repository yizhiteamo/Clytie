"""Per-agent binding selection. A Call belongs to just one logical request."""

from dataclasses import dataclass, field
from datetime import timedelta

from clytie.config.model_bindings import ROUTES, bindings
from clytie.sdk import PluginUnavailable
from clytie.sdk.types import ModelTurn

from .model_outage import ModelUnreachable

COOLDOWNS = {"auth_invalid": 1800, "quota_exhausted": 1800, "unavailable": 300}


class BackendStopped(Exception):
    """An enabled routing candidate disappeared before model execution."""


class ImageDispatch:
    """Last backend actually entered in one logical web-image call."""

    def __init__(self, clock, token, count, record_deadline):
        self.record_deadline = record_deadline
        self.clock = clock
        self.token = token
        self.count = count
        self.pending = None
        self.request = self.result = None
        self.duration_ms = 0
        self.late = False
        self.routed = False

    @property
    def timely_reply(self):
        # An error is provisional until routing has finished. Never extend
        # the time available to prepare or dispatch another backend.
        return (
            self.result is not None
            and not self.late
            and (self.result.finish != "error" or self.routed)
        )

    def expired(self, child, limit, *, accepting=False):
        # Only a deadline from the record can cancel the whole task. The
        # request budget is also used by ordinary conversations and retries.
        now = self.clock.now()
        if self.record_deadline is not None and now >= self.record_deadline:
            self.token.cancel("deadline")
        if accepting and self.timely_reply:
            return False
        if now >= limit or (accepting and self.late):
            child.cancel("deadline")
            return True
        return False

    def start(self, route, request):
        if self.request is None and self.count:
            self.pending = self.count()
        self.request = request
        self.plugin = route.plugin
        self.fields = route.fields()
        self.result = None
        self.started = self.clock.monotonic()

    def finish_execution(self):
        self.duration_ms += round((self.clock.monotonic() - self.started) * 1000)

    def returned(self, result, cancel):
        self.result = result
        self.late = cancel.cancelled or self.clock.now() >= self.request.budget.deadline


@dataclass
class Call:
    backend: str = "model"
    plugin: str = ""
    skipped: list = field(default_factory=list)
    start: int = 0
    index: int = 0
    retry_delay: int | None = None
    should_retry: bool = False
    network_failed: bool = False
    selecting: bool = False
    image_context: object = None
    image_viewer: object = None
    image_owner: object = None
    dispatch: ImageDispatch | None = None

    def fields(self):
        return dict(backend=self.backend, fallback_from=list(self.skipped))


@dataclass
class Cursor:
    index: int = 0


def error(code):
    return ModelTurn(finish="error", usage={}, error={"code": code, "message": ""})


class Routing:
    def __init__(self, agent):
        self.agent = agent
        self.chains = {}
        self.cooling = {}
        self.disabled = {}
        self.warnings = {}
        self.last = {}
        self.changed = {}
        self.budgets = {}
        self.image_replies = set()
        self._refresh_bindings()

    def _refresh_bindings(self):
        # Follow the active in-memory units, never a pending edit on disk.
        chains = {}
        for item, key, path in bindings(self.agent.config):
            chains.setdefault(key.partition(":")[0], []).append((key, item["plugin"], path))

        for base, entries in self.chains.items():
            if chains.get(base) != entries:
                for key, _, _ in entries:
                    self.cooling.pop(key, None)
                    self.disabled.pop(key, None)
                    self.warnings.pop(key, None)
                self.last.pop(base, None)
                self.changed.pop(base, None)
                self.budgets.pop(base, None)
        self.chains = chains

    def chain(self, purpose):
        self._refresh_bindings()
        base = ROUTES[purpose][0]
        return base if base in self.chains else "model"

    def configure(self):
        agent = self.agent
        self.warnings.clear()
        self.disabled.clear()
        self.budgets.clear()
        self.image_replies.clear()
        models = {
            (r.key, r.plugin_id): r.implementation
            for r in agent.host.registrations(agent.cid, "model")
        }
        for base, entries in self.chains.items():
            first = None
            for key, pid, path in entries:
                impl = agent.model if key == "model" else models.get((key, pid))
                reason = None
                try:
                    features = (
                        agent.features if key == "model" else impl.features() if impl else None
                    )
                except PluginUnavailable as exc:
                    if key == base:
                        raise
                    reason = (
                        exc.code
                        if exc.code.isascii() and exc.code.isidentifier() and len(exc.code) <= 64
                        else "unavailable"
                    )
                    features = None
                if features and features.warnings:
                    self.warnings[key] = list(features.warnings)
                if key == base:
                    if features and features.agent_type:
                        raise ValueError("unsupported_model_type")
                    first = features
                if not features:
                    if key == base:
                        continue
                    reason = reason or "unavailable"
                elif features.agent_type:
                    reason = "agent_type"
                elif first:
                    reason = next(
                        (
                            cap
                            for cap in ("supports_tools", "supports_images")
                            if getattr(first, cap) and not getattr(features, cap)
                        ),
                        None,
                    )
                if reason:
                    location = ".".join(map(str, path[:-1])) + f"[{path[-1]}]"
                    self.disabled[key] = f"{location}: {reason}"
                    agent.log.warning(
                        "model.backend_disabled", backend=key, reason=self.disabled[key]
                    )
                    continue
                if features.supports_image_reply:
                    self.image_replies.add(key)
                self.budgets[base] = min(
                    self.budgets.get(base, features.context_chars), features.context_chars
                )
        agent.features = agent.features.model_copy(update={"context_chars": self.budgets["model"]})

    def budget(self, purpose, default):
        base = ROUTES[purpose][0]
        if base not in self.chains:
            base = "model"
        if len(self.chains[base]) == 1:
            return default
        return min(default, self.budgets.get(base, default))

    def cooldown(self, key):
        state = self.cooling.get(key)
        if state and self.agent.clock.now() >= state[0]:
            self.cooling.pop(key)
            return None
        return state

    def blocked(self):
        if self.agent.model_health != "auth_invalid":
            return False
        # Do not discard inbound messages when a different chat binding can serve them.
        if self.agent.model_error_code == "auth_invalid" and not self.cooldown("model"):
            return False
        return not any(
            key not in self.disabled and not self.cooldown(key)
            for key, _, _ in self.chains["model"][1:]
        )

    def status(self):
        result = {}
        for purpose, (base, _) in ROUTES.items():
            if base not in self.chains:
                continue
            items = []
            for key, pid, _ in self.chains[base]:
                row = dict(backend=key, plugin=pid, status="ok")
                if key in self.disabled:
                    row.update(status="disabled", reason=self.disabled[key])
                elif state := self.cooldown(key):
                    row.update(status="cooling", until=state[0].isoformat(), reason=state[1])
                if key in self.warnings:
                    row["warnings"] = self.warnings[key]
                items.append(row)
            result[purpose] = dict(
                backends=items,
                last_success=self.last.get(base),
                changed_at=self.changed.get(base),
                context_chars=self.budgets.get(base),
            )
        if prefer := self.agent.config.get("model_routing", {}).get("prefer"):
            result["chat"]["prefer"] = prefer
        return result

    def order(self, base, purpose, scene, conversation_id):
        entries = self.chains[base]
        if purpose == "chat" and conversation_id is not None:
            for rule in self.agent.config.get("model_routing", {}).get("prefer", ()):
                if scene in rule.get("scenes", ()) or conversation_id in rule.get(
                    "conversations", ()
                ):
                    key = rule["backend"]
                    return sorted(entries, key=lambda row: row[0] != key), True
        return entries, False

    def _success(self, base, call):
        agent = self.agent
        previous = self.last.get(base, base)
        self.last[base] = call.backend
        if previous == call.backend:
            return
        purpose = next(p for p, (b, _) in ROUTES.items() if b == base)
        code = "recovered" if call.backend == base else "continuation"
        if call.skipped:
            code = call.skipped[-1]["code"]
        self.changed[base] = agent.clock.now().isoformat()
        agent.model_outage.record(
            "model.route_changed",
            route=purpose,
            from_backend=previous,
            to_backend=call.backend,
            code=code,
            changed_at=self.changed[base],
        )
        if (previous == base) == (call.backend == base):
            return
        direction = "back" if call.backend == base else "away"
        if forward := getattr(agent, "forward_model_route", None):
            forward(
                dict(
                    route=purpose,
                    direction=direction,
                    backend=call.backend,
                    plugin=call.plugin,
                    code=code,
                )
            )

    def _observe(self, call, turn):
        agent = self.agent
        key = call.backend
        code = turn.error.code if turn.error else None
        if key == "model":
            agent.observe_model_health(turn)
            agent.protection.update(turn.quota)
        if turn.finish in ("tool_calls", "stop"):
            agent.model_outage.model_succeeded()
        if turn.finish != "error" or code not in COOLDOWNS:
            return
        seconds = (
            agent.config.get("model_routing", {})
            .get("cooldown_seconds", {})
            .get(code, COOLDOWNS[code])
        )
        now = agent.clock.now()
        resets = (
            [w.resets_at for w in turn.quota.windows if w.resets_at and w.resets_at > now]
            if turn.quota and code == "quota_exhausted"
            else []
        )
        self.cooling[key] = (min(resets) if resets else now + timedelta(seconds=seconds), code)

    async def run(
        self, call, purpose, request, token, attempt, *, scene=None, conversation_id=None
    ):
        agent = self.agent
        base = self.chain(purpose)
        entries, preferred = self.order(base, purpose, scene, conversation_id)
        turn = None
        pending = []
        for i, (key, pid, _) in enumerate(entries[call.start :], call.start):
            token.raise_if_cancelled()
            if key in self.disabled or self.cooldown(key):
                pending.append(
                    dict(backend=key, code="disabled" if key in self.disabled else "cooling")
                )
                continue
            if turn is not None and agent.clock.now() >= request.budget.deadline:
                break
            previous = call.backend, call.plugin, call.index, call.skipped
            call.skipped = [*call.skipped, *pending]
            first = turn is None
            call.backend, call.plugin, call.index = key, pid, i
            try:
                turn = await attempt()
            except BackendStopped:
                call.backend, call.plugin, call.index, call.skipped = previous
                pending.append(dict(backend=key, code="disabled"))
                continue
            pending.clear()
            if turn.finish == "cancelled" or token.cancelled:
                return turn
            if (
                call.selecting
                and turn.error
                and turn.error.code.lower()
                in (
                    "invalid_response",
                    "incomplete_response",
                    "refusal",
                    "content_filter",
                    "content_policy_violation",
                    "safety_violation",
                    "moderation_blocked",
                    "safety",
                )
            ):
                call.network_failed = False
                # A structured refusal wins even over a conflicting success or tool call.
                turn = error(turn.error.code).model_copy(
                    update={"usage": turn.usage, "quota": turn.quota}
                )
                self._observe(call, turn)
                return turn
            self._observe(call, turn)
            if turn.finish in ("stop", "tool_calls"):
                if not preferred:
                    self._success(base, call)
                return turn
            if turn.finish == "deadline":
                break
            if first and ModelUnreachable.matches(turn):
                call.network_failed = True
                if (
                    call.retry_delay is not None
                    and agent.clock.now() + timedelta(seconds=call.retry_delay)
                    < request.budget.deadline
                ):
                    call.should_retry = True
                    return turn
            code = turn.error.code if turn.error else "model_error"
            # Do not forward unstructured plugin diagnostics to notices or audits.
            if not code.isascii() or not code.isidentifier() or len(code) > 64:
                code = "model_error"
            pending.append(dict(backend=key, code=code))
        # The last failure is itself the result, not a prior fallback.
        call.skipped.extend(pending if turn is None else pending[1:])
        if turn is None:
            call.backend, call.plugin = entries[call.start][:2]
            call.index = call.start
            state = self.cooldown(call.backend)
            return error(state[1] if state else "unavailable")
        return turn
