import pytest

from src.config import DEFAULT_GAMES_SERVICE_URL, Settings, parse_flag


def test_settings_from_the_environment():
    settings = Settings.from_env(
        {
            "STEAM_API_KEY": " secret-key ",
            "GAMES_SERVICE_URL": "http://games:9000/",
            "COLLECTOR_ENABLED": "1",
            "DATA_DIR": "/tmp/steam",
        }
    )

    assert settings.steam_api_key == "secret-key"
    assert settings.games_service_url == "http://games:9000"
    assert settings.collector_enabled is True
    assert str(settings.db_path) == "/tmp/steam/steam-service.sqlite3"


def test_defaults_keep_the_collector_off():
    settings = Settings.from_env({"STEAM_API_KEY": "k"})

    assert settings.collector_enabled is False
    assert settings.games_service_url == DEFAULT_GAMES_SERVICE_URL
    assert str(settings.db_path) == "/data/steam-service.sqlite3"


@pytest.mark.parametrize("env", [{}, {"STEAM_API_KEY": "  "}])
def test_no_key_stops_the_start(env):
    with pytest.raises(RuntimeError, match="STEAM_API_KEY"):
        Settings.from_env(env)


def test_the_key_is_not_in_the_settings_repr():
    assert "secret-key" not in repr(Settings.from_env({"STEAM_API_KEY": "secret-key"}))


@pytest.mark.parametrize(
    ("value", "expected"),
    [("1", True), ("true", True), ("ON", True), ("0", False), ("", False), (None, False)],
)
def test_flags(value, expected):
    assert parse_flag("X", value) is expected


def test_a_typo_in_a_flag_stops_the_start():
    with pytest.raises(RuntimeError, match="COLLECTOR_ENABLED"):
        parse_flag("COLLECTOR_ENABLED", "yse")
