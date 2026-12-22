"""Shared loop for the background workers: runs a step repeatedly and stops cleanly on SIGTERM/SIGINT."""
import logging
import signal
import threading
from collections.abc import Callable

log = logging.getLogger(__name__)


def run_forever(name: str, step: Callable[[], int], idle_seconds: float) -> None:
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    log.info("%s started", name)
    while not stop.is_set():
        try:
            did_work = step()
        except Exception:
            log.exception("%s step failed; retrying after a pause", name)
            did_work = 0
        if not did_work:
            stop.wait(idle_seconds)
    log.info("%s stopped", name)
