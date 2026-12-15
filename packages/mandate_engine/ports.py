from threading import RLock
from typing import Protocol
from uuid import UUID

from packages.domain.mandates import Event, Key, Mandate, MandateState, Values


class Repository(Protocol):
    def commit(self) -> None: ...
    def occupied(self, key: Key) -> bool: ...


class Store(Repository, Protocol):
    lock: RLock
    mandates: dict[UUID, Mandate]
    owners: dict[Key, tuple[UUID, UUID]]
    generations: dict[Key, int]
    busy: set[Key]
    events: list[Event]


class MemoryStore:
    def commit(self):
        pass

    def occupied(self, key):
        return key in self.owners

    def __init__(self):
        self.lock = RLock()
        self.mandates = {}
        self.owners = {}
        self.generations = {}
        self.busy = set()
        self.events = []


class Runtime(Protocol):
    def prepare(self, version_id: UUID, parameters: Values, initial: Values) -> MandateState: ...
    def transfer(self, prepared: MandateState, previous: MandateState) -> MandateState: ...
    def activate(
        self, version_id: UUID, parameters: Values, snapshot: MandateState
    ) -> MandateState: ...
    def stop(self, version_id: UUID) -> bool: ...
