// Black-Scholes in the browser, mirroring backend/greeks.py. Theta per day, vega per 1 vol point.

const SQRT2PI = Math.sqrt(2 * Math.PI);

function erf(x) {
  // Abramowitz-Stegun 7.1.26, max error 1.5e-7
  const s = Math.sign(x);
  x = Math.abs(x);
  const t = 1 / (1 + 0.3275911 * x);
  const y = 1 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t * Math.exp(-x * x);
  return s * y;
}
export const cdf = (x) => 0.5 * (1 + erf(x / Math.SQRT2));
const pdf = (x) => Math.exp(-0.5 * x * x) / SQRT2PI;

export function price(S, K, T, r, sigma, isCall) {
  if (T <= 0 || sigma <= 0) return Math.max(isCall ? S - K : K - S, 0);
  const sq = sigma * Math.sqrt(T);
  const d1 = (Math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / sq;
  const d2 = d1 - sq;
  return isCall ? S * cdf(d1) - K * Math.exp(-r * T) * cdf(d2) : K * Math.exp(-r * T) * cdf(-d2) - S * cdf(-d1);
}

export function greeks(S, K, T, r, sigma, isCall) {
  if (T <= 0 || sigma <= 0) {
    const itm = isCall ? S > K : S < K;
    return { delta: itm ? (isCall ? 1 : -1) : 0, gamma: 0, theta: 0, vega: 0 };
  }
  const sq = sigma * Math.sqrt(T);
  const d1 = (Math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / sq;
  const d2 = d1 - sq;
  const disc = Math.exp(-r * T);
  const common = -S * pdf(d1) * sigma / (2 * Math.sqrt(T));
  return {
    delta: isCall ? cdf(d1) : cdf(d1) - 1,
    gamma: pdf(d1) / (S * sq),
    theta: (isCall ? common - r * K * disc * cdf(d2) : common + r * K * disc * cdf(-d2)) / 365,
    vega: S * pdf(d1) * Math.sqrt(T) / 100,
  };
}

const YEAR_MS = 365 * 24 * 3600 * 1000;

// expiry at the exchange's close, IST (15:30 for NSE/BSE; MCX sends its own, e.g. "23:30")
export function expiryTime(iso, close = "15:30") {
  return new Date(`${iso}T${close}:00+05:30`).getTime();
}

export function yearsTo(iso, fromMs = Date.now(), close = "15:30") {
  return Math.max(expiryTime(iso, close) - fromMs, 0) / YEAR_MS;
}

// P(S_T in [a, b]) under a lognormal with drift r and vol sigma over T years
export function probBetween(S, a, b, T, r, sigma) {
  if (T <= 0 || sigma <= 0) return S >= a && S <= b ? 1 : 0;
  const z = (x) => (x <= 0 ? -Infinity : (Math.log(x / S) - (r - 0.5 * sigma * sigma) * T) / (sigma * Math.sqrt(T)));
  const lo = a <= 0 ? 0 : cdf(z(a));
  const hi = b === Infinity ? 1 : cdf(z(b));
  return Math.max(hi - lo, 0);
}
