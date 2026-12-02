"""Companion-scoped confirmation records for permissions that disclose content."""

CONSENT_DESCRIPTIONS = {
    "appearance.read": "参考图会随画图请求发给画图服务商",
    "media.inbound.read": "别人发来的图片会随请求发给画图等服务商",
}


def approved_permissions(setting, declared):
    if "approved_permissions" not in setting:
        # Before V3 an enabled appearance reader had already shown its consent prompt.
        return {"appearance.read"} & set(declared) if setting.get("enabled") is True else set()
    record = setting["approved_permissions"]
    if not isinstance(record, (list, tuple)):
        return set()
    return {p for p in record if isinstance(p, str) and p in CONSENT_DESCRIPTIONS}


def pending_permissions(setting, declared):
    return (CONSENT_DESCRIPTIONS.keys() & declared) - approved_permissions(setting, declared)


def permission_notice(cid, pid, permission):
    return {
        "code": "plugin_permission_pending",
        "companion_id": cid,
        "plugin_id": pid,
        "permission": permission,
        "message": f"插件 {pid} 申请 {permission}，需要确认",
    }
