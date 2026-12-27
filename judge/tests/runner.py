"""Django tests may use loopback services and Unix sockets, never remote APIs."""

import socket
import traceback
from contextlib import ExitStack, contextmanager
from functools import wraps
from ipaddress import ip_address
from unittest.mock import patch

from django.test.runner import DiscoverRunner


def _is_loopback(host):
    if isinstance(host, bytes):
        host = host.decode("ascii")
    if host.lower() == "localhost":
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return (getattr(address, "ipv4_mapped", None) or address).is_loopback


@contextmanager
def local_network_only():
    """Block before DNS or connection, even when a client swallows the error."""
    first_violation = None

    def check(host):
        nonlocal first_violation
        if not _is_loopback(host):
            message = f"External network access to {host!r} in tests. Mock the request."
            if first_violation is None:
                first_violation = (
                    message + "\n" + "".join(traceback.format_stack(limit=18))
                )
            raise AssertionError(message)

    def guard_lookup(lookup):
        @wraps(lookup)
        def guarded(host, *args, **kwargs):
            if host is not None:
                check(host)
            return lookup(host, *args, **kwargs)

        return guarded

    def guard_socket(operation):
        @wraps(operation)
        def guarded(sock, *args):
            # connect[_ex](address) and sendto(data, [flags,] address).
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                check(args[-1][0])
            return operation(sock, *args)

        return guarded

    with ExitStack() as stack:
        for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex"):
            stack.enter_context(
                patch.object(socket, name, guard_lookup(getattr(socket, name)))
            )
        for name in ("connect", "connect_ex", "sendto"):
            stack.enter_context(
                patch.object(
                    socket.socket, name, guard_socket(getattr(socket.socket, name))
                )
            )
        yield

    if first_violation is not None:
        raise AssertionError(first_violation)


class OfflineTestRunner(DiscoverRunner):
    def run_tests(self, *args, **kwargs):
        with local_network_only():
            return super().run_tests(*args, **kwargs)
