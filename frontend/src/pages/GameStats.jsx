import { useEffect, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import TerminalWindow from '../components/TerminalWindow';
import DotRow from '../components/DotRow';
import MeterRow from '../components/MeterRow';
import StatusBar from '../components/StatusBar';
import SteamLink from '../components/SteamLink';
import { getGame, getGamePrices } from '../api/client';
import { CURRENCY_SYMBOLS, fmtHours, fmtInt, priceWithoutSymbol } from '../lib/format';
import './Profile.css';
import './Notice.css';
import './GameStats.css';

const dash = (n, format = fmtInt) => (n == null ? '—' : format(n));
// SteamSPY reports 0 playtime for games it has no playtime data for.
const playtime = (m) => (m ? `${fmtHours(m)} h` : '—');
const joined = (items) => (items.length > 0 ? items.join(', ') : '—');
const fmtUsd = (n) => n.toLocaleString('en-US', { style: 'currency', currency: 'USD' });

// state.result: 'not_found' | 'error' | object (the game). prices: undefined while loading,
// 'error', or the price rows. Both are tagged with the app id they belong to, so a stale
// response never shows up under a different game.
export default function GameStats() {
  const navigate = useNavigate();
  const { appId } = useParams();
  const [state, setState] = useState({ appId: null, result: undefined });
  const [pricesState, setPricesState] = useState({ appId: null, prices: undefined });
  const validId = /^\d+$/.test(appId);

  useEffect(() => {
    if (!validId) return;
    let cancelled = false;
    getGame(Number(appId))
      .then((data) => !cancelled && setState({ appId, result: data ?? 'not_found' }))
      .catch(() => !cancelled && setState({ appId, result: 'error' }));
    return () => {
      cancelled = true;
    };
  }, [appId, validId]);

  const result = !validId ? 'not_found' : state.appId === appId ? state.result : undefined;
  // Free games have no prices; asking would cost ~20 Steam calls for nothing.
  const wantsPrices = typeof result === 'object' && !result.is_free;

  // Stale prices take ~20 Steam calls, so the table loads on its own and the rest of
  // the page does not wait for it.
  useEffect(() => {
    if (!wantsPrices) return;
    let cancelled = false;
    getGamePrices(Number(appId))
      .then((prices) => !cancelled && setPricesState({ appId, prices }))
      .catch(() => !cancelled && setPricesState({ appId, prices: 'error' }));
    return () => {
      cancelled = true;
    };
  }, [appId, wantsPrices]);

  const prices = pricesState.appId === appId ? pricesState.prices : undefined;

  if (result === undefined) {
    return (
      <div className="dash-loading">
        LOADING GAME {appId}
        <span className="blink">_</span>
      </div>
    );
  }

  if (result === 'not_found' || result === 'error') {
    return (
      <div className="soon-screen">
        <pre className="soon-log">
{`C:\\STEAMSTATS> GAME ${appId}

${result === 'not_found' ? 'Steam has no store page for this game.' : 'Could not load the data. Please try again.'}
`}
        </pre>
        <Link className="soon-back" to="/games">
          &gt; RETURN TO GAMES.EXE
        </Link>
      </div>
    );
  }

  const game = result;
  const owners =
    game.owners_min == null || game.owners_max == null
      ? '—'
      : `${fmtInt(game.owners_min)} – ${fmtInt(game.owners_max)}`;

  return (
    <div className="dash">
      <div className="dash-identity">
        <div>
          <div className="dash-identity-name">
            {game.name}{' '}
            <SteamLink
              href={`https://store.steampowered.com/app/${game.app_id}`}
              label="Steam store page"
              size={18}
            />
          </div>
          <div className="dim" style={{ fontSize: 12 }}>
            app_id {game.app_id}
          </div>
        </div>
      </div>

      <div className="dash-content">
        <TerminalWindow title="C:\STEAMSTATS\SUMMARY.DAT">
          <div className="hero-grid game-summary">
            <DotRow label="Players online" value={dash(game.players)} />
            <DotRow label="Release date" value={game.release_date ?? '—'} />
            <DotRow label="Developer" value={joined(game.developers)} />
            <DotRow label="Genres" value={joined(game.genres)} />
            <DotRow label="Owners (estimate)" value={owners} />
            <DotRow label="Average playtime" value={playtime(game.average_playtime)} />
            <DotRow label="Median playtime" value={playtime(game.median_playtime)} />
          </div>
        </TerminalWindow>

        <TerminalWindow
          title="C:\STEAMSTATS\REVIEWS.LOG"
          right={game.review_count > 0 && <span>{fmtInt(game.review_count)} REVIEWS</span>}
        >
          {game.review_percent == null ? (
            <div className="dim">No reviews yet.</div>
          ) : (
            <>
              {game.review_label && <div className="review-label">{game.review_label.toUpperCase()}</div>}
              <div className="list">
                <MeterRow name="POSITIVE" ratio={game.review_percent / 100} value={`${game.review_percent}%`} valueWidth={4} />
                <MeterRow
                  name="NEGATIVE"
                  ratio={(100 - game.review_percent) / 100}
                  value={`${100 - game.review_percent}%`}
                  valueWidth={4}
                />
              </div>
            </>
          )}
        </TerminalWindow>

        <TerminalWindow title="C:\STEAMSTATS\PRICES.LOG">
          {game.is_free ? (
            <div className="dim">Free to play.</div>
          ) : prices === undefined ? (
            <div className="dim">
              LOADING PRICES<span className="blink">_</span>
            </div>
          ) : prices === 'error' ? (
            <div className="dim">Could not load prices. Please try again later.</div>
          ) : !prices.some((p) => p.formatted) ? (
            <div className="dim">Not sold in the Steam store.</div>
          ) : (
            <>
              <div className="price-table">
                <span className="price-head" />
                <span className="price-head">CURRENCY</span>
                <span className="price-head price-num">PRICE</span>
                <span className="price-head price-num">IN USD</span>
                {prices.map((p) => (
                  <div className="price-row" key={p.currency}>
                    <span className="price-symbol">{CURRENCY_SYMBOLS[p.currency] ?? p.currency}</span>
                    <span className="price-currency">{p.currency_name}</span>
                    <span className="price-num mono-num">
                      {p.discount_pct > 0 && <span className="price-discount">-{p.discount_pct}% </span>}
                      {p.formatted != null ? priceWithoutSymbol(p.formatted, p.currency) : <span className="faint">N/A</span>}
                    </span>
                    <span className="price-num mono-num dim">{p.usd != null ? fmtUsd(p.usd) : '—'}</span>
                  </div>
                ))}
              </div>
              <div className="price-note faint">
                Prices refresh once a day.{' '}
                <a href="https://www.exchangerate-api.com" target="_blank" rel="noopener noreferrer">
                  Rates By Exchange Rate API
                </a>
              </div>
            </>
          )}
        </TerminalWindow>
      </div>

      <StatusBar
        items={[
          { key: 'F5', label: 'GAMES', onClick: () => navigate('/games') },
          { key: 'F9', label: 'HOME', onClick: () => navigate('/') },
        ]}
      />
    </div>
  );
}
