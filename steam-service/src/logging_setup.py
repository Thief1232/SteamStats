import logging
import os
import re
import sys
import time

FORMAT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
DATE_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# Values that must never reach the logs (the Steam API key), see hide_secret().
_secrets: list[str] = []
# A key in a URL even if it was never registered: "?key=ABC&..." -> "?key=***&...".
_KEY_PARAM_RE = re.compile(r"([?&]key=)[^&\s'\"]+", re.IGNORECASE)


def hide_secret(value: str) -> None:
    """From now on every log line, and every error text passed through redact(), shows
    `value` as ***."""
    if value and value not in _secrets:
        _secrets.append(value)


def redact(text: str) -> str:
    for secret in _secrets:
        text = text.replace(secret, "***")
    return _KEY_PARAM_RE.sub(r"\1***", text)


class _UtcFormatter(logging.Formatter):
    converter = time.gmtime

    def format(self, record: logging.LogRecord) -> str:
        # The whole line, tracebacks included: a secret inside an exception is hidden too.
        return redact(super().format(record))


def setup_logging(stream=None) -> None:
    """One format for the app and uvicorn, written to stdout (where Dokploy shows it):

        2026-11-27T14:03:12Z WARNING [src.gateway] Steam throttles us ...

    Level from LOG_LEVEL (default INFO). `stream` is for tests.
    """
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(_UtcFormatter(FORMAT, DATE_FORMAT))

    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())

    # uvicorn sets up its own handlers before importing the app; route its loggers
    # through the root handler instead so every line looks the same.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True

    # httpx would log every outgoing request at INFO, with the key in the URL.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
