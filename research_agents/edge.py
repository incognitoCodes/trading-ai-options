"""edge.py — How a professional premium seller decides whether a trade is worth it.

There are no fixed bars here (no "POP must be over X%"). The single question is
whether the market is paying more for the option than it is really worth:

  fair value  = Black-Scholes value of every leg, priced with OUR volatility
                forecast instead of the market's implied volatility
  edge        = credit received - fair value            (per share)
  EV          = edge x 100, less a slippage haircut     (per contract)

The volatility forecast is max(20-day realized vol, 0.80 x implied vol).
Implied volatility usually overstates the moves that actually happen; that gap
(the variance risk premium) is where option sellers make their money. Taking
the larger of the two means that when a stock is realizing MORE than implied,
the forecast follows it up and the edge turns negative — and the trade is
skipped. A 20% discount to implied is a deliberately modest assumption.

EV is then scaled by the capital the trade ties up, annualized, and adjusted
for trend the way a trader would read the chart.
"""

from __future__ import annotations

import math
from typing import Optional

IV_DISCOUNT = 0.80        # our forecast never goes below 80% of implied vol
SLIPPAGE_HAIRCUT = 0.10   # assume we give up 10% of the credit to the spread

# leg types/sides per strategy, keyed to the strike fields trades carry
_LEGS = {
    "CASH_SECURED_PUT":  [("PUT", -1, "strike")],
    "COVERED_CALL":      [("CALL", -1, "strike")],
    "CREDIT_PUT_SPREAD": [("PUT", -1, "strike"), ("PUT", +1, "strike_long")],
    "BEAR_CALL_SPREAD":  [("CALL", -1, "strike"), ("CALL", +1, "strike_long")],
    "IRON_CONDOR":       [("PUT", -1, "strike"), ("PUT", +1, "strike_long"),
                          ("CALL", -1, "strike_call_sell"), ("CALL", +1, "strike_call_buy")],
    "IRON_BUTTERFLY":    [("PUT", -1, "strike"), ("CALL", -1, "strike"),
                          ("PUT", +1, "strike_long"), ("CALL", +1, "strike_call_buy")],
    "JADE_LIZARD":       [("PUT", -1, "strike"),
                          ("CALL", -1, "strike_call_sell"), ("CALL", +1, "strike_call_buy")],
}


def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(spot: float, strike: float, sigma: float, years: float, kind: str) -> float:
    """Black-Scholes value (zero rates/dividends; fine for short-dated options)."""
    if spot <= 0 or strike <= 0:
        return 0.0
    if years <= 0 or sigma <= 0:
        return max(0.0, spot - strike) if kind == "CALL" else max(0.0, strike - spot)
    sd = sigma * math.sqrt(years)
    d1 = (math.log(spot / strike) + 0.5 * sd * sd) / sd
    d2 = d1 - sd
    if kind == "CALL":
        return spot * _ncdf(d1) - strike * _ncdf(d2)
    return strike * _ncdf(-d2) - spot * _ncdf(-d1)


def vol_forecast(iv: Optional[float], hv: Optional[float]) -> Optional[float]:
    vals = [v for v in ((hv or 0), (iv or 0) * IV_DISCOUNT) if v and v > 0]
    return max(vals) if vals else None


def trade_edge(trade: dict, spot: float, iv: Optional[float],
               hv: Optional[float]) -> Optional[dict]:
    """Fair value, edge and expected value of a short-premium trade.

    Returns None when the trade cannot be priced (unknown strategy or missing
    strikes), in which case it is not judged here.
    """
    legs = _LEGS.get(trade.get("strategy"))
    credit = trade.get("premium") or 0.0
    sigma = vol_forecast(iv, hv)
    if not legs or not spot or spot <= 0 or credit <= 0 or not sigma:
        return None
    years = max(trade.get("dte", 30), 1) / 365.0

    fair = 0.0
    for kind, sign, field in legs:
        k = trade.get(field)
        if not k:
            return None
        # sign -1 = we are short this leg: it costs us its fair value
        fair += -sign * bs_price(spot, float(k), sigma, years, kind)

    edge = credit * (1 - SLIPPAGE_HAIRCUT) - fair
    ev = edge * 100
    strat = trade.get("strategy")
    if strat == "CASH_SECURED_PUT":
        risk = float(trade["strike"]) * 100          # cash set aside
    elif strat == "COVERED_CALL":
        risk = spot * 100                            # stock that backs it
    else:
        risk = trade.get("max_loss") or 0.0          # defined-risk width
    ror = ev / risk if risk > 0 else 0.0
    return {
        "fair_value": round(fair, 3),
        "edge": round(edge, 3),
        "edge_pct": round(edge / credit * 100, 1),
        "ev_per_contract": round(ev, 2),
        "capital_at_risk": round(risk, 2),
        "return_on_risk_pct": round(ror * 100, 2),
        "annualized_ror_pct": round(ror * 365 / max(trade.get("dte", 30), 1) * 100, 1),
        "vol_forecast": round(sigma, 4),
    }


def expert_score(trade: dict, result: dict) -> float:
    """Rank trades by risk-adjusted edge, adjusted the way a professional
    premium seller reads the setup.

    Base: annualized return on capital at risk from EV, capped so one tiny,
    near-expiry trade can't dominate. Then a multiplier from the desk's rules:

      IV rank          sell when vol is rich versus its OWN history (IVR > 50
                       is the sweet spot; IVR < 20 is thin premium)
      skew             sell the side the market overpays: steep put skew
                       favours put selling, flat skew favours call selling
      trend            puts on quality names and on pullbacks inside an uptrend
                       rank higher; puts below the 200-day and calls sold into
                       a strong uptrend rank lower
      macro week       short premium through FOMC / CPI / payrolls carries gap
                       risk the edge doesn't price: haircut
      gamma            under 7 days to expiry a small move swings P&L hard, and
                       annualizing flatters these trades: haircut
      ex-dividend      a short call through an ex-dividend date can be
                       assigned early: heavy haircut
    Negative-edge trades score below zero.
    """
    e = trade.get("edge_info") or {}
    if not e:
        return -1.0
    base = max(-100.0, min(e.get("annualized_ror_pct", 0.0), 150.0))
    if base <= 0:
        return base
    strat = trade.get("strategy", "")
    hq = result.get("hold_quality") or {}
    put_setup = result.get("put_setup") or {}
    skew = (result.get("options_positioning") or {}).get("iv_skew")
    ivr = result.get("iv_rank")
    dte = trade.get("dte", 30) or 30
    sells_put = strat in ("CASH_SECURED_PUT", "CREDIT_PUT_SPREAD", "JADE_LIZARD")
    sells_call = strat in ("BEAR_CALL_SPREAD", "COVERED_CALL")

    mult = 1.0
    if ivr is not None:
        mult *= 1.20 if ivr >= 50 else (0.80 if ivr < 20 else 1.0)
    if skew is not None:
        if sells_put:
            mult *= 1.10 if skew > 0.04 else 1.0
        elif sells_call:
            mult *= 1.10 if skew < 0.01 else (0.90 if skew > 0.06 else 1.0)
    if sells_put:
        mult *= 0.6 + 0.4 * (hq.get("score") or 50) / 100
        if put_setup.get("ok"):
            mult *= 1.15
        elif hq.get("trend") == "downtrend":
            mult *= 0.70
    elif strat == "BEAR_CALL_SPREAD":
        if hq.get("trend") == "uptrend" and (hq.get("score") or 0) >= 70:
            mult *= 0.70
    if trade.get("macro_high_impact"):
        mult *= 0.85
    if dte < 7:
        mult *= 0.85
    if sells_call or strat in ("IRON_CONDOR", "IRON_BUTTERFLY", "JADE_LIZARD"):
        for ev in result.get("upcoming_events") or []:
            if ev.get("event") == "Ex-Dividend" and ev.get("days_away", 999) <= dte:
                mult *= 0.50
                break
    return round(base * mult, 2)
