"""In-memory authority for the one explicitly selected offline tool."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from clytie.plugin_host.registry import Registration
from clytie.sdk.types import Actor, Conversation

if TYPE_CHECKING:
    from .feed import FeedScene
    from .service import Agent


@dataclass
class ToolSelection:
    # A registration belongs to one worker lifetime. A shallow copy of the
    # reply context must share this grant, including any loss of eligibility.
    agent: "Agent" = field(repr=False)
    name: str
    registration: Registration | None
    actor: Actor
    conversation: "Conversation | FeedScene"
    proactive: bool
    denied: str | None = None

    @classmethod
    def bind(cls, agent, actor, conversation, proactive):
        pid = agent.host._update_target
        if not pid or actor is None:
            return None
        visible = agent.visible_declarations(not proactive and actor.role != "owner")
        for name, (plugin, _) in visible.items():
            if pid == plugin:
                registrations = agent.host.registrations(agent.cid, "tool")
                reg = next((r for r in registrations if r.plugin_id == pid and r.key == name), None)
                return cls(agent, name, reg, actor, conversation, proactive)
        return None

    def check(self):
        agent = self.agent
        reason = agent.reason(self.actor, self.name, self.conversation)
        visible = agent.visible_declarations(not self.proactive and self.actor.role != "owner")
        if self.name not in visible:
            reason = "permission"
        elif self.proactive and (
            self.actor != agent.proactive_actor(self.conversation)
            or self.name not in agent.config.get("proactive", {}).get("tools", {})
        ):
            reason = "permission"
        elif self.proactive and agent.protection.active and visible[self.name][1].get("heavy"):
            reason = "protection_mode"
        if reason is None and not any(
            reg is self.registration for reg in agent.host.registrations(agent.cid, "tool")
        ):
            reason = "maintenance"
        self.denied = self.denied or reason
        return reason or self.denied


def restrict_offline_tools(agent, request, selection):
    """Remove lost authority on each dispatch, preserving the frozen messages."""
    host = agent.host
    active = {(r.plugin_id, r.key) for r in host.registrations(agent.cid, "tool")}
    missing = set()
    unavailable = set()
    if selection is not None and selection.check():
        unavailable.add(selection.name)
        if selection.name not in agent.visible_declarations(
            not selection.proactive and selection.actor.role != "owner"
        ):
            missing.add(selection.name)
    for name, (pid, _) in agent.declarations().items():
        if pid not in host._offline_tools:
            continue
        if pid == host._update_target:
            if host._tool_closing:
                missing.add(name)
                continue
            if selection is None or name != selection.name:
                unavailable.add(name)
            if host.tool_maintenance(agent.cid, pid):
                # Keep A's public definition while neither worker is registered.
                continue
        if (pid, name) not in active:
            missing.add(name)
    allowed = request.callable_tools
    if allowed is None:
        missing.update(unavailable)
    tools = tuple(spec for spec in request.tools if spec.name not in missing)
    if allowed is not None:
        names = {spec.name for spec in tools} - unavailable
        allowed = tuple(name for name in allowed if name in names)
    if tools == request.tools and allowed == request.callable_tools:
        return request
    return request.model_copy(update={"tools": tools, "callable_tools": allowed})
