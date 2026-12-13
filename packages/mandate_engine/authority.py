from uuid import UUID

from packages.domain.mandates import Status
from packages.domain.trading import Context
from packages.mandate_engine.ports import Store


class EngineAuthority:
    """Use the ownership commit lock. A finished version cannot start again."""

    def __init__(self, store: Store):
        self.store = store
        self.lock = store.lock

    def _find(self, mandate_id):
        try:
            return self.store.mandates.get(UUID(mandate_id))
        except ValueError:
            return None

    def current(self, mandate_id: str):
        with self.lock:
            m = self._find(mandate_id)
            if not m or not m.active_version_id or m.key in self.store.busy:
                return None
            v = m.find(m.active_version_id)
            if v.status != Status.RUNNING or self.store.owners.get(m.key) != (m.id, v.id):
                return None
            return Context(
                broker_id=m.broker_id,
                account_id=m.account_id,
                instrument_id=m.instrument_id,
                mandate_id=str(m.id),
                version_id=str(v.id),
                generation=self.store.generations[m.key],
            )

    def may_cancel(self, mandate_id: str):
        with self.lock:
            m = self._find(mandate_id)
            return bool(
                m
                and (
                    not m.active_version_id
                    or m.find(m.active_version_id).status == Status.CANCELLING
                )
            )
