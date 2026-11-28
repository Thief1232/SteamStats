import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import routers
from src.api.deps import current_user
from src.db.connection import get_session
from src.services import library
from src.services.steam_client import GameDetailsPrivate, SteamApiError, SteamRateLimited

STEAM_ID = 76561197960287930


def run(coro):
    return asyncio.run(coro)


class FakeSession:
    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1


class FakeDb:
    """Stands in for src.db.queries: only what refresh_achievements touches."""

    def __init__(self, app_ids):
        self.app_ids = app_ids  # what get_app_ids_needing_achievements returns
        self.updates: list[list[dict]] = []
        self.include_unknown: list[bool] = []
        self.hidden_flags: list[bool] = []  # set_game_details_hidden calls

    async def get_app_ids_needing_achievements(self, session, steam_id, include_unknown=False):
        self.include_unknown.append(include_unknown)
        return self.app_ids

    async def set_game_details_hidden(self, session, steam_id, hidden):
        self.hidden_flags.append(hidden)

    async def update_achievements(self, session, steam_id, rows):
        self.updates.append(rows)


@pytest.fixture
def db(monkeypatch):
    fake = FakeDb(app_ids=[10, 20, 30])
    monkeypatch.setattr(
        library.queries, "get_app_ids_needing_achievements", fake.get_app_ids_needing_achievements
    )
    monkeypatch.setattr(library.queries, "update_achievements", fake.update_achievements)
    monkeypatch.setattr(library.queries, "set_game_details_hidden", fake.set_game_details_hidden)
    return fake


@pytest.fixture(autouse=True)
def clean_progress():
    library._achievements_progress.clear()
    yield
    library._achievements_progress.clear()


def patch_steam(monkeypatch, results):
    """results: app_id -> (unlocked, total) | None | Exception. Returns the call log."""
    calls: list[int] = []

    async def fake_fetch(steam_id, app_id):
        calls.append(app_id)
        result = results[app_id]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(library, "fetch_achievements", fake_fetch)
    return calls


def by_app(rows):
    return sorted(rows, key=lambda r: r["app_id"])


# --- which games are asked about -------------------------------------------------


def test_nothing_to_check_does_not_hit_steam(db, monkeypatch):
    db.app_ids = []
    calls = patch_steam(monkeypatch, {})
    session = FakeSession()

    run(library.refresh_achievements(session, STEAM_ID))

    assert calls == []
    assert db.updates == []
    assert session.commits == 0
    assert STEAM_ID not in library._achievements_progress


def test_only_games_that_need_it_are_fetched(db, monkeypatch):
    db.app_ids = [20]
    calls = patch_steam(monkeypatch, {20: (1, 2)})

    run(library.refresh_achievements(FakeSession(), STEAM_ID))

    assert calls == [20]


# --- results -------------------------------------------------------------------


def test_counts_are_written(db, monkeypatch):
    patch_steam(monkeypatch, {10: (1, 2), 20: (0, 5), 30: (4, 4)})
    session = FakeSession()

    run(library.refresh_achievements(session, STEAM_ID))

    (rows,) = db.updates
    assert by_app(rows) == [
        {"app_id": 10, "achievements_unlocked": 1, "achievements_total": 2},
        {"app_id": 20, "achievements_unlocked": 0, "achievements_total": 5},
        {"app_id": 30, "achievements_unlocked": 4, "achievements_total": 4},
    ]
    assert session.commits == 1


def test_game_without_achievements_is_marked_checked(db, monkeypatch):
    # None counts tell update_achievements to mark the game as checked (so it is not
    # asked about again until played) without touching counts stored earlier.
    patch_steam(monkeypatch, {10: (1, 2), 20: None, 30: (4, 4)})

    run(library.refresh_achievements(FakeSession(), STEAM_ID))

    (rows,) = db.updates
    assert {"app_id": 20, "achievements_unlocked": None, "achievements_total": None} in rows


def test_transient_error_skips_only_that_game(db, monkeypatch):
    patch_steam(monkeypatch, {10: (1, 2), 20: SteamApiError("502"), 30: (4, 4)})

    run(library.refresh_achievements(FakeSession(), STEAM_ID))

    (rows,) = db.updates
    assert [r["app_id"] for r in by_app(rows)] == [10, 30]  # 20 stays unchecked: retried later


def test_rate_limit_saves_what_was_fetched_and_raises(db, monkeypatch):
    async def fetch(steam_id, app_id):
        if app_id == 10:
            return (1, 2)
        await asyncio.sleep(0.01)  # so 10 is collected before the rate limit
        raise SteamRateLimited("429")

    monkeypatch.setattr(library, "fetch_achievements", fetch)
    session = FakeSession()

    with pytest.raises(SteamRateLimited):
        run(library.refresh_achievements(session, STEAM_ID))

    (rows,) = db.updates
    assert [r["app_id"] for r in rows] == [10]
    assert session.commits == 1
    assert library.get_achievements_progress(STEAM_ID) is None


def test_progress_is_reported_and_cleared(db, monkeypatch):
    seen: list[tuple[int, int] | None] = []

    async def fake_fetch(steam_id, app_id):
        seen.append(library.get_achievements_progress(steam_id))
        return (1, 1)

    monkeypatch.setattr(library, "fetch_achievements", fake_fetch)

    run(library.refresh_achievements(FakeSession(), STEAM_ID))

    assert all(p is not None and p[1] == 3 for p in seen)
    assert library.get_achievements_progress(STEAM_ID) is None


# --- profiles that hide game details ---------------------------------------------


def test_hidden_game_details_cost_one_call_and_mark_all_games(db, monkeypatch):
    calls = patch_steam(monkeypatch, {10: GameDetailsPrivate(STEAM_ID), 20: (1, 1), 30: (1, 1)})

    hidden = run(library.refresh_achievements(FakeSession(), STEAM_ID))

    assert hidden is True
    assert calls == [10]  # found out with the first game, the rest were never asked
    (rows,) = db.updates
    assert by_app(rows) == [
        {"app_id": a, "achievements_unlocked": None, "achievements_total": None}
        for a in (10, 20, 30)
    ]
    assert db.hidden_flags == [True]


def test_still_hidden_profile_is_probed_with_one_call(db, monkeypatch):
    calls = patch_steam(monkeypatch, {10: GameDetailsPrivate(STEAM_ID), 20: (1, 1), 30: (1, 1)})

    hidden = run(library.refresh_achievements(FakeSession(), STEAM_ID, details_hidden=True))

    assert hidden is True and calls == [10]
    assert db.include_unknown == [True]  # games without counts are candidates again
    assert db.hidden_flags == []  # already known as hidden: nothing to update


def test_profile_that_opened_game_details_is_noticed(db, monkeypatch):
    patch_steam(monkeypatch, {10: (1, 2), 20: None, 30: (4, 4)})

    hidden = run(library.refresh_achievements(FakeSession(), STEAM_ID, details_hidden=True))

    assert hidden is False
    assert db.hidden_flags == [False]
    (rows,) = db.updates
    assert len(rows) == 3


def test_post_reports_hidden_game_details(client, monkeypatch):
    async def hidden(session, steam_id, details_hidden=False):
        return True

    monkeypatch.setattr(routers, "refresh_achievements", hidden)

    assert client.post(URL).json()["game_details_hidden"] is True


# --- one refresh per steam_id ----------------------------------------------------


def test_second_concurrent_refresh_is_rejected(db, monkeypatch):
    release = asyncio.Event()
    calls: list[int] = []

    async def slow_fetch(steam_id, app_id):
        calls.append(app_id)
        await release.wait()
        return (1, 1)

    monkeypatch.setattr(library, "fetch_achievements", slow_fetch)

    async def scenario():
        first = asyncio.create_task(library.refresh_achievements(FakeSession(), STEAM_ID))
        await asyncio.sleep(0)  # let it take the slot and start fetching
        await asyncio.sleep(0)

        with pytest.raises(library.AchievementsRefreshInProgress):
            await library.refresh_achievements(FakeSession(), STEAM_ID)

        # The rejected call must not clear the first one's progress.
        assert library.get_achievements_progress(STEAM_ID) is not None

        release.set()
        await first

    # The timeout turns a missing guard into a failure instead of a hang.
    run(asyncio.wait_for(scenario(), timeout=5))

    assert sorted(calls) == [10, 20, 30]  # Steam was queried once per game, not twice
    assert library.get_achievements_progress(STEAM_ID) is None


def test_different_users_do_not_block_each_other(db, monkeypatch):
    patch_steam(monkeypatch, {10: (1, 1), 20: (1, 1), 30: (1, 1)})

    async def scenario():
        await asyncio.gather(
            library.refresh_achievements(FakeSession(), STEAM_ID),
            library.refresh_achievements(FakeSession(), STEAM_ID + 1),
        )

    run(scenario())

    assert len(db.updates) == 2


def test_slot_is_released_after_unexpected_error(db, monkeypatch):
    patch_steam(monkeypatch, {10: (1, 1), 20: RuntimeError("boom"), 30: (1, 1)})

    with pytest.raises(RuntimeError):
        run(library.refresh_achievements(FakeSession(), STEAM_ID))

    assert library.get_achievements_progress(STEAM_ID) is None
    assert db.updates == []  # a run broken by a bug (not by Steam) writes nothing

    # ...and the next attempt is allowed.
    patch_steam(monkeypatch, {10: (1, 1), 20: (1, 1), 30: (1, 1)})
    run(library.refresh_achievements(FakeSession(), STEAM_ID))
    assert len(db.updates) == 1


def test_pending_requests_are_cancelled_after_error(db, monkeypatch):
    cancelled: list[int] = []

    async def fetch(steam_id, app_id):
        if app_id == 10:
            return (1, 1)  # the first game is asked about alone
        if app_id == 20:
            raise RuntimeError("boom")
        try:
            await asyncio.Event().wait()  # never finishes on its own
        except asyncio.CancelledError:
            cancelled.append(app_id)
            raise

    monkeypatch.setattr(library, "fetch_achievements", fetch)

    async def scenario():
        with pytest.raises(RuntimeError):
            await library.refresh_achievements(FakeSession(), STEAM_ID)
        await asyncio.sleep(0)  # let the cancellations be delivered
        # Checked inside the loop: asyncio.run() would cancel leftovers on exit and
        # mask a missing cancel().
        assert cancelled == [30]

    run(scenario())


def test_slot_is_released_when_nothing_needs_checking(db, monkeypatch):
    db.app_ids = []
    patch_steam(monkeypatch, {})

    run(library.refresh_achievements(FakeSession(), STEAM_ID))
    run(library.refresh_achievements(FakeSession(), STEAM_ID))  # would raise if the slot leaked


# --- HTTP layer ------------------------------------------------------------------


class FakeAccount:
    visibility = "public"
    game_details_hidden_at = None


class FakeUser:
    id = 1


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(routers.router)

    async def fake_session():
        yield FakeSession()

    app.dependency_overrides[get_session] = fake_session
    app.dependency_overrides[current_user] = lambda: FakeUser()

    async def fake_account(session, steam_id):
        return FakeAccount() if steam_id == STEAM_ID else None

    async def fake_library(session, steam_id):
        return []

    monkeypatch.setattr(routers.queries, "get_steam_account", fake_account)
    monkeypatch.setattr(routers.queries, "get_library", fake_library)
    return TestClient(app)


URL = f"/api/users/{STEAM_ID}/library/achievements"


def test_post_returns_409_when_refresh_in_progress(client, monkeypatch):
    async def busy(session, steam_id, details_hidden=False):
        raise library.AchievementsRefreshInProgress

    monkeypatch.setattr(routers, "refresh_achievements", busy)

    assert client.post(URL).status_code == 409


def test_post_returns_library_on_success(client, monkeypatch):
    async def ok(session, steam_id, details_hidden=False):
        return False

    monkeypatch.setattr(routers, "refresh_achievements", ok)

    resp = client.post(URL)

    assert resp.status_code == 200
    assert resp.json()["total_games"] == 0


def test_post_unknown_user_is_404(client):
    assert client.post(f"/api/users/{STEAM_ID + 1}/library/achievements").status_code == 404


def test_post_private_profile_is_403(client, monkeypatch):
    async def private(session, steam_id):
        account = FakeAccount()
        account.visibility = "private"
        return account

    monkeypatch.setattr(routers.queries, "get_steam_account", private)

    assert client.post(URL).status_code == 403


def test_progress_endpoint_defaults_to_zero(client):
    resp = client.get(f"{URL}/progress")

    assert resp.json() == {"done": 0, "total": 0}


def test_progress_endpoint_reports_running_refresh(client):
    library._achievements_progress[STEAM_ID] = (3, 10)

    assert client.get(f"{URL}/progress").json() == {"done": 3, "total": 10}


def test_post_requires_sign_in(monkeypatch):
    # No current_user override here: the real dependency runs and finds no cookie.
    app = FastAPI()
    app.include_router(routers.router)

    async def fake_session():
        yield FakeSession()

    app.dependency_overrides[get_session] = fake_session
    called = []

    async def refresh(session, steam_id, details_hidden=False):
        called.append(steam_id)

    monkeypatch.setattr(routers, "refresh_achievements", refresh)

    assert TestClient(app).post(URL).status_code == 401
    assert called == []


def test_progress_endpoint_needs_no_sign_in(monkeypatch):
    app = FastAPI()
    app.include_router(routers.router)

    assert TestClient(app).get(f"{URL}/progress").status_code == 200
