"""
position_manager.py — Defensive advisory for OPEN option positions.

Pulls the trader's live option positions from MooMoo OpenD, enriches each with
real-time quote/greeks/DTE, and recommends a concrete defensive action so an
in-trouble position doesn't turn into a large loss:

  • TAKE PROFIT   — a winner has captured most of its max profit → close early.
  • CLOSE / CUT   — near expiry + ITM/high-gamma → buy-to-close, cap the risk.
  • ROLL          — buy-to-close and re-open further OTM / later expiry.
  • ADD A HEDGE   — buy a protective wing to convert a naked short into a
                    defined-risk spread.
  • HOLD          — comfortable cushion & time → monitor with a stop.

Read-only with respect to trading: this module queries positions and quotes.
It NEVER places, modifies, or closes an order — it only recommends.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Optional

try:
    from moomoo import (
        OpenSecTradeContext, OpenQuoteContext,
        TrdEnv, TrdMarket, SecurityFirm, RET_OK,
    )
    _MOOMOO_AVAILABLE = True
except Exception:  # pragma: no cover
    _MOOMOO_AVAILABLE = False

from research_agents import config as _rcfg
from research_agents.macro_calendar import sector_catalyst_note

logger = logging.getLogger(__name__)

# US-listed leveraged/inverse ETFs whose realized moves are amplified — a short
# option on these needs a wider safety margin.
LEVERAGED_ETFS = {
    "SOXL", "SOXS", "TQQQ", "SQQQ", "SPXL", "SPXS", "TNA", "TZA",
    "KORU", "YINN", "YANG", "LABU", "LABD", "FAS", "FAZ", "UDOW", "SDOW",
    "UVXY", "SVXY", "TSLL", "NVDL", "BOIL", "KOLD", "GUSH", "DRIP",
}

_OPT_RE = re.compile(r"^(?:US\.)?([A-Z]+)(\d{6})([CP])(\d+)$")


def parse_option_code(code: str) -> Optional[dict]:
    """Parse a MooMoo option code, e.g. 'US.SOXL260831P110000'.

    Returns {underlying, expiry(YYYY-MM-DD), type(CALL/PUT), strike} or None
    if `code` is not an option contract.
    """
    if not code:
        return None
    m = _OPT_RE.match(code.strip())
    if not m:
        return None
    und, yymmdd, cp, strike_raw = m.groups()
    try:
        expiry = datetime.strptime(yymmdd, "%y%m%d").date()
    except ValueError:
        return None
    return {
        "underlying": und,
        "expiry": expiry.strftime("%Y-%m-%d"),
        "expiry_date": expiry,
        "type": "CALL" if cp == "C" else "PUT",
        "strike": int(strike_raw) / 1000.0,
    }


def _f(v, d=0.0):
    try:
        if v is None:
            return d
        return float(v)
    except (ValueError, TypeError):
        return d


class OptionPositionAdvisor:
    """Fetch open option positions and recommend defensive actions."""

    def __init__(self, host: Optional[str] = None, port: Optional[int] = None):
        self.host = host or getattr(_rcfg, "OPEND_HOST", "127.0.0.1")
        self.port = port or getattr(_rcfg, "OPEND_PORT", 11111)
        self._trade_ctx = None
        self._quote_ctx = None

    # ------------------------------------------------------------------ #
    def connect(self) -> bool:
        if not _MOOMOO_AVAILABLE:
            logger.warning("moomoo SDK unavailable — position advisory disabled.")
            return False
        try:
            firm = getattr(SecurityFirm, "FUTUSG", SecurityFirm.FUTUINC)
            self._trade_ctx = OpenSecTradeContext(
                host=self.host, port=self.port,
                filter_trdmarket=TrdMarket.US, security_firm=firm,
            )
            self._quote_ctx = OpenQuoteContext(host=self.host, port=self.port)
            logger.info("Connected to MooMoo OpenD for position advisory.")
            return True
        except Exception as e:
            logger.warning(f"Position advisor could not connect to OpenD: {e}")
            self.close()
            return False

    def close(self):
        for ctx in (self._trade_ctx, self._quote_ctx):
            try:
                if ctx is not None:
                    ctx.close()
            except Exception:
                pass
        self._trade_ctx = None
        self._quote_ctx = None

    @property
    def is_connected(self) -> bool:
        return self._trade_ctx is not None and self._quote_ctx is not None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *a):
        self.close()
        return False

    # ------------------------------------------------------------------ #
    def _snapshot(self, codes: list[str]):
        try:
            ret, data = self._quote_ctx.get_market_snapshot(codes)
            if ret != RET_OK:
                return None
            return data
        except Exception:
            return None

    def fetch_option_positions(self, trd_env=None) -> list[dict]:
        """Return enriched open OPTION positions (qty != 0)."""
        if not self.is_connected:
            return []
        trd_env = trd_env or self._default_env()
        try:
            ret, data = self._trade_ctx.position_list_query(trd_env=trd_env)
        except Exception as e:
            logger.warning(f"position_list_query failed: {e}")
            return []
        if ret != RET_OK or data is None or data.empty:
            return []

        positions = []
        for _, row in data.iterrows():
            code = row.get("code", "")
            parsed = parse_option_code(code)
            if not parsed:
                continue  # not an option
            qty = _f(row.get("qty"))
            if qty == 0:
                continue
            positions.append({
                "code": code,
                "name": row.get("stock_name", code),
                **parsed,
                "qty": qty,
                "contracts": int(abs(qty)),
                "side": "SHORT" if qty < 0 else "LONG",
                "entry_price": _f(row.get("cost_price")) or _f(row.get("average_cost")),
                "mark_price": _f(row.get("nominal_price")),
                "unrealized_pl": _f(row.get("unrealized_pl")),
                "pl_ratio": _f(row.get("pl_ratio")),
                "market_val": _f(row.get("market_val")),
            })

        # Enrich with real-time option + underlying quotes
        self._enrich(positions)
        return positions

    def fetch_stock_holdings(self, trd_env=None) -> dict:
        """Return current LONG stock holdings as {ticker: {...}}.

        Used to target covered-call writes at names the trader already owns.
        Option positions are skipped, as is anything under 100 shares (the
        minimum to write one covered call). Empty dict if OpenD is unavailable.
        """
        if not self.is_connected:
            return {}
        trd_env = trd_env or self._default_env()
        try:
            ret, data = self._trade_ctx.position_list_query(trd_env=trd_env)
        except Exception as e:
            logger.warning(f"position_list_query failed: {e}")
            return {}
        if ret != RET_OK or data is None or data.empty:
            return {}

        holdings: dict = {}
        for _, row in data.iterrows():
            code = row.get("code", "")
            if parse_option_code(code):
                continue  # skip option positions
            market = code.split(".")[0] if "." in code else "US"
            if market != "US":
                continue  # US-options advisory: skip non-US holdings (e.g. SGX)
            qty = _f(row.get("qty"))
            if qty < 100:
                continue  # need at least 100 shares for one covered call
            ticker = code.split(".")[-1] if "." in code else code
            holdings[ticker] = {
                "shares": int(qty),
                "cost_price": _f(row.get("cost_price")) or _f(row.get("average_cost")),
                "current_price": _f(row.get("nominal_price")),
            }
        logger.info(f"Fetched {len(holdings)} stock holding(s) for covered calls.")
        return holdings

    # ------------------------------------------------------------------ #
    # Book review: account, this week's option fills, weekly income
    # ------------------------------------------------------------------ #
    def fetch_account_summary(self, trd_env=None) -> dict:
        """Buying power, cash and total assets (USD). Empty dict on failure."""
        if not self.is_connected:
            return {}
        trd_env = trd_env or self._default_env()
        try:
            ret, data = self._trade_ctx.accinfo_query(trd_env=trd_env, currency="USD")
        except Exception as e:
            logger.warning(f"accinfo_query failed: {e}")
            return {}
        if ret != RET_OK or data is None or data.empty:
            return {}
        row = data.iloc[0]
        return {
            "buying_power": _f(row.get("power")),
            "cash": _f(row.get("cash")),
            "total_assets": _f(row.get("total_assets")),
            "market_value": _f(row.get("market_val")),
        }

    def fetch_week_option_deals(self, trd_env=None, week_start=None) -> list[dict]:
        """Option fills from Monday of this week through today.

        Combines historical deals with today's deals (MooMoo serves them from
        separate endpoints) and de-duplicates by deal id. Stock fills are
        ignored. Empty list on failure.
        """
        if not self.is_connected:
            return []
        trd_env = trd_env or self._default_env()
        today = datetime.now().date()
        week_start = week_start or (today - timedelta(days=today.weekday()))

        frames = []
        try:
            ret, data = self._trade_ctx.history_deal_list_query(
                start=week_start.strftime("%Y-%m-%d"),
                end=today.strftime("%Y-%m-%d"), trd_env=trd_env,
            )
            if ret == RET_OK and data is not None and not data.empty:
                frames.append(data)
        except Exception as e:
            logger.debug(f"history_deal_list_query failed: {e}")
        try:
            ret, data = self._trade_ctx.deal_list_query(trd_env=trd_env)
            if ret == RET_OK and data is not None and not data.empty:
                frames.append(data)
        except Exception as e:
            logger.debug(f"deal_list_query failed: {e}")

        deals, seen = [], set()
        for df in frames:
            for _, row in df.iterrows():
                code = row.get("code", "")
                if not parse_option_code(code):
                    continue
                did = str(row.get("deal_id", "")) or f"{code}|{row.get('create_time')}"
                if did in seen:
                    continue
                seen.add(did)
                deals.append({
                    "deal_id": did,
                    "code": code,
                    "side": str(row.get("trd_side", "")).upper(),
                    "qty": _f(row.get("qty")),
                    "price": _f(row.get("price")),
                    "time": row.get("create_time"),
                })
        return deals

    @staticmethod
    def summarize_week_income(deals: list[dict], multiplier: int = 100) -> dict:
        """Net option premium from this week's fills. Pure.

        Sells (opening a short) bring in premium; buys (buying back a short,
        or opening a long) pay it out. Net premium is the cash the options book
        generated this week; premium on still-open shorts is not fully earned
        until those positions expire or are closed.
        """
        sold = bought = 0.0
        n_sell = n_buy = 0
        for d in deals or []:
            amt = abs(d.get("qty", 0)) * d.get("price", 0) * multiplier
            side = d.get("side", "")
            if side in ("SELL", "SELL_SHORT"):
                sold += amt
                n_sell += 1
            elif side in ("BUY", "BUY_BACK"):
                bought += amt
                n_buy += 1
        return {
            "premium_sold": round(sold, 2),
            "premium_bought": round(bought, 2),
            "net_premium": round(sold - bought, 2),
            "n_sells": n_sell,
            "n_buys": n_buy,
        }

    @staticmethod
    def mark_covered_calls(positions: list[dict], holdings: dict) -> dict:
        """Flag short calls that are backed by shares you own. Pure.

        Each 100 shares covers one short call; coverage is allocated to the
        nearest expiries first. Sets p["covered"] and p["cost_basis"] on short
        calls and returns {ticker: short-call contracts} for coverage maths.
        """
        holdings = holdings or {}
        short_calls: dict[str, int] = {}
        capacity = {t: int(h.get("shares", 0)) // 100 for t, h in holdings.items()}
        calls = sorted(
            (p for p in positions
             if p.get("side") == "SHORT" and p.get("type") == "CALL"),
            key=lambda p: p.get("expiry", ""),
        )
        for p in calls:
            t = p.get("underlying")
            n = int(p.get("contracts", 0))
            short_calls[t] = short_calls.get(t, 0) + n
            left = capacity.get(t, 0)
            p["covered"] = left >= n
            p["naked_contracts"] = max(0, n - left)
            capacity[t] = max(0, left - n)
            h = holdings.get(t) or {}
            p["cost_basis"] = h.get("cost_price") or None
        return short_calls

    @staticmethod
    def book_summary(
        positions: list[dict], week_income: dict, account: dict,
        holdings: Optional[dict] = None, short_calls: Optional[dict] = None,
    ) -> dict:
        """Roll the whole options book into the numbers a premium seller checks
        every morning. Pure."""
        action_verdicts = {
            "TAKE PROFIT", "CLOSE / DEFEND NOW", "CLOSE — SALVAGE",
            "DEFEND — ROLL / HEDGE", "ROLL UP-AND-OUT (KEEP SHARES)",
            "FIX COVERAGE",
        }
        shorts = [p for p in positions if p.get("side") == "SHORT"]
        verdicts = [(p.get("assessment") or {}).get("verdict") for p in positions]
        open_credit = sum(
            (p.get("entry_price") or 0) * 100 * p.get("contracts", 0) for p in shorts
        )
        cost_to_close = sum(
            (p.get("cur_price") or 0) * 100 * p.get("contracts", 0) for p in shorts
        )
        net_week = (week_income or {}).get("net_premium", 0.0)

        uncovered = []
        for t, h in (holdings or {}).items():
            cap = int(h.get("shares", 0)) // 100
            free = cap - (short_calls or {}).get(t, 0)
            if free >= 1:
                uncovered.append({
                    "ticker": t, "shares": int(h.get("shares", 0)),
                    "short_calls": (short_calls or {}).get(t, 0),
                    "free_contracts": free,
                })

        return {
            "n_positions": len(positions),
            "n_short": len(shorts),
            "n_action": sum(v in action_verdicts for v in verdicts),
            "n_watch": sum(v == "HOLD & MONITOR" for v in verdicts),
            "open_short_credit": round(open_credit, 2),
            "premium_left_to_decay": round(cost_to_close, 2),
            "unrealized_pl": round(sum(p.get("unrealized_pl", 0.0) for p in positions), 2),
            "net_premium_week": round(net_week, 2),
            "premium_sold_week": (week_income or {}).get("premium_sold", 0.0),
            "premium_bought_week": (week_income or {}).get("premium_bought", 0.0),
            "buying_power": (account or {}).get("buying_power"),
            "uncovered": uncovered,
        }

    def review_book(self, holdings: Optional[dict] = None, trd_env=None) -> dict:
        """Full morning review: every open option assessed, plus this week's
        banked premium, buying power, and which shares are free for covered calls."""
        holdings = holdings or {}
        positions = self.fetch_option_positions(trd_env)
        short_calls = self.mark_covered_calls(positions, holdings)
        for p in positions:
            p["assessment"] = self.assess(p)
        week_income = self.summarize_week_income(self.fetch_week_option_deals(trd_env))
        account = self.fetch_account_summary(trd_env)
        summary = self.book_summary(
            positions, week_income, account, holdings, short_calls,
        )
        return {"positions": positions, "summary": summary}

    def _enrich(self, positions: list[dict]):
        if not positions:
            return
        codes = [p["code"] for p in positions]
        unds = list({f"US.{p['underlying']}" for p in positions})
        opt_snap = self._snapshot(codes)
        und_snap = self._snapshot(unds)

        spot_map = {}
        if und_snap is not None:
            for _, r in und_snap.iterrows():
                spot_map[str(r.get("code"))] = _f(r.get("last_price"))

        oq = {}
        if opt_snap is not None:
            for _, r in opt_snap.iterrows():
                oq[str(r.get("code"))] = r

        today = datetime.now().date()
        for p in positions:
            r = oq.get(p["code"])
            if r is not None:
                bid = _f(r.get("bid_price"))
                ask = _f(r.get("ask_price"))
                last = _f(r.get("last_price"))
                p["bid"] = bid
                p["ask"] = ask
                p["last"] = last
                p["cur_price"] = last if last > 0 else (p["mark_price"] or 0)
                p["iv"] = _f(r.get("option_implied_volatility")) / 100.0
                p["delta"] = _f(r.get("option_delta"))
                p["open_interest"] = int(_f(r.get("option_open_interest")))
                p["quote_time"] = r.get("update_time")
            else:
                p["cur_price"] = p.get("mark_price") or 0
                p["iv"] = None
                p["delta"] = None
                p["quote_time"] = None
            p["spot"] = spot_map.get(f"US.{p['underlying']}")
            p["dte"] = (p["expiry_date"] - today).days
            p["is_leveraged_etf"] = p["underlying"] in LEVERAGED_ETFS

    def advise(self, trd_env=None) -> list[dict]:
        """Fetch positions and attach an assessment to each."""
        positions = self.fetch_option_positions(trd_env)
        for p in positions:
            p["assessment"] = self.assess(p)
        return positions

    def _default_env(self):
        env = str(getattr(_rcfg, "TRADING_ENV", "REAL")).upper() \
            if hasattr(_rcfg, "TRADING_ENV") else "REAL"
        # research_agents.config may not carry TRADING_ENV; default to REAL.
        return TrdEnv.SIMULATE if env == "SIMULATE" else TrdEnv.REAL

    # ------------------------------------------------------------------ #
    # The core: defensive assessment
    # ------------------------------------------------------------------ #
    @staticmethod
    def assess(p: dict) -> dict:
        """Return a defensive recommendation for one option position."""
        side = p["side"]
        otype = p["type"]
        strike = p["strike"]
        spot = p.get("spot")
        entry = p.get("entry_price") or 0.0
        cur = p.get("cur_price") or 0.0
        dte = p.get("dte", 0)
        delta = p.get("delta")
        abs_delta = abs(delta) if delta is not None else None
        contracts = p["contracts"]
        upl = p.get("unrealized_pl", 0.0)

        # Moneyness / cushion
        itm = None
        cushion_pct = None
        if spot and spot > 0:
            if otype == "PUT":
                itm = spot < strike
                cushion_pct = (spot - strike) / spot * 100.0
            else:  # CALL
                itm = spot > strike
                cushion_pct = (strike - spot) / spot * 100.0

        lev_note = (
            f" {p['underlying']} is a leveraged/inverse ETF — expect amplified "
            f"daily moves, so keep a wider safety margin."
            if p.get("is_leveraged_etf") else ""
        )
        sector = sector_catalyst_note(None, None)  # underlyings rarely map; skip

        actions: list[str] = []
        flags: list[str] = []

        if side == "SHORT":
            # Fraction of max profit captured (entry is the credit received).
            captured = ((entry - cur) / entry) if entry > 0 else None
            be = strike - entry if otype == "PUT" else strike + entry
            covered = otype == "CALL" and bool(p.get("covered"))
            cost_basis = p.get("cost_basis")
            cush_txt = (f"{cushion_pct:.1f}% OTM" if cushion_pct is not None
                        else "distance to strike unknown")

            if itm:
                flags.append(
                    "IN-THE-MONEY — shares may be called away" if covered
                    else "IN-THE-MONEY — assignment risk"
                )
            if dte is not None and dte <= 2:
                flags.append(f"{dte} DTE — high gamma / pin risk")
            if abs_delta is not None and abs_delta >= 0.45:
                flags.append(f"short-strike delta {abs_delta:.2f} (near ATM)")
            naked = int(p.get("naked_contracts") or 0) if otype == "CALL" else 0
            if naked:
                flags.append(
                    f"{naked} contract(s) NOT covered by your shares — "
                    f"naked upside risk"
                )
                actions.append(
                    f"Fix the uncovered part first: buy-to-close {naked} contract(s) "
                    f"or buy {naked * 100} more {p['underlying']} shares, so every "
                    f"call you've sold is backed by stock."
                )

            danger = bool(itm) or (cushion_pct is not None and cushion_pct < 1.5) \
                or (abs_delta is not None and abs_delta >= 0.45)

            if captured is not None and captured >= 0.50:
                verdict = "TAKE PROFIT"
                actions.append(
                    f"BUY-TO-CLOSE all {contracts} contract(s) now — you've "
                    f"captured ~{captured*100:.0f}% of max profit "
                    f"(sold ${entry:.2f}, now ${cur:.2f}). Lock it in and free "
                    f"the buying power."
                )
                actions.append(
                    "Then put the capital straight back to work: "
                    + ("write a fresh covered call on these shares for the next "
                       "expiry." if covered else
                       "re-sell the next cycle (see the new trades below).")
                    + " Waiting out the last 50% earns little and keeps the risk."
                )
            elif danger and covered:
                # Shares back this call, so there is no upside loss to hedge.
                # The goal is to KEEP the shares: roll the cap above price.
                verdict = "ROLL UP-AND-OUT (KEEP SHARES)"
                roll_k = round(max((spot or strike) * 1.05, strike * 1.05))
                actions.append(
                    f"ROLL UP-AND-OUT: buy-to-close the {contracts}× ${strike:.0f} "
                    f"call and sell {contracts}× ${roll_k:.0f} call 2-5 weeks out. "
                    f"Only do it for a net credit (or a tiny debit): you keep the "
                    f"shares and move your cap above the current price."
                )
                if dte is not None and dte <= 2:
                    actions.append(
                        "Act before the close — an in-the-money call is assigned "
                        "at expiry (or early, the day before an ex-dividend date)."
                    )
                if cost_basis and strike >= cost_basis:
                    actions.append(
                        f"If no roll pays a credit, letting the shares go at "
                        f"${strike:.0f} is fine: that is above your ${cost_basis:.2f} "
                        f"cost, so you keep a gain plus the premium. Then sell a "
                        f"cash-secured put to buy back in (the wheel)."
                    )
                elif cost_basis:
                    actions.append(
                        f"Avoid assignment here: ${strike:.0f} is below your "
                        f"${cost_basis:.2f} cost, so being called away locks a loss "
                        f"on the shares. Prioritise rolling up-and-out."
                    )
            elif danger:
                if dte is not None and dte <= 2:
                    verdict = "CLOSE / DEFEND NOW"
                    actions.append(
                        f"BUY-TO-CLOSE the {contracts}× ${strike:.0f}{otype[0]} "
                        f"now to cut the loss and remove expiry/assignment risk "
                        f"({'ITM' if itm else f'only {cushion_pct:.1f}% OTM'}, "
                        f"{dte} DTE)."
                    )
                    if otype == "PUT":
                        hedge_k = round(strike * 0.90)
                        actions.append(
                            f"OR cap the risk without closing: BUY {contracts}× "
                            f"${hedge_k:.0f} put (same expiry) to convert the naked "
                            f"short put into a defined-risk put spread."
                        )
                        actions.append(
                            f"OR roll: buy-to-close and SELL next-week "
                            f"${round((spot or strike)*0.92):.0f} put for a fresh "
                            f"credit, moving your strike further from price."
                        )
                    else:
                        hedge_k = round(strike * 1.10)
                        actions.append(
                            f"OR cap the risk: BUY {contracts}× ${hedge_k:.0f} call "
                            f"(same expiry) to define the upside risk."
                        )
                        actions.append(
                            f"OR roll: buy-to-close and SELL next-week "
                            f"${round((spot or strike)*1.08):.0f} call for a credit."
                        )
                else:
                    verdict = "DEFEND — ROLL / HEDGE"
                    if otype == "PUT":
                        roll_k = round((spot or strike) * 0.90)
                        hedge_k = round(strike * 0.90)
                        actions.append(
                            f"ROLL DOWN-AND-OUT: buy-to-close the ${strike:.0f} put "
                            f"and sell a later-dated ${roll_k:.0f} put — lowers delta "
                            f"and ideally collects more credit."
                        )
                        actions.append(
                            f"OR add a hedge: BUY a ${hedge_k:.0f} put to cap "
                            f"downside (turns the naked put into a spread)."
                        )
                        actions.append(
                            f"OR, only if you'd happily own {p['underlying']} at "
                            f"${strike:.0f}, accept assignment and then sell covered "
                            f"calls on the shares (the wheel)."
                        )
                    else:
                        roll_k = round((spot or strike) * 1.10)
                        hedge_k = round(strike * 1.10)
                        actions.append(
                            f"ROLL UP-AND-OUT: buy-to-close the ${strike:.0f} call "
                            f"and sell a later-dated ${roll_k:.0f} call."
                        )
                        actions.append(
                            f"OR add a hedge: BUY a ${hedge_k:.0f} call to cap upside."
                        )
            elif captured is not None and captured < 0:
                verdict = "HOLD & MONITOR"
                if covered:
                    actions.append(
                        f"Still {cush_txt} with {dte} DTE. Your shares cover this "
                        f"call, so there is no loss to stop out of — but if "
                        f"{p['underlying']} closes within ~2% of ${strike:.0f}, "
                        f"roll up-and-out for a credit to keep the shares."
                    )
                else:
                    stop = entry * 2
                    actions.append(
                        f"Still {cush_txt} with {dte} DTE — you can hold, "
                        f"but set a stop: buy-to-close if the option hits ~${stop:.2f} "
                        f"(2× your credit) or if {p['underlying']} breaks "
                        f"${strike:.2f} (your short strike)."
                    )
            else:
                verdict = "HOLD"
                tp = entry * 0.5
                actions.append(
                    f"Winning and low-risk ({cush_txt}, {dte} DTE). "
                    f"Let theta work; take profit at ~${tp:.2f} (50% of credit)."
                )

            # 21-DTE rule: gamma risk climbs in the last three weeks, so a short
            # that hasn't reached 50% by then is usually rolled, not ridden.
            # Applies to monthly-cycle trades; weeklies (<14 DTE) are managed by
            # the take-profit and defend rules instead.
            if verdict in ("HOLD", "HOLD & MONITOR") and dte is not None \
                    and 14 <= dte <= 21 and (captured is None or captured < 0.50):
                actions.append(
                    f"21-DTE rule: with {dte} days left and under 50% captured, "
                    f"consider rolling to the next monthly cycle for a fresh credit "
                    f"rather than riding the gamma into expiry."
                )
            if covered:
                lev_note = (
                    lev_note + " Covered by your shares, so there is no naked "
                    "upside risk on this call."
                ).strip()
            if naked and verdict in ("HOLD", "HOLD & MONITOR"):
                verdict = "FIX COVERAGE"

            breakeven = be
        else:  # LONG
            pl_pct = p.get("pl_ratio", 0.0)
            if pl_pct < 0 and dte is not None and dte <= 3:
                verdict = "CLOSE — SALVAGE"
                actions.append(
                    f"SELL-TO-CLOSE {contracts}× ${strike:.0f}{otype[0]} to salvage "
                    f"remaining value — {dte} DTE, theta decay is accelerating and "
                    f"the position is down {pl_pct:.0f}%."
                )
            elif pl_pct >= 50:
                verdict = "TAKE PROFIT"
                actions.append(
                    f"SELL-TO-CLOSE (or roll up) to bank the +{pl_pct:.0f}% gain "
                    f"before theta/reversal erodes it."
                )
            else:
                verdict = "HOLD"
                actions.append(
                    f"Hold with {dte} DTE. Set a stop to cap the debit at risk."
                )
            breakeven = None

        return {
            "verdict": verdict,
            "actions": actions,
            "flags": flags,
            "itm": itm,
            "cushion_pct": round(cushion_pct, 2) if cushion_pct is not None else None,
            "breakeven": round(breakeven, 2) if side == "SHORT" and breakeven else None,
            "captured_pct": (
                round(((entry - cur) / entry) * 100, 1)
                if side == "SHORT" and entry > 0 else None
            ),
            "note": lev_note.strip(),
        }
