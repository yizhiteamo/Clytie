"""Configured abilities and their conversation-specific descriptions."""

from __future__ import annotations

from dataclasses import dataclass

from clytie.config.permissions import approved_permissions, can_transcribe, can_watch_video

ROLE_NAMES = {"owner": "主人", "peer": "另一位伴侣", "member": "认识的人", "stranger": "其他人"}
SCENES = {"private": "私聊里", "group": "群里"}
HEADING = "你会做的事（要用到能力的事，以这里和本轮的能力状态为准）："
OVERVIEW_LIMIT = 1500


def video_scope(config):
    return config.get("tool_scopes", {}).get(
        "core_watch_video", {"private": ["owner"], "group": ["owner", "member", "stranger"]}
    )


def role_has_permission(config, declaration, role):
    grants = config.get("permissions", {}).get(role, ())
    return role in declaration["audience"] and (
        declaration["name"] in grants or (role == "owner" and "*" in grants)
    )


def scope_allows_role(scope, role, kind):
    if scope is None:
        return True
    if role is None or kind not in SCENES:
        return False
    roles = scope.get(kind)
    return roles is None or role in roles


@dataclass(frozen=True)
class RoleAccess:
    private_roles: frozenset[str]
    group_roles: frozenset[str]

    @property
    def private(self):
        return (self.private_roles | self.group_roles) <= {"owner"}


def tool_access(config, declaration):
    scope = config.get("tool_scopes", {}).get(declaration["name"])
    allowed = [role for role in ROLE_NAMES if role_has_permission(config, declaration, role)]
    return RoleAccess(
        frozenset(r for r in allowed if r != "stranger" and scope_allows_role(scope, r, "private")),
        frozenset(r for r in allowed if scope_allows_role(scope, r, "group")),
    )


def _who(roles, kind=None):
    if not roles:
        return "用不了"
    if roles == {"owner"}:
        return "只有主人能请你做"
    if roles == ROLE_NAMES.keys() or (kind == "group" and {"member", "stranger"} <= roles):
        return "大家都能请你做"
    return "、".join(name for role, name in ROLE_NAMES.items() if role in roles) + "能请你做"


@dataclass(frozen=True)
class _Ability:
    plugin: str
    key: str
    name: str
    text: str
    note: str
    access: RoleAccess
    plugin_level: bool = False
    fallback: bool = False

    def audience_text(self, kind, owner_private, hidden):
        access = self.access
        if self.plugin_level:
            return _who(access.group_roles) + ("，别人面前不提" if hidden else "")
        current, other = access.private_roles, access.group_roles
        if not current and not other:
            return "现在私聊和群里都用不了"
        if owner_private:
            if current == other == {"owner"}:
                return "只有主人能请你做" + ("，别人面前不提" if hidden else "")
            group = _who(other, "group")
            if group == "大家都能请你做":
                group = "大家都能"
            where = f"私聊里{_who(current)}，群里{group}"
            return where + ("，别人面前不提" if hidden else "")
        other_kind = "group"
        if kind == "group":
            current, other = other, current
            other_kind = "private"
        here = "这里" + _who(current, kind)
        if not current and other:
            return f"{here}，{SCENES[other_kind]}{_who(other, other_kind)}"
        return here

    def line(self, kind, owner_private, hidden):
        description = self.text + (f"（{self.note}）" if self.note else "")
        if not description.endswith(("。", "！", "？", ".", "!", "?")):
            description += "。"
        return f"- {self.name}：{description}{self.audience_text(kind, owner_private, hidden)}。"


def _fit(lines):
    length = sum(map(len, lines)) + len(lines) - 1
    if length <= OVERVIEW_LIMIT:
        return "\n".join(lines)
    omitted = 0
    while len(lines) > 1:
        length -= len(lines.pop()) + 1
        omitted += 1
        marker = f"还有 {omitted} 项没列出"
        if length + len(marker) + 1 <= OVERVIEW_LIMIT:
            lines.append(marker)
            break
    return "\n".join(lines)


@dataclass(frozen=True)
class AbilityCatalog:
    entries: tuple[_Ability, ...]
    names: frozenset[str]
    private_names: frozenset[str]
    hidden_private: frozenset[str]
    unusable_names: frozenset[str]
    hears_audio: bool

    def render(self, kind, *, owner_private, supports_images, has_appearance, sharing_access=None):
        owner_private = owner_private and kind == "private"
        lines = [HEADING]
        if supports_images:
            lines.append("- 看图：能看懂别人发来的图片和截图。")
        if sharing_access and (owner_private or not sharing_access.private):
            sharing = _Ability(
                "", "", "分享网页图片", "可以把看过的公开网页图片发到当前会话", "", sharing_access
            )
            lines.append(sharing.line(kind, owner_private, sharing_access.private))
        if self.hears_audio:
            lines.append("- 听语音：能听懂别人发来的语音。")
        lines.append("- 记事：会记住聊过的事，之后能想起来。")
        if supports_images and has_appearance:
            lines.append("- 认出自己：看到自己的形象时能认出来。")

        # A legacy summary can represent several tools. Decide visibility per tool
        # first, and only say to keep the shared description private if all are hidden.
        groups = {}
        for entry in self.entries:
            hidden = entry.key in self.hidden_private and entry.access.private
            if hidden and not owner_private:
                continue
            key = (entry.plugin, entry.access) if entry.fallback else entry
            if key in groups:
                first, previous_hidden = groups[key]
                groups[key] = first, previous_hidden and hidden
            else:
                groups[key] = entry, hidden
        lines.extend(entry.line(kind, owner_private, hidden) for entry, hidden in groups.values())
        return _fit(lines)


def build_ability_catalog(
    config, manifests, *, allows_transcription=None, allows_video=None, allows_links=None
):
    settings = config.get("plugins", {})
    enabled = {
        key for key, entry in settings.items() if not key.startswith("x-") and entry.get("enabled")
    }
    enabled.add(config.get("model", {}).get("plugin"))
    enabled.update(channel["plugin"] for channel in config.get("channels", ()))
    transcriber = config.get("audio", {}).get("transcriber")
    voice = manifests.get(transcriber, {})
    hears_audio = (
        transcriber in enabled
        and "transcriber" in voice.get("contributes", {})
        and (
            allows_transcription(transcriber)
            if allows_transcription
            else can_transcribe(
                voice.get("permissions", ()), approved_permissions(settings.get(transcriber, {}))
            )
        )
    )
    entries = []
    names, private_names, unusable_names = set(), set(), set()
    reader = config.get("video", {}).get("reader")
    manifest = manifests.get(reader, {})
    if (
        reader in enabled
        and "video_reader" in manifest.get("contributes", {})
        and (
            allows_video(reader)
            if allows_video
            else can_watch_video(
                manifest.get("permissions", ()), approved_permissions(settings.get(reader, {}))
            )
        )
    ):
        scope = video_scope(config)
        access = RoleAccess(
            *(
                frozenset(role for role in ROLE_NAMES if scope_allows_role(scope, role, kind))
                for kind in ("private", "group")
            )
        )
        key = "core_watch_video"
        fetcher = config.get("video", {}).get("fetcher")
        links = (
            fetcher in enabled
            and "video_fetcher" in manifests.get(fetcher, {}).get("contributes", {})
            and (allows_links is None or allows_links(fetcher))
        )
        description = "能看别人发来的视频和视频链接" if links else "能看别人发来的视频"
        entries.append(_Ability(reader, key, "看视频", description, "", access))
        names.add(key)
        if access.private:
            private_names.add(key)
    for pid in sorted(manifests.keys() & enabled):
        manifest = manifests[pid]
        if top := manifest.get("ability"):
            audience = frozenset(top.get("audience", ("owner",)))
            access = RoleAccess(audience, audience)
            entries.append(
                _Ability(pid, pid, top["name"], top["text"], top.get("note", ""), access, True)
            )
            names.add(pid)
            if access.private:
                private_names.add(pid)
        for tool in sorted(manifest["contributes"].get("tools", ()), key=lambda t: t["name"]):
            name = tool["name"]
            names.add(name)
            access = tool_access(config, tool)
            if access.private:
                private_names.add(name)
            if not access.private_roles and not access.group_roles:
                unusable_names.add(name)
            ability = tool.get("ability")
            if ability is None:
                # Legacy manifest titles and summaries allow multiline text.
                title = " ".join(manifest["name"].splitlines())
                text = " ".join(manifest["summary"].splitlines())
                entries.append(_Ability(pid, name, title, text, "", access, fallback=True))
            else:
                entries.append(
                    _Ability(
                        pid, name, ability["name"], ability["text"], ability.get("note", ""), access
                    )
                )
    public = set(config.get("abilities", {}).get("public", ()))
    return AbilityCatalog(
        tuple(entries),
        frozenset(names),
        frozenset(private_names),
        frozenset(private_names - public),
        frozenset(unusable_names),
        hears_audio,
    )
