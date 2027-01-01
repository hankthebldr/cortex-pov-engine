"""One ``asyncio.Lock`` per key, kept only while somebody holds or waits on it."""
from __future__ import annotations

import asyncio
import contextlib
from typing import Any, AsyncIterator

_LOCKS: dict[tuple, list] = {}


@contextlib.asynccontextmanager
async def keyed_lock(*key: Any) -> AsyncIterator[None]:
    """Hold the lock for ``key``. Keyed by the running loop too, so a lock never
    outlives the loop it was made on."""
    full = (id(asyncio.get_running_loop()), *key)
    entry = _LOCKS.setdefault(full, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] == 0 and _LOCKS.get(full) is entry:
            del _LOCKS[full]
