"""Best-effort local queue wake-ups. SQLite remains the only source of work."""

import fcntl
import logging
import socket
import stat
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path


def _socket_path(db_path: Path, queue: str) -> Path:
    db = db_path.resolve()
    return db.with_name(f"{db.name}.{queue}.sock")


def notify_queue(db_path: Path, queue: str) -> None:
    """Send only after commit. A stopped worker or full buffer cannot block capture."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            sender.setblocking(False)
            sender.sendto(b"1", str(_socket_path(db_path, queue)))
    except OSError:
        pass  # Startup, retry dates and lost wakes are handled by polling.


@contextmanager
def listen_for_queue(db_path: Path, queue: str):
    path = _socket_path(db_path, queue)
    with ExitStack() as stack:
        listener = None
        try:
            # Hold the lock until the socket is removed. A second worker must
            # not remove the first one's socket or a stale non-socket file.
            lock = stack.enter_context(path.with_suffix(".wake.lock").open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISSOCK(mode):
                    raise OSError(f"Not a socket: {path}")
                path.unlink()
            candidate = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
            candidate.bind(str(path))
            stack.callback(path.unlink, missing_ok=True)
            listener = candidate
        except OSError as error:
            logging.warning("%s queue wake-up unavailable; using polling: %s", queue, error)

        def wait(seconds: float) -> None:
            delay = max(seconds, 0.1)
            if listener is None:
                time.sleep(delay)
                return
            try:
                listener.settimeout(delay)
                listener.recv(1)
            except TimeoutError:
                pass

        yield wait
