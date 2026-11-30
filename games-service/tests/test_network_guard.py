"""The socket-level network guard (testkit/network_guard.py) is active and says what to do.

Only addresses that can never answer are used: 192.0.2.1 is TEST-NET-1 (RFC 5737), and
*.invalid never resolves (RFC 6761). If the guard failed, nothing would reach any real host.
"""

import socket
import urllib.request

import httpx
import network_guard
import pytest
from network_guard import NetworkBlockedError

TEST_NET = "192.0.2.1"
NO_SUCH_HOST = "steam.invalid"


@pytest.fixture(autouse=True)
def forgive_provoked_attempts():
    """These tests block on purpose; the autouse no_sockets must not fail them for it."""
    yield
    network_guard.acknowledge()


def test_bare_socket_connect_is_blocked():
    with pytest.raises(NetworkBlockedError, match=r"connect to 192\.0\.2\.1:80"), socket.socket() as sock:
        sock.connect((TEST_NET, 80))


def test_connect_ex_and_datagrams_are_blocked():
    with socket.socket() as sock, pytest.raises(NetworkBlockedError):
        sock.connect_ex((TEST_NET, 80))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        with pytest.raises(NetworkBlockedError):
            sock.sendto(b"x", (TEST_NET, 53))
        with pytest.raises(NetworkBlockedError):
            sock.sendto(b"x", 0, (TEST_NET, 53))


def test_create_connection_by_name_and_by_address_is_blocked():
    with pytest.raises(NetworkBlockedError, match="steam.invalid"):
        socket.create_connection((NO_SUCH_HOST, 443), timeout=1)
    with pytest.raises(NetworkBlockedError, match=r"192\.0\.2\.1"):
        socket.create_connection((TEST_NET, 443), timeout=1)


@pytest.mark.parametrize(
    "resolve",
    [
        lambda: socket.getaddrinfo(NO_SUCH_HOST, 443),
        lambda: socket.gethostbyname(NO_SUCH_HOST),
        lambda: socket.gethostbyname_ex(NO_SUCH_HOST),
        lambda: socket.gethostbyaddr(TEST_NET),
        lambda: socket.getnameinfo((TEST_NET, 80), 0),
    ],
)
def test_name_resolution_is_blocked(resolve):
    with pytest.raises(NetworkBlockedError, match="resolve the host name"):
        resolve()


def test_loopback_is_blocked_too():
    with pytest.raises(NetworkBlockedError, match=r"127\.0\.0\.1:9"), socket.socket() as sock:
        sock.connect(("127.0.0.1", 9))
    with pytest.raises(NetworkBlockedError), socket.socket(socket.AF_INET6) as sock:
        sock.connect(("::1", 9, 0, 0))
    with pytest.raises(NetworkBlockedError):
        socket.getaddrinfo("localhost", 80)


def test_unix_sockets_still_work():
    a, b = socket.socketpair()
    with a, b:
        a.sendall(b"ping")
        assert b.recv(4) == b"ping"


def test_new_httpx_clients_are_blocked_not_a_connect_error():
    # A fresh client bypasses the services' mocked _http: only the socket guard stops it.
    for url in (f"http://{NO_SUCH_HOST}/", f"http://{TEST_NET}/"):
        with pytest.raises(NetworkBlockedError), httpx.Client(timeout=1) as client:
            client.get(url)


def test_new_async_httpx_client_is_blocked():
    import asyncio

    async def fetch(url):
        async with httpx.AsyncClient(timeout=1) as client:
            await client.get(url)

    with pytest.raises(NetworkBlockedError):
        asyncio.run(fetch(f"http://{NO_SUCH_HOST}/"))
    # By address anyio tries the connection inside an exception group.
    with pytest.RaisesGroup(NetworkBlockedError, flatten_subgroups=True):
        asyncio.run(fetch(f"http://{TEST_NET}/"))


def test_urllib_is_blocked():
    for url in (f"http://{NO_SUCH_HOST}/", f"http://{TEST_NET}/"):
        with pytest.raises(NetworkBlockedError):
            urllib.request.urlopen(url, timeout=1)  # noqa: S310


def test_the_error_says_what_to_do_instead():
    with pytest.raises(NetworkBlockedError) as error, socket.socket() as sock:
        sock.connect((TEST_NET, 80))
    assert "mock_http" in str(error.value)
    assert "offline" in str(error.value)


def test_a_swallowed_block_still_fails_the_test():
    try:
        socket.create_connection((NO_SUCH_HOST, 80), timeout=1)
    except Exception:  # what a service's broad error handling would do
        pass
    assert len(network_guard.attempts()) == 1
    with pytest.raises(AssertionError, match="tried to reach the network"):
        network_guard.assert_clean()
    assert network_guard.attempts() == []
