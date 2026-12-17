"""Retry with exponential backoff and jitter for transient backend errors."""
from __future__ import annotations

import random
import time
from typing import Callable, Optional

from .errors import TransientError

# Tests replace this to avoid sleeping.
SLEEP: Callable[[float], None] = time.sleep


def with_retries(operation: Callable, attempts: int, label: str,
                 on_retry: Optional[Callable[[int, Exception, float], None]] = None,
                 base_delay: float = 1.0, max_delay: float = 30.0):
    delay = base_delay
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return operation()
        except TransientError as error:
            if attempt >= attempts:
                raise
            wait = min(delay, max_delay) * (0.5 + random.random() / 2)
            if on_retry:
                on_retry(attempt, error, wait)
            SLEEP(wait)
            delay *= 2
    raise AssertionError("unreachable")  # pragma: no cover
