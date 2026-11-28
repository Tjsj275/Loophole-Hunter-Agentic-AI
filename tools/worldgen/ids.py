"""Random, non-chronological IDs (WORLD_SPEC §1.1).

Real systems often hand out sequential IDs, which would let the agent infer when a record
was created, or spot a block of seeded incidents. The spec forbids that: IDs are unique
but drawn in a seeded random order, and a few fixed IDs (RF-882, ORD-3091, ...) are
reserved so nothing else can take them.
"""

import random


class IdPool:
    """Hands out IDs like 'RF-517' from a numeric range, in a seeded random order."""

    def __init__(
        self, prefix: str, first: int, last: int, rng: random.Random, reserved: tuple[str, ...] = ()
    ):
        self.prefix = prefix
        self.reserved = set(reserved)
        for fixed in self.reserved:
            number = fixed.removeprefix(prefix)
            if not fixed.startswith(prefix) or not number.isdigit() or not first <= int(number) <= last:
                raise ValueError(f"reserved id {fixed} is outside {prefix}{first}..{prefix}{last}")
        numbers = [n for n in range(first, last + 1) if f"{prefix}{n}" not in self.reserved]
        rng.shuffle(numbers)
        self._free = numbers
        self._queued: list[str] = []

    def queue(self, fixed_id: str) -> None:
        """Make the next call return this reserved ID (used for RF-882, ORD-3091, ...)."""
        if fixed_id not in self.reserved:
            raise ValueError(f"{fixed_id} was not reserved in this pool")
        self._queued.append(fixed_id)

    def __call__(self) -> str:
        if self._queued:
            return self._queued.pop(0)
        if not self._free:
            raise RuntimeError(f"{self.prefix} id pool is exhausted")
        return f"{self.prefix}{self._free.pop()}"
