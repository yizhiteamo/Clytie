"""Companion-scoped confirmation records for permissions that disclose content."""

CONSENT_DESCRIPTIONS = {
    "appearance.read": "参考图会随画图请求发给画图服务商",
    "media.inbound.read": "别人发来的图片会随请求发给画图等服务商",
    "audio.upload": "语音、她的名字和转写提示词会发给转写服务商",
}


def approved_permissions(setting):
    record = setting.get("approved_permissions")
    if not isinstance(record, (list, tuple)):
        return set()
    return {p for p in record if isinstance(p, str) and p in CONSENT_DESCRIPTIONS}


def pending_permissions(setting, declared):
    return (CONSENT_DESCRIPTIONS.keys() & declared) - approved_permissions(setting)


def requires_upload(declared):
    return not {"network", "network.public"}.isdisjoint(declared)


def can_transcribe(declared, granted):
    return not requires_upload(declared) or (
        "audio.upload" in declared and "audio.upload" in granted
    )


def missing_upload_notice(cid, pid):
    return {
        "code": "audio_upload_undeclared",
        "companion_id": cid,
        "plugin_id": pid,
        "permission": "audio.upload",
        "message": f"插件 {pid} 会联网，但没有申请 audio.upload，不能用来转写。需要插件先申请这项权限，再由你确认",
    }


def permission_notice(cid, pid, permission):
    return {
        "code": "plugin_permission_pending",
        "companion_id": cid,
        "plugin_id": pid,
        "permission": permission,
        "message": f"插件 {pid} 申请 {permission}，需要确认",
    }
