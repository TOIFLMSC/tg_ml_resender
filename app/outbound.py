"""One bot writer budget. Callback answers and getUpdates never wait for an edit."""
import asyncio
import time


class Outbound:
    # Keep a short interactive burst available when dispatching lower-priority work.
    CARD, PUBLICATION, REFILL, REPAIR = range(4)
    RESERVE = (0, 0.5, 1, 2)

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.at = clock()
        self.retry_until = 0
        self.interval = 1.0
        self.credit = 3.0
        self.waiting = [0] * 4
        self.background_at = 0

    def throttle(self, seconds):
        now = self.clock()
        self.retry_until = max(self.retry_until, now + seconds + 1)
        self.credit = 1.0
        self.at = self.retry_until
        self.interval = min(4.0, self.interval * 1.5)

    def delay(self, priority):
        now = self.clock()
        if now < self.retry_until:
            return self.retry_until - now
        self.credit = min(3.0, self.credit + max(0, now - self.at) / self.interval)
        self.at = now
        return max(0.0, (1 + self.RESERVE[priority] - self.credit) * self.interval,
                   self.background_at - now if priority == self.REPAIR else 0,
                   0.05 if any(self.waiting[:priority]) else 0)

    async def acquire(self, priority, *, valid=None):
        self.waiting[priority] += 1
        try:
            while True:
                if valid is not None and not valid():
                    return False
                delay = self.delay(priority)
                if delay <= 0:
                    self.credit -= 1
                    if priority == self.REPAIR:
                        self.background_at = self.clock() + 5
                    self.interval = max(1.0, self.interval * .95)
                    return True
                if priority == self.REPAIR or (
                    priority == self.CARD and self.clock() < self.retry_until
                ):
                    return False
                await asyncio.sleep(min(delay, .5))
        finally:
            self.waiting[priority] -= 1
