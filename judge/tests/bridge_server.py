"""Loopback listener shared by bridge protocol and live judge tests."""

from contextlib import contextmanager
from functools import partial
from threading import Thread

from judge.bridge.server import ThreadingTCPListener


@contextmanager
def bridge_listener(handler, judges):
    with ThreadingTCPListener(
        ("127.0.0.1", 0), partial(handler, judges=judges)
    ) as listener:
        thread = Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield listener.server_address
        finally:
            listener.shutdown()
            thread.join()
