"""Pinned CLI preset. Keep the strict config and bait checks tied to this version."""

import re

VERSION = "0.166.0-alpha.6"
# 此版本即使传 --disable 也保留执行引擎。向模型提供命令工具的 shell_tool 必须关闭。
KNOWN_ENABLED = frozenset({"unified_exec"})
DISABLED = """shell_tool unified_exec unified_exec_tty shell_snapshot shell_snapshot_v2
view_image image_generation browser_annotation_api browser_use browser_use_external
browser_use_full_cdp_access computer_use in_app_browser in_app_local_automation apps
enable_mcp_apps plugins plugin_discovery_prefetch remote_plugin plugin_sharing
skill_mcp_dependency_install skill_search mcp_connection_sharing mcp_tool_list_changed
tool_call_mcp_elicitation mcp_oauth_refresh_coordination hooks multi_agent multi_agent_v2
goals memories code_mode code_mode_host code_mode_interrupt sleep_tool tool_suggest
incremental_tools request_permissions_tool default_mode_request_user_input
send_message_to_user_async workspace_dependencies daemon_auto_start
unbounded_connection_retries""".split()
# Exact messages for this version only, before the first turn starts.
STARTUP_WARNINGS = frozenset(
    {
        "Code Mode is unavailable because code-mode host is disabled. "
        "Code mode will fail closed; enable `features.code_mode_host` and install `codex-code-mode-host`."
    }
)
OPTIONS = [
    "suppress_unstable_features_warning=true",
    'web_search="disabled"',
    "mcp_servers={}",
    'approval_policy="never"',
    "project_doc_max_bytes=0",
    "skills.bundled.enabled=false",
    "skills.include_instructions=false",
    'history.persistence="none"',
    'personality="none"',
]
COMMAND = [
    "codex",
    "exec",
    "--ephemeral",
    "--skip-git-repo-check",
    "--ignore-user-config",
    "--sandbox",
    "read-only",
    "--json",
    "--strict-config",
    *(arg for name in DISABLED for arg in ("--disable", name)),
    "--enable",
    "skip_host_skill_discovery",
    *(arg for opt in OPTIONS for arg in ("-c", opt)),
    "-c",
    "{instructions}",
    "-c",
    "{effort}",
    "-C",
    "{workdir}",
    "-m",
    "{model}",
    "{schema}",
    "{images}",
    "-",
]
JSONL = dict(
    final=dict(type="item.completed", item_type="agent_message", path="item.text"),
    usage=dict(
        type="turn.completed",
        path="usage",
        fields={
            k: k
            for k in (
                "input_tokens",
                "cached_input_tokens",
                "cache_write_input_tokens",
                "output_tokens",
            )
        },
    ),
    error=[
        dict(type="error", path="message"),
        dict(type="error", path="error.message"),
        dict(type="turn.failed", path="error.message"),
        dict(type="item.completed", item_type="error", path="item.message"),
    ],
)
SELECTORS = {
    **JSONL,
    "ignore_errors": [r"\A" + re.escape(msg) + r"\Z" for msg in sorted(STARTUP_WARNINGS)],
}
# observed: recorded model rejection and schema rejection in the fictional CLI probe.
OBSERVED = [
    dict(
        code="invalid_request",
        pattern=r"The '[^'\r\n]+' model is not supported when using Codex with a ChatGPT account\.",
    ),
    dict(
        code="invalid_request", pattern=r"Invalid schema for response_format 'codex_output_schema':"
    ),
]
# source: specific messages embedded in the pinned Linux package, not seen in the probe.
SOURCE = [
    dict(
        code="auth_invalid",
        pattern=r"Your access token could not be refreshed(?: automatically| because your refresh token (?:has expired|was already used))?\. Please log out and sign in again\.",
    ),
    dict(code="quota_exhausted", pattern=r"You['’]ve hit your usage limit\."),
    dict(code="transient", pattern=r"stream disconnected before completion:"),
]
DEFAULTS = dict(
    errors=OBSERVED + SOURCE,
    quota=dict(source="codex_rate_limits"),
    command=COMMAND,
    context_chars=60_000,
    agent=True,
    output="jsonl",
    schema_flag="--output-schema",
    image_flag="-i",
)
