# SteamStats

![CI](https://github.com/Thief1232/SteamStats/actions/workflows/ci.yml/badge.svg)

A web app for browsing Steam profile statistics: games, playtime and
achievements — by SteamID64 or vanity name, no sign-in required (signing in
through Steam is needed only to load achievements, which costs Steam API calls). It also has
a top of games by players online right now (Steam's own chart) and a page per game
(store info, reviews, players online, prices in 20 currencies), independent of any profile.

**Live:** https://steam.thief.beer

## Components

- **`backend/`** — FastAPI + PostgreSQL. Profiles and libraries from the Steam
  Web API cached in the DB, sign-in via Steam OpenID.
- **`games-service/`** — standalone service with its own DB for game data: the
  top by current players (Steam's charts), store info, reviews, players online and
  regional prices (Steam store, no API key needed), owners estimate and playtime
  (SteamSPY), prices converted to USD with daily rates from ExchangeRate-API.
- **`steam-service/`** — internal service (no public route) that becomes the
  project's only client of Steam: one queue and one request limit for the server's
  IP and API key, and the scheduled collectors. Today it collects the player-count
  chart every 10 minutes and holds the snapshots for games-service (SQLite on a
  volume, kept 30 days); backend and games-service move their Steam calls to it in
  the next steps.
- **`frontend/`** — React + Vite.
- **`caddy/`** — reverse proxy that serves everything under a single address
  (on the server, Dokploy's Traefik sits in front of it and handles HTTPS).

## Running

All settings live in one `.env` next to `docker-compose.yml`; `.env.example`
lists and explains every variable.

Locally (code reloads on change, app at http://localhost:8000):

```sh
cp .env.example .env   # then fill in
docker compose up --build
```

`docker-compose.yml` is the production config; `docker-compose.override.yml`
adds the dev bits (bind mounts, reload, local ports) and is loaded automatically
by `docker compose up`. The services read their settings from the environment
compose passes them; they have no `.env` files of their own.

Frontend only, without any backend: `cd frontend && VITE_USE_FIXTURES=true npm run dev`
answers every API call from the fixtures in `src/data/`.

On a server with [Dokploy](https://dokploy.com): create a Docker Compose app from
this repository with Compose Path `./docker-compose.yml`, paste the variables from
`.env.example` (with production values) into the Environment tab, and add the
domain on service `caddy`, port 80, with HTTPS. Set `COLLECTOR_ENABLED=1` there:
without it steam-service collects no history. Locally it stays off, so the stack
does not call Steam from a home IP.

## Database changes

Each Python service owns its schema as Alembic migrations (`migrations/versions/`)
and applies them on start (`alembic upgrade head` in `entrypoint.sh`), so a deploy
updates the database by itself. To change the schema, edit `src/db/models.py`, then
generate a migration with the stack running and review it before committing:

```sh
docker compose exec backend alembic revision --autogenerate --rev-id 0002 -m "add something"
```

CI applies the migrations to an empty database and fails if the models and the
migrations disagree (`alembic check`).

## API contract

The browser talks to one address, and Caddy sends `/api/games/*` to games-service and
the rest of `/api/*` and `/auth/*` to the backend. Between themselves the services use
plain HTTP inside the compose network (no message broker): steam-service delivers
collected snapshots to games-service. `contracts/` holds what the services promise:

- `backend.openapi.json`, `games-service.openapi.json`, `steam-service.openapi.json`:
  the API of each service, generated from its response models (`app.openapi()`).
  This is the API reference.
- `frontend-fields.json`: every endpoint `frontend/src/api/client.js` calls and the
  response fields the pages read.

`tests/test_contract.py` in each service fails when the API changed but its snapshot
was not updated, or when the frontend reads a field the schema does not have. After an
intended API change, update the snapshot and commit it:

```sh
cd <service> && UPDATE_CONTRACTS=1 .venv/bin/python -m pytest tests/test_contract.py -k snapshot
```

When the frontend starts reading a new field, add it to `frontend-fields.json`.
`python contracts/openapi_contract.py` checks the snapshots, the field list and
`client.js` against each other with no dependencies (the `contracts` job in CI).

## Steam API usage

Steam allows about 100k Web API calls a day per key, and its CDN blocks an IP that
sends bursts. The backend paces its calls (`backend/src/services/steam_client.py`),
pauses for a few minutes when Steam throttles it, and serves cached data meanwhile.
Achievements are fetched only for games played since they were last checked.
games-service uses only keyless endpoints, paced at 5 calls a second
(`games-service/src/services/steam_store.py`); store info and prices are kept for a
day, so a game's price table costs 20 calls at most once a day.
steam-service (`steam-service/src/gateway.py`) takes over all of these calls: one
queue per Steam host (5 calls a second to the Web API, 1 a second and at most 150 per
5 minutes to the store), people's requests ahead of batches and of the collectors,
the key's daily budget kept across restarts, and a pause of 5 minutes, doubling up to
an hour, when Steam blocks it. `GET /v1/status` inside the container shows the queues,
the budget and the collector.

## Logs

The Python services write one line per event to stdout, the same format as
uvicorn's request lines, e.g.
`2026-11-27T14:03:12Z WARNING [src.services.steam_client] Steam throttles us ...`.
On the server they are in Dokploy (the app's Logs tab, per service); locally,
`docker compose logs -f backend`. `LOG_LEVEL` in the environment changes the level.

## Stack

Python, FastAPI, SQLAlchemy 2.0 (async), PostgreSQL, httpx · React 19, Vite ·
Docker Compose, Caddy, Alembic · Ruff, Oxlint, pytest
