import httpx

TIMEOUT_SECONDS = 10


def new_client() -> httpx.AsyncClient:
    """An HTTP client for Steam or for games-service. One per use for the whole process:
    it reuses connections (and TLS sessions) instead of opening one per request. Tests
    replace this factory, so a client nobody mocked cannot reach the network."""
    return httpx.AsyncClient(timeout=TIMEOUT_SECONDS)
