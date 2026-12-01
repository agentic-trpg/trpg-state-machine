"""Process-scoped local file locks for Session dispatchers and combat writers."""

import hashlib
import os
from contextlib import ExitStack
from pathlib import Path

from .errors import StateMachineError


class SessionFileLock:
    """Hold an exclusive OS lock that is released on close or process exit."""

    @staticmethod
    def path(database, sid, namespace):
        """Build a sidecar path for one database, Session and owner namespace."""
        key = hashlib.sha256(sid.encode()).hexdigest()[:32]
        database = Path(database).resolve()
        return database.with_name(database.name + f".{namespace}-{key}.lock")

    def __init__(self, database, sid, namespace, error_code, error_message):
        """Acquire the local lock without waiting for another owner."""
        self.resources = ExitStack()
        try:
            file = self.resources.enter_context(self.path(database, sid, namespace).open("a+b"))
            if os.name == "nt":
                import msvcrt

                file.seek(0, os.SEEK_END)
                if file.tell() == 0:
                    file.write(b"\0")
                    file.flush()
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.resources.close()
            raise StateMachineError(error_code, error_message) from exc

    def close(self):
        """Release this owner without deleting the shared lock path."""
        self.resources.close()
