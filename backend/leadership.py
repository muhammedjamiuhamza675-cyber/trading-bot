from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator


@contextlib.asynccontextmanager
async def execution_leadership() -> AsyncIterator[bool]:
    """Railway runs this bot as the single execution leader."""
    yield True
