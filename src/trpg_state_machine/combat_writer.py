"""Fence active combat writes with the Store's transaction and a local OS lock."""

import sqlite3
from dataclasses import dataclass, field

from .combat import process_id
from .errors import StateMachineError
from .session_file_lock import SessionFileLock


@dataclass(slots=True)
class _CombatLease:
    """Retain membership and confirmed adoption alongside the OS resource."""

    lock: SessionFileLock
    stores: set = field(default_factory=set)
    adopted: bool = False


class CombatWriter:
    """Keep one process eligible to write an active Encounter until close or recovery."""

    def __init__(self, store):
        """Share file-lock references across the existing same-database commit gate."""
        self.store = store
        self._owners = store._coordinator.combat_writers
        self._sessions = set()

    def encounter(self, sid):
        """Read just the authoritative combat identity and active-state marker."""
        return self.store.connection.execute(
            "SELECT combat_id,scene_id,process_id,end_condition_id,"
            "json_extract(state_json,'$.ended') AS ended "
            "FROM combats WHERE session_id=?",
            (sid,),
        ).fetchone()

    def held(self, sid):
        """Report whether this process still has a registered writer for this Session."""
        return sid in self._owners

    def adopted(self, sid):
        """Require a confirmed durable ownership update before normal writes."""
        lease = self._owners.get(sid)
        return lease is not None and lease.adopted

    def claim(self, sid):
        """Acquire or join the lease before adopting a combat in this write scope."""
        self.store.require_write()
        scope = self.store._scope
        if sid not in self._owners:
            database = self.store.connection.execute("PRAGMA database_list").fetchone()[2]
            lock = SessionFileLock(
                database,
                sid,
                "combat",
                "combat_writer_owned",
                "An active combat writer still holds this Session",
            )
            self._owners[sid] = _CombatLease(lock)
        if sid not in self._sessions:
            self._owners[sid].stores.add(self)
            self._sessions.add(sid)
            scope.combat_claims.add(sid)
        scope.combat_admitted.add(sid)

    def guard(self, sid):
        """Require a resumed, live ownership record before this authorized write."""
        scope = self.store._scope
        if scope is None or not scope.write or sid in scope.combat_admitted:
            return
        encounter = self.encounter(sid)
        if encounter is not None and encounter["ended"] != 1:
            if encounter["process_id"] != process_id() or not self.adopted(sid):
                raise StateMachineError("combat_unrestorable", "Resume this combat before writing")
            self.claim(sid)
        else:
            scope.combat_admitted.add(sid)

    def finish_scope(self, scope, *, committed, uncertain):
        """Roll back new lease references or release a completed Encounter's writers."""
        if not committed:
            if not uncertain:
                for sid in scope.combat_claims:
                    self._release(sid)
            return
        for sid in scope.combat_admitted & self._sessions:
            lease = self._owners[sid]
            try:
                ended = self.store._conn.execute(
                    "SELECT json_extract(state_json,'$.ended') FROM combats WHERE session_id=?",
                    (sid,),
                ).fetchone()
            except sqlite3.Error:
                # A postcommit liveness check cannot undo success. Keep the
                # lease and require reconciliation before admitting more writes.
                lease.adopted = False
                continue
            if ended is None or ended[0] == 1:
                self._owners.pop(sid)
                for owner in lease.stores:
                    owner._sessions.remove(sid)
                lease.lock.close()
            else:
                lease.adopted = True

    def _release(self, sid):
        """Drop this Store's reference and release the OS lock after its last writer."""
        self._sessions.remove(sid)
        lease = self._owners[sid]
        lease.stores.remove(self)
        if not lease.stores:
            self._owners.pop(sid)
            lease.lock.close()

    def close(self):
        """Release the Store's leases after its SQLite connection has stopped writing."""
        with self.store._coordinator.lock:
            for sid in tuple(self._sessions):
                self._release(sid)
