import asyncio
from collections.abc import Awaitable, Callable

_inflight: dict[object, asyncio.Future] = {}


async def single_flight(key: object, make: Callable[[], Awaitable]):
    """Run make() once per key at a time: callers that arrive while it runs get the same
    result. Two tabs (or React's double effects in dev) opening one game cost one round
    of Steam calls, not two."""
    task = _inflight.get(key)
    if task is None:
        task = asyncio.ensure_future(make())
        _inflight[key] = task
        task.add_done_callback(_forget(key))
    # shield: a caller that goes away does not cancel the work the others wait for.
    return await asyncio.shield(task)


def _forget(key: object):
    def done(task: asyncio.Future) -> None:
        _inflight.pop(key, None)
        if not task.cancelled():
            task.exception()  # mark as retrieved even if every caller went away

    return done
