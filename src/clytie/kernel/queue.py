"""同会话串行、伴侣并发上限、主人优先和等待提升。"""

import asyncio

from .events import background


def _has_priority(clock, actor, submitted):
    return (actor is not None and actor.role == "owner") or clock.monotonic() - submitted > 60


class ConversationQueue:
    def __init__(self, clock, *, maximum=3):
        self.clock, self.maximum = clock, maximum
        self.pending, self.running = [], {}
        self.sequence = 0
        self.workers = set()

    def submit(self, conversation_id, actor, operation, *, reserved=False):
        future = asyncio.get_running_loop().create_future()
        self.sequence += 1
        item = (
            self.sequence,
            self.clock.monotonic(),
            conversation_id,
            actor,
            operation,
            future,
            reserved,
        )
        self.pending.append(item)
        self._pump()
        return future

    def _pump(self):
        self.pending.sort(
            key=lambda item: (not _has_priority(self.clock, item[3], item[1]), item[0])
        )
        # A proactive submission reserves an idle conversation before it queues.
        # Later replies cannot overtake it while other conversations occupy all workers.
        reservations = {
            cid: seq
            for seq, _, cid, _, _, future, reserved in self.pending
            if reserved and not future.cancelled()
        }
        for item in tuple(self.pending):
            if len(self.running) >= self.maximum:
                break
            cid, future = item[2], item[5]
            if future.cancelled():
                self.pending.remove(item)
                continue
            if cid in self.running or (cid in reservations and item[0] > reservations[cid]):
                continue
            self.pending.remove(item)
            self.running[cid] = future
            worker = background(self._run(item))
            self.workers.add(worker)
            worker.add_done_callback(self.workers.discard)

    def release(self, cid, future):
        if future is not None and self.running.get(cid) is future:
            del self.running[cid]
            self._pump()

    async def _run(self, item):
        _, _, cid, _, operation, future, _ = item
        try:
            result = await operation()
        except asyncio.CancelledError:
            future.cancel()
        except Exception as exc:
            if not future.done():
                future.set_exception(exc)
        else:
            if not future.done():
                future.set_result(result)
        finally:
            self.release(cid, future)

    async def drain(self):
        while self.workers:
            await asyncio.gather(*tuple(self.workers))


class TaskSlots:
    """接单后按优先级分配名额，直到交付完成。"""

    def __init__(self, clock, maximum):
        self.clock, self.maximum = clock, maximum
        self.pending = {}
        self.running = set()
        self.stopping = False

    def request(self, trace, actor, *, stamp=None):
        grant = asyncio.get_running_loop().create_future()
        if self.stopping:
            grant.set_result(None)
        else:
            self.pending[trace] = (actor, self.clock.monotonic(), grant, stamp)
            self._pump()
        return grant

    def _pump(self):
        while self.pending and len(self.running) < self.maximum:
            # dict insertion order breaks ties among equally ranked requests.
            trace = next(
                (
                    key
                    for key, (actor, submitted, _, _) in self.pending.items()
                    if _has_priority(self.clock, actor, submitted)
                ),
                next(iter(self.pending)),
            )
            _, submitted, grant, stamp = self.pending.pop(trace)
            at = stamp() if stamp is not None else self.clock.now()
            self.running.add(trace)
            grant.set_result((at, self.clock.monotonic() - submitted))

    def cancel_wait(self, trace):
        item = self.pending.pop(trace, None)
        if item is not None:
            item[2].set_result(None)

    def stop_waiters(self):
        self.stopping = True
        for trace in tuple(self.pending):
            self.cancel_wait(trace)

    def release(self, trace):
        self.cancel_wait(trace)
        self.running.discard(trace)
        self._pump()
