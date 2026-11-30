"""Cuts the whole pytest process off from the network, at the socket level.

Why: Steam blocks IPs that send bursts, and one test that builds its own HTTP client would
send real requests from the developer's IP. The HTTP-level fakes (the `no_network` and
`mock_http` fixtures of each service) only cover the service's own client; this guard covers
every other way out: a new httpx client, urllib, requests, a bare socket.

What is blocked (everything, loopback included, unless install(allow_loopback=True)):
  * connect / connect_ex of TCP and UDP sockets, sendto / sendmsg to an address;
  * name resolution: getaddrinfo, gethostbyname(_ex), gethostbyaddr, getnameinfo,
    so not even a DNS query for the host name leaves the machine.
Unix-domain sockets (including socketpair, which asyncio uses internally) are allowed.

The error, NetworkBlockedError, is a RuntimeError and deliberately NOT an OSError: httpx and
asyncio turn OSErrors into ConnectError, which the services catch and answer with cached data
or 503, so a test could pass with the block hidden behind it. Even so, every attempt is
recorded and the autouse fixture `no_sockets` fails the test afterwards if one happened, so a
broad `except Exception` cannot hide it either.

Not covered (would need a network namespace, see the README of the tests): code that calls the
C module `_socket` directly, ctypes, and subprocesses such as curl.

Use in a service (3 lines in tests/conftest.py, `pythonpath = . ../testkit` in pytest.ini):

    import network_guard
    from network_guard import no_sockets  # noqa: F401  (autouse fixture)
    network_guard.install()
"""

from __future__ import annotations

import ipaddress
import socket

import pytest

HINT = (
    "Tests must stay offline: Steam blocks IPs that send bursts. Mock the HTTP layer with the "
    "mock_http fixture, or patch the function that fetches the data, instead of reaching the network."
)


class NetworkBlockedError(RuntimeError):
    """A test tried to reach the network."""


_originals: dict[str, object] = {}
_allow_loopback = False
_attempts: list[str] = []

_RESOLVERS = ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "getnameinfo")


def _is_loopback(host) -> bool:
    if not isinstance(host, str):
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def _refuse(action: str, target: str):
    message = f"test tried to {action} {target}. {HINT}"
    _attempts.append(message)
    raise NetworkBlockedError(message)


def _describe(address) -> str:
    if isinstance(address, tuple) and address:
        host = address[0]
        port = address[1] if len(address) > 1 else "?"
        return f"{host}:{port}"
    return repr(address)


def _guard_address(sock: socket.socket, address, action: str) -> None:
    if sock.family == socket.AF_UNIX:
        return
    host = address[0] if isinstance(address, tuple) and address else address
    if _allow_loopback and _is_loopback(host):
        return
    _refuse(action, _describe(address))


def _wrap_connect(name: str):
    original = _originals[name]

    def guarded(self, address, *args):
        _guard_address(self, address, "connect to")
        return original(self, address, *args)

    guarded.__name__ = name
    return guarded


def _wrap_sendto():
    original = _originals["sendto"]

    def guarded(self, data, *args):
        # sendto(data, address) or sendto(data, flags, address)
        _guard_address(self, args[-1], "send a datagram to")
        return original(self, data, *args)

    return guarded


def _wrap_sendmsg():
    original = _originals["sendmsg"]

    def guarded(self, buffers, ancdata=(), flags=0, address=None):
        if address is not None:
            _guard_address(self, address, "send a datagram to")
        return original(self, buffers, ancdata, flags, address)

    return guarded


def _wrap_resolver(name: str):
    original = _originals[name]

    def guarded(host=None, *args, **kwargs):
        # No host: nothing external is looked up (binding to the wildcard / loopback).
        name_ = host[0] if isinstance(host, tuple) else host  # getnameinfo((host, port), flags)
        if name_ is not None and not (_allow_loopback and _is_loopback(name_)):
            _refuse("resolve the host name", repr(name_))
        return original(host, *args, **kwargs)

    guarded.__name__ = name
    return guarded


def install(allow_loopback: bool = False) -> None:
    """Block the network for the rest of the process. Safe to call again (changes the policy)."""
    global _allow_loopback
    _allow_loopback = allow_loopback
    if _originals:
        return
    for name in ("connect", "connect_ex", "sendto", "sendmsg"):
        _originals[name] = getattr(socket.socket, name)
    for name in _RESOLVERS:
        _originals[name] = getattr(socket, name)
    socket.socket.connect = _wrap_connect("connect")
    socket.socket.connect_ex = _wrap_connect("connect_ex")
    socket.socket.sendto = _wrap_sendto()
    socket.socket.sendmsg = _wrap_sendmsg()
    for name in _RESOLVERS:
        setattr(socket, name, _wrap_resolver(name))


def attempts() -> list[str]:
    """Blocked attempts since the current test started."""
    return list(_attempts)


def acknowledge() -> None:
    """Forget the recorded attempts: for tests that provoke the guard on purpose."""
    _attempts.clear()


def assert_clean() -> None:
    if _attempts:
        found = "\n  - ".join(_attempts)
        acknowledge()
        raise AssertionError(
            "the test tried to reach the network (blocked, but the error may have been swallowed):\n  - " + found
        )


@pytest.fixture(autouse=True)
def no_sockets():
    """Fails the test if it hit the socket guard, even when the error was caught."""
    acknowledge()
    yield
    assert_clean()
