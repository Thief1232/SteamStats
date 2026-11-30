import io
import logging

import pytest

from src import logging_setup


@pytest.fixture
def log_text(monkeypatch):
    """setup_logging() writing to a buffer; the previous root handlers come back after."""
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    monkeypatch.setattr(logging_setup, "_secrets", [])
    buffer = io.StringIO()
    logging_setup.setup_logging(buffer)
    yield buffer
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)


def test_the_steam_key_never_reaches_the_logs(log_text):
    logging_setup.hide_secret("ABCDEF0123456789")
    log = logging.getLogger("src.test")

    log.warning("calling %s", "https://api.steampowered.com/x?key=ABCDEF0123456789&steamids=1")
    try:
        raise RuntimeError("failed with ABCDEF0123456789 inside")
    except RuntimeError:
        log.exception("boom")

    text = log_text.getvalue()
    assert "ABCDEF0123456789" not in text
    assert "key=***&steamids=1" in text
    assert "failed with *** inside" in text  # tracebacks too


def test_a_key_in_a_url_is_hidden_even_if_never_registered(log_text):
    logging.getLogger("src.test").warning("GET /x?steamids=1&key=SOMEKEY")

    assert "SOMEKEY" not in log_text.getvalue()


def test_lines_are_utc_with_the_logger_name(log_text):
    logging.getLogger("src.gateway").warning("hello")

    line = log_text.getvalue().strip()
    assert line.endswith("WARNING [src.gateway] hello")
    assert line[:20].endswith("Z")
