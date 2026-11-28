// VITE_USE_FIXTURES=true answers every call below from local fixtures captured from a
// real Steam profile, so the UI can be worked on without the backend. The fixtures are
// imported lazily, so they stay out of the production bundle.
const USE_FIXTURES = import.meta.env.VITE_USE_FIXTURES === 'true';
// Empty = same origin: Caddy routes /api and /auth. Set only if the API lives elsewhere.
const API_BASE = import.meta.env.VITE_API_BASE_URL || '';

const mockMe = () => import('../data/me.json').then((m) => m.default);
const mockLibrary = () => import('../data/library.json').then((m) => m.default);

async function request(path, options) {
  const res = await fetch(`${API_BASE}${path}`, {
    credentials: 'include',
    ...options,
  });
  if (!res.ok) {
    const err = new Error(`${path} -> ${res.status}`);
    err.status = res.status;
    throw err;
  }
  if (res.status === 204) return null;
  return res.json();
}

// undefined = still checking, null = signed out, object = signed in.
// Browsing needs no sign-in; it is required only to load achievements (Steam API quota).
export async function getMe() {
  if (USE_FIXTURES) return mockMe();
  try {
    return await request('/api/me');
  } catch (err) {
    if (err.status === 401) return null;
    throw err;
  }
}

// lookup — SteamID64 or vanity name. Throws with .status 404 if it resolves to nothing.
export async function getUser(lookup) {
  if (USE_FIXTURES) return { ...(await mockMe()).steam, visibility: 'public' };
  return request(`/api/users/${encodeURIComponent(lookup)}`);
}

// steamId — resolved SteamID64 from getUser(). Throws with .status 403 if the profile is private.
export async function getUserLibrary(steamId) {
  if (USE_FIXTURES) return mockLibrary();
  return request(`/api/users/${encodeURIComponent(steamId)}/library`);
}

// Fetches achievement counts for the games played since they were last checked and
// returns the updated library. Separate from getUserLibrary because it's slow (one Steam
// API call per game) — triggered on demand by a button. Needs sign-in: throws with
// .status 401 for guests.
export async function refreshLibraryAchievements(steamId) {
  if (USE_FIXTURES) return mockLibrary();
  return request(`/api/users/${encodeURIComponent(steamId)}/library/achievements`, { method: 'POST' });
}

// Polled while refreshLibraryAchievements() is in flight to drive a progress bar.
export async function getAchievementsProgress(steamId) {
  if (USE_FIXTURES) return { done: 1, total: 1 };
  return request(`/api/users/${encodeURIComponent(steamId)}/library/achievements/progress`);
}

// A game's page data from games-service (routed by Caddy at /api/games/...): store info,
// reviews and players online from Steam, owners and playtime from SteamSPY.
// Returns null both in fixture mode and when the game is unknown (404).
export async function getGame(appId) {
  if (USE_FIXTURES) return null;
  try {
    return await request(`/api/games/${encodeURIComponent(appId)}`);
  } catch (err) {
    if (err.status === 404) return null;
    throw err;
  }
}

// The game's price in each currency of the table, with the price in U.S. dollars.
export async function getGamePrices(appId) {
  if (USE_FIXTURES) return [];
  return request(`/api/games/${encodeURIComponent(appId)}/prices`);
}

// Steam's top 100 games by players online right now, not tied to any profile.
export async function getTopGames() {
  if (USE_FIXTURES) return [];
  return request('/api/games/top');
}

// Resolves a free-text game name to app_id candidates (Steam's store search).
export async function searchGames(term) {
  if (USE_FIXTURES) return [];
  return request(`/api/games/search?q=${encodeURIComponent(term)}`);
}

export async function logout() {
  if (USE_FIXTURES) return;
  await request('/api/auth/logout', { method: 'POST' });
}

// next — a path on this site to come back to after signing in (default: own profile).
export function steamLoginUrl(next) {
  if (USE_FIXTURES) return null;
  const query = next ? `?next=${encodeURIComponent(next)}` : '';
  return `${API_BASE}/auth/steam/login${query}`;
}

export const isMocked = USE_FIXTURES;
