"""A new wakeup (including a reconnect) cannot shorten a failed read's delay."""
import math
import random
import time


class ReconciliationCooldown:
    def __init__(self):
        self.until = 0

    def fail(self, interval_ms):
        # Only positive jitter: preserve at least the configured poll interval.
        delay = interval_ms + random.randint(1, max(1, interval_ms // 4))
        self.until = time.monotonic() + delay / 1000
        return delay

    def remaining_ms(self):
        return max(0, math.ceil((self.until - time.monotonic()) * 1000))
