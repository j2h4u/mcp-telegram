"""Track in-flight peer writes against delivered updates."""

import threading
from collections.abc import Iterator
from contextlib import contextmanager


class PeerIntakeFence:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.scope_generation = 0
        self._peers: dict[int, tuple[int, int]] = {}
        self._delivered: dict[int, int] = {}

    @contextmanager
    def track(self, entity_id: int) -> Iterator[tuple[int, int]]:
        with self.lock:
            count, generation = self._peers.get(entity_id, (0, 0))
            self._peers[entity_id] = (count + 1, generation)
            if count == 0:
                self._delivered[entity_id] = 0
            marker = (self.scope_generation, generation)
        try:
            yield marker
        finally:
            with self.lock:
                count, generation = self._peers[entity_id]
                if count == 1:
                    del self._peers[entity_id]
                    del self._delivered[entity_id]
                else:
                    self._peers[entity_id] = (count - 1, generation)

    def is_current(self, entity_id: int, marker: tuple[int, int]) -> bool:
        with self.lock:
            current = self._peers.get(entity_id)
            return current is not None and marker == (self.scope_generation, current[1])

    def invalidate(self, entity_id: int) -> None:
        with self.lock:
            current = self._peers.get(entity_id)
            if current is not None:
                self._peers[entity_id] = (current[0], current[1] + 1)

    def intake_marker(self, entity_id: int) -> tuple[int, int] | None:
        with self.lock:
            delivered = self._delivered.get(entity_id)
            return None if delivered is None else (self.scope_generation, delivered)

    def current_marker(self, entity_id: int) -> tuple[int, int] | None:
        with self.lock:
            current = self._peers.get(entity_id)
            return None if current is None else (self.scope_generation, current[1])

    def capture_peers(self, updates: list[object]) -> None:
        """Apply updates while the caller holds the fence lock."""
        for update in updates:
            if type(update).__name__ not in {"UpdateUser", "UpdateUserName", "UpdateUserPhone"}:
                continue
            entity_id = getattr(update, "user_id", None)
            if type(entity_id) is int and entity_id in self._peers:
                count, generation = self._peers[entity_id]
                self._peers[entity_id] = (count, generation + 1)
                self._delivered[entity_id] += 1
