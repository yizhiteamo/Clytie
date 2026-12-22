"""The container never receives the plugin's storage root or host environment."""

import asyncio
import json
import os
import re
import secrets
from contextlib import contextmanager
from datetime import datetime

from .presets import codex

RESIDENT_TMPFS = tuple(
    f"{codex.HOME}/{name}"
    for name in ("sessions", "archived_sessions", "thread-writer-locks", "tmp")
)


class CheckFailed(Exception):
    cleanup_failed = False

    def __init__(self, code, *, backend_failure=None, usage=None):
        super().__init__(code)
        self.backend_failure = backend_failure
        self.usage = usage


def _clean(path):
    # Never follow a stale entry or recurse into an unrecognised directory.
    if path.is_symlink() or path.resolve() != path.absolute() or not path.is_dir():
        return False
    files = list(path.iterdir())
    if any(not p.is_file() or p.is_symlink() for p in files):
        return False
    for p in files:
        p.unlink()
    path.rmdir()
    return True


def _root(ctx):
    root = ctx.storage.path.resolve() / "exchange"
    root.mkdir(exist_ok=True)
    if root.is_symlink() or root.resolve() != root:
        raise CheckFailed("exchange_path")
    return root


def clean_stale(ctx):
    count = 0
    for path in _root(ctx).iterdir():
        if (
            re.fullmatch("[a-f0-9]{32}", path.name)
            and ctx.clock.now().timestamp() - path.lstat().st_mtime > 86_400
        ):
            count += int(_clean(path))
    ctx.log.info("cli_model.cleaned", count=count)


@contextmanager
def exchange(ctx, *, preserve=None):
    path = _root(ctx) / secrets.token_hex(16)
    path.mkdir(mode=0o700)
    primary = None
    try:
        yield path
    except CheckFailed as exc:
        if preserve is not None and preserve(str(exc)):
            primary = exc
        raise
    finally:
        try:
            if not _clean(path):
                raise CheckFailed("exchange_cleanup")
        except Exception:
            if primary is None:
                raise
            # Keep the original rejection and report the cleanup failure separately.
            primary.cleanup_failed = True


def docker_args(name, folder, runner):
    if any(c in str(folder) for c in (",", '"', "\n", "\r")):
        raise CheckFailed("exchange_path")
    args = [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "-i",
        "--name",
        name,
        "--read-only",
        "--tmpfs",
        "/tmp:rw,mode=1777",
        "--tmpfs",
        "/work:rw,mode=1777",
        "--workdir",
        "/work",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        str(runner.get("pids_limit", 256)),
        "--memory",
        runner.get("memory", "2g"),
        "--cpus",
        str(runner.get("cpus", 2)),
        "--network",
        "bridge",
    ]
    if folder is not None:
        args.extend(["--mount", f"type=bind,src={folder},dst=/exchange,readonly"])
    for volume, target in runner.get("volumes", {}).items():
        args.extend(["--mount", f"type=volume,src={volume},dst={target}"])
    if folder is None:
        for directory in RESIDENT_TMPFS:
            size = 256 if directory == RESIDENT_TMPFS[0] else 64
            args.extend(["--tmpfs", f"{directory}:rw,mode=1777,size={size}m"])
    return args


def verify_mounts(mounts, folder, runner, *, sessions=False):
    tmpfs = {"/tmp", "/work"}
    if folder is None:
        tmpfs.update(RESIDENT_TMPFS)
    expected = {v: k for k, v in runner.get("volumes", {}).items()}
    seen = set()
    for mount in mounts:
        target = mount.get("Destination")
        if target in seen:
            raise CheckFailed("unexpected_mount")
        seen.add(target)
        if target == "/exchange":
            if folder is None:
                raise CheckFailed("unexpected_mount")
            source = mount.get("Source", "")
            allowed = {str(folder)}
            if os.name == "nt":
                # Docker Desktop reports Linux paths for the Windows bind source.
                drive = folder.drive[:1].lower()
                allowed.update(
                    prefix + drive + folder.as_posix()[2:]
                    for prefix in ("/run/desktop/mnt/host/", "/host_mnt/", "/mnt/")
                )
            if mount.get("Type") != "bind" or mount.get("RW") is not False or source not in allowed:
                raise CheckFailed("unexpected_mount")
        elif target in expected:
            if mount.get("Type") != "volume" or mount.get("Name") != expected[target]:
                raise CheckFailed("unexpected_mount")
        elif target not in tmpfs or mount.get("Type") != "tmpfs":
            raise CheckFailed("unexpected_mount")
    if not set(expected) <= seen or (folder is not None and "/exchange" not in seen):
        raise CheckFailed("missing_mount")
    if sessions and not set(RESIDENT_TMPFS) <= seen:
        raise CheckFailed("missing_mount")


async def command(ctx, args, seconds=10, data=None):
    return await ctx.subprocess.run(args, timeout_s=seconds, input=data, inherit_env=False)


def checked(result):
    if result.returncode or result.truncated:
        raise CheckFailed("command_failed")
    return result.stdout.decode("utf8")


async def image_id(ctx, runner):
    result = await command(
        ctx, ["docker", "image", "inspect", "--format", "{{.Id}}", runner["image"]]
    )
    value = checked(result).strip()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", value):
        raise CheckFailed("image_unavailable")
    return value


async def _inspect(ctx, name, job, folder, runner, started, *, sessions=False):
    # Inspect the actual container while it is alive. Never request Config.Env.
    limit = ctx.clock.monotonic() + 15
    while not job.done() and ctx.clock.monotonic() < limit:
        reply = await command(
            ctx,
            [
                "docker",
                "container",
                "inspect",
                "--format",
                "{{json .Mounts}}\n{{.State.StartedAt}}"
                + ("\n{{json .HostConfig.Tmpfs}}" if sessions else ""),
                name,
            ],
            seconds=5,
        )
        if not reply.returncode:
            data, at, *extra = checked(reply).strip().splitlines()
            if not at.startswith("0001-"):
                mounts = json.loads(data)
                if sessions:
                    # Docker may list --tmpfs only in HostConfig.
                    targets = {m["Destination"] for m in mounts if m.get("Type") == "tmpfs"}
                    for path in (json.loads(extra[0]) if extra else {}) or {}:
                        if path not in targets:
                            mounts.append(dict(Type="tmpfs", Destination=path))
                verify_mounts(mounts, folder, runner, sessions=sessions)
                # Docker uses RFC3339 with up to nine fractional digits.
                at = re.sub(r"(\.\d{6})\d+", r"\1", at).replace("Z", "+00:00")
                ms = round((datetime.fromisoformat(at) - started).total_seconds() * 1000)
                if ms < 0:
                    raise CheckFailed("clock_skew")
                return ms
        await ctx.clock.sleep(0.1)
    raise CheckFailed("container_not_observed")


async def launch(
    ctx, runner, folder, args, *, data=None, seconds=30, image=None, observe=False, probe=False
):
    kind = runner["kind"]
    if kind != "docker":
        prefix = list(runner["prefix"]) if kind == "wrapper" else []
        return await command(ctx, [*prefix, *args], seconds, data), None
    name = "clytie-cli-" + secrets.token_hex(16)
    options = docker_args(name, folder, runner)
    if probe:
        options.extend(["--entrypoint", "/bin/sleep"])
    started = ctx.clock.now()
    job = asyncio.create_task(
        command(ctx, [*options, image or runner["image"], *args], seconds, data)
    )
    finished = False
    try:
        startup = (
            await _inspect(ctx, name, job, folder, runner, started) if observe or probe else None
        )
        if probe:
            return None, startup
        result = await job
        finished = True
        return result, startup
    finally:
        if not finished:
            if not job.done():
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            await kill_container(ctx, name)


async def kill_container(ctx, name):
    killed = await command(ctx, ["docker", "kill", name])
    if killed.returncode:
        # --rm can win the race. Require positive confirmation of absence.
        remaining = await command(
            ctx,
            ["docker", "ps", "-a", "--filter", "name=^/" + name + "$", "--format", "{{.Names}}"],
        )
        if checked(remaining).strip():
            raise CheckFailed("container_cleanup")
