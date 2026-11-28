export function hoursFromMinutes(minutes) {
  return minutes / 60;
}

export function fmtHours(minutes) {
  return (minutes / 60).toLocaleString('en-US', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
}

export function fmtInt(n) {
  return n.toLocaleString('en-US');
}

export function fmtNum(n, decimals = 1) {
  return n.toLocaleString('en-US', { minimumFractionDigits: decimals, maximumFractionDigits: decimals });
}

export function fmtPct(n) {
  return n.toLocaleString('en-US', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
}

// The symbol Steam writes for each store currency, in the order of the games-service table.
export const CURRENCY_SYMBOLS = {
  USD: '$', GBP: '£', EUR: '€', RUB: 'руб', BRL: 'R$',
  JPY: '¥', IDR: 'Rp', MYR: 'RM', PHP: '₱', SGD: 'S$',
  THB: '฿', VND: '₫', KRW: '₩', UAH: '₴', MXN: 'Mex$',
  CAD: 'C$', AUD: 'A$', NZD: 'NZ$', NOK: 'kr', PLN: 'zł',
};

// Steam's price string without the currency symbol, separators left as Steam wrote them:
// "$39.99" -> "39.99", "39,99€" -> "39,99", "Rp 351 999" -> "351 999", "1699 руб" -> "1699".
// The symbol is looked for only at the start or end of the string (so "$" never eats part of
// "Mex$"); a string without it, or a currency we have no symbol for, is returned unchanged.
export function priceWithoutSymbol(formatted, currency) {
  const symbol = CURRENCY_SYMBOLS[currency];
  if (!formatted || !symbol) return formatted;
  const text = formatted.trim();
  if (text.startsWith(symbol)) return text.slice(symbol.length).trim() || formatted;
  if (text.endsWith(symbol)) return text.slice(0, -symbol.length).trim() || formatted;
  return formatted;
}

export function fmtDate(unixSeconds) {
  if (!unixSeconds) return '—';
  return new Date(unixSeconds * 1000).toLocaleDateString('en-US', {
    day: 'numeric',
    month: 'long',
    year: 'numeric',
  });
}
