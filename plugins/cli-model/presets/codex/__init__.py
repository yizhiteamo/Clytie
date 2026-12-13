"""Pinned CLI preset. Keep the strict config and bait checks tied to this version."""

import re

VERSION = "0.177.3"
SUPPORTS_RESIDENT = True
HOME = "/home/codex/.codex"
# 0.177.3 传 --disable 后仍开启。命令入口 shell_tool 和守护进程自启必须关闭。
KNOWN_ENABLED = frozenset({"unified_exec", "daemon_updates"})
# 仅允许这些附属开关为 true。已移除的开关仍会出现在 features list 中。
ALLOWED_ENABLED = {
    "code_mode_host_output_truncation": "只限制宿主输出长度，Code Mode 宿主已关闭",
    "collaboration_modes": "已移除的协作模式兼容标记，多代理入口已关闭",
    "compaction_image_budget": "限制压缩上下文时的图片预算",
    "concurrent_reasoning_summaries": "控制推理摘要的并发处理",
    "content_item_kinds": "标记内容项类型",
    "enable_request_compression": "压缩传输请求",
    "fast_mode": "快慢档选择能力，不提供工具",
    "guardian_approval": "保留审批检查，不授予工具权限",
    "guardian_include_additional_context": "只改变审批检查的上下文",
    "guardian_reuse_parent_compaction": "只复用审批上下文的压缩结果",
    "hide_model_catalog_in_context": "隐藏上下文中的模型目录",
    "instant_interrupt": "允许立即中断请求",
    "item_ids": "已移除的项目编号兼容标记",
    "omit_skill_descriptions": "省略技能描述，宿主技能发现已关闭",
    "realtime_conversation": "已移除的实时对话兼容标记",
    "reasoning_effort_override": "允许指定推理强度",
    "resize_all_images": "已移除的图片缩放兼容标记",
    "skip_host_skill_discovery": "必须开启，阻止发现宿主技能",
    "sqlite": "已移除的本地存储兼容标记",
    "steer": "已移除的对话引导兼容标记",
    "terminal_resize_reflow": "已移除的终端重排兼容标记",
    "tool_search_always_defer_mcp_tools": "已移除的延迟加载兼容标记，MCP 服务列表为空",
    "tui_app_server": "已移除的终端界面兼容标记",
    "tui_workspace": "仅用于交互式终端工作区界面",
    "ultrafast_mode": "速度档位选择能力，不提供工具",
    "unified_image_budget": "限制图片输入预算",
    "untrusted_as_tool_output": "标记不受信任内容的呈现方式",
    "worktrees": "已移除的工作树兼容标记",
    "write_stdin_approval": "控制写入标准输入的审批，命令工具已关闭",
}

DISABLED = """shell_tool unified_exec unified_exec_tty shell_snapshot shell_snapshot_v2
view_image image_generation browser_annotation_api browser_use browser_use_external
browser_use_full_cdp_access computer_use in_app_browser in_app_local_automation apps
enable_mcp_apps plugins plugin_discovery_prefetch remote_plugin plugin_sharing
skill_mcp_dependency_install skill_search mcp_connection_sharing mcp_tool_list_changed
tool_call_mcp_elicitation mcp_oauth_refresh_coordination hooks multi_agent multi_agent_v2
goals memories code_mode code_mode_host code_mode_interrupt sleep_tool tool_suggest
incremental_tools request_permissions_tool default_mode_request_user_input
send_message_to_user_async workspace_dependencies daemon_auto_start
unbounded_connection_retries
agent_message_board agent_message_board_mcp wake_on_agent_messages multi_agent_v2_dynamic_tools
subagent_thread_environments runtime_agent_instances multi_env_copy_file
apps_early_resource_discovery catalog_apps_instructions connector_tool_result_passthrough
codex_apps_mcp_2026_07_28 mcp_2026_07_28 mcp_lazy_stdio_startup mcp_shared_repl_cwd
multi_environment_mcp mcp_refresh_reason_telemetry non_prefixed_mcp_tool_names
code_mode_all_tools_schema code_mode_mcp_result_dedup code_mode_schema_composition
code_mode_tool_search code_mode_only code_mode_only_strict_3p_tools code_mode_prewarm
command_sessions_world_state compact_filesystem_context config_tools daemon_updates
defer_async_user_messaging defer_current_time_tool defer_goal_tools defer_image_generation
file_backed_tool_audio guardian_audio_transcription guardian_conversation_history_tools
image_generation_animation incremental_exec_tools incremental_tools_legacy incremental_tools_legacy_gcp
model_catalog_lookup pets pets_creation realtime_frames_local web_search_indexed_default
standalone_web_search chronicle external_agent_memory_import
deferred_executor executor_capability_discovery executor_capability_discovery_v2
artifact in_app_chat in_app_dictation in_app_updates in_app_voice recommended_plugins
auth_elicitation network_proxy skill_catalog_deltas mentions_v2
api_key_model_discovery model_catalog_in_context bedrock_setup_wizard gateway_setup_wizard
gcp_setup_wizard cli_daybreak daybreak_program_propagation api_key_cyber_access_programs
deferred_tool_world_state prediction_preserve_parent_tools retain_client_tool_outputs
system_proxy_fallback statsig_gates""".split()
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
        pattern=r"Your access token could not be refreshed(?: because your refresh token (?:has expired|was already used))?\. Please log out and sign in again\.",
    ),
    dict(code="quota_exhausted", pattern=r"You’ve hit your usage limit\."),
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
