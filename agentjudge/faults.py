import random


class InjectedFailure(Exception):
    pass


class FaultInjector:
    def __init__(self, rate, seed=1):
        if not 0 <= rate <= 1:
            raise ValueError(f"failure rate must be between 0 and 1, got {rate}")
        self.rate = rate
        self.seed = seed

    def should_fail(self, task_id, key, attempt):
        # seeded per attempt so thread order doesn't change which calls fail
        return random.Random(f"{self.seed}:{task_id}:{key}:{attempt}").random() < self.rate
