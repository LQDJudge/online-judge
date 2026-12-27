import socket
from unittest.mock import patch

from django.test import SimpleTestCase

from judge.tests.runner import local_network_only


class OfflineRunnerTests(SimpleTestCase):
    def test_blocked_lookup_fails_suite_even_if_a_client_catches_it(self):
        with patch.object(socket, "getaddrinfo") as resolve:
            with self.assertRaisesRegex(AssertionError, "provider.invalid"):
                with local_network_only():
                    with self.assertRaisesRegex(AssertionError, "Mock the request"):
                        socket.create_connection(("provider.invalid", 443))
            resolve.assert_not_called()
            self.assertIs(socket.getaddrinfo, resolve)

    def test_direct_destinations_checked_before_socket_io(self):
        for operation, host, allowed in (
            ("connect", "127.0.0.1", True),
            ("connect_ex", "::1", True),
            ("connect", "localhost", True),
            ("connect", "::ffff:127.0.0.1", True),
            ("connect", "provider.invalid", False),
            ("connect", "192.0.2.1", False),
            ("connect_ex", "2001:db8::1", False),
            ("sendto", "192.0.2.1", False),
        ):
            family = socket.AF_INET6 if ":" in host else socket.AF_INET
            with self.subTest(operation=operation, host=host), socket.socket(
                family
            ) as sock, patch.object(socket.socket, operation) as send:
                args = (b"data",) if operation == "sendto" else ()
                if allowed:
                    with local_network_only():
                        getattr(sock, operation)(*args, (host, 80))
                    send.assert_called_once()
                else:
                    with self.assertRaisesRegex(AssertionError, "External network"):
                        with local_network_only():
                            getattr(sock, operation)(*args, (host, 80))
                    send.assert_not_called()
