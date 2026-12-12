"""One deadline-bound background request with content-free usage accounting."""

import asyncio
from datetime import timedelta
from uuid import uuid4

from clytie.backup.coordination import run_sync
from clytie.sdk import CancelToken
from clytie.sdk.types import Budget, ModelRequest


async def generate(agent, messages, *, purpose, image_sizes=()):
    seconds = agent.config.get("agent", {}).get("model_call_seconds", 120)
    deadline = agent.clock.now() + timedelta(seconds=seconds)
    request = ModelRequest(
        messages=messages,
        tools=[],
        trace_id=uuid4().hex,
        budget=Budget(deadline=deadline, max_tool_rounds=0),
    )
    token = CancelToken()

    async def call():
        started = agent.clock.monotonic()
        from .routing import Call

        route = Call()
        turn = await agent.model_call("generate", request, token, route=route)
        duration = round(1000 * (agent.clock.monotonic() - started))
        timing = "late" if token.cancelled else "on_time"

        def record():
            with agent.ledger.transaction():
                agent.ledger.audit(
                    "model.usage",
                    **route.fields(),
                    trace_id=request.trace_id,
                    purpose=purpose,
                    duration_ms=duration,
                    plugin=route.plugin,
                    **turn.usage.model_dump(),
                    image_count=len(image_sizes),
                    image_bytes=sum(image_sizes),
                    finish=turn.finish,
                    timing=timing,
                )

        await run_sync(agent.ledger, record)
        return turn

    task = agent.track(call())
    timer = asyncio.create_task(agent.clock.sleep_until(deadline))
    try:
        done, _ = await asyncio.wait((task, timer), return_when=asyncio.FIRST_COMPLETED)
        if task not in done:
            token.cancel("deadline")
            raise TimeoutError
        return task.result()
    finally:
        timer.cancel()
        if not task.done():
            token.cancel("cancelled")
            task.cancel()
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        await asyncio.gather(timer, return_exceptions=True)
