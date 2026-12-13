"""
config.py — Configuration for the research agents system.

Set your email credentials and preferences here.
For Gmail, you need an App Password (not your regular password):
  1. Go to myaccount.google.com -> Security -> 2-Step Verification
  2. At the bottom, click "App passwords"
  3. Generate a new app password for "Mail"
  4. Use that 16-character password below
"""

import os

# ---------------------------------------------------------------------------
# Email Settings
# ---------------------------------------------------------------------------
# Recipients are read from RESEARCH_EMAIL_RECIPIENTS (comma-separated) so no
# personal address is baked into the source. Leave it unset and email is skipped.
EMAIL_RECIPIENTS = [
    a.strip() for a in os.environ.get("RESEARCH_EMAIL_RECIPIENTS", "").split(",") if a.strip()
]
EMAIL_SENDER = os.environ.get("RESEARCH_EMAIL_SENDER", "")
EMAIL_PASSWORD = os.environ.get("RESEARCH_EMAIL_PASSWORD", "")  # Gmail App Password
SMTP_SERVER = "smtp.gmail.com"
SMTP_PORT = 587

# ---------------------------------------------------------------------------
# Analysis Settings
# ---------------------------------------------------------------------------
# Lookback periods for data collection
PRICE_HISTORY_PERIOD = "1y"       # 1 year of daily data for analysis
SHORT_HISTORY_PERIOD = "3mo"      # 3 months for short-term signals
INTRADAY_PERIOD = "5d"            # 5 days of intraday for momentum

# Technical indicator parameters
RSI_PERIOD = 14
RSI_OVERBOUGHT = 70
RSI_OVERSOLD = 30
MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9
BB_PERIOD = 20
BB_STD = 2
SMA_SHORT = 20
SMA_MEDIUM = 50
SMA_LONG = 200
EMA_FAST = 9
EMA_SLOW = 21
ATR_PERIOD = 14
STOCH_PERIOD = 14
VOLUME_AVG_PERIOD = 20

# ---------------------------------------------------------------------------
# Scoring Thresholds
# ---------------------------------------------------------------------------
# Technical signal composite score thresholds
STRONG_BUY_THRESHOLD = 5
BUY_THRESHOLD = 3
HOLD_UPPER = 2
HOLD_LOWER = -2
SELL_THRESHOLD = -3
STRONG_SELL_THRESHOLD = -5

# Fundamental score thresholds (out of 100)
FUND_EXCELLENT = 80
FUND_GOOD = 60
FUND_FAIR = 40
FUND_POOR = 20

# ---------------------------------------------------------------------------
# Report Settings
# ---------------------------------------------------------------------------
REPORT_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "reports")
MAX_TOP_PICKS = 10       # Max stocks in "Top Buy Signals" section
MAX_SELL_SIGNALS = 10    # Max stocks in "Sell Signals" section

# ---------------------------------------------------------------------------
# News Settings
# ---------------------------------------------------------------------------
NEWS_SOURCES_RSS = [
    "https://feeds.finance.yahoo.com/rss/2.0/headline?s={ticker}&region=US&lang=en-US",
]
FINVIZ_BASE_URL = "https://finviz.com/quote.ashx?t={ticker}"
MAX_NEWS_PER_TICKER = 5

# ---------------------------------------------------------------------------
# Rate Limiting
# ---------------------------------------------------------------------------
API_DELAY_SECONDS = 0.3  # Delay between API calls to avoid throttling
BATCH_SIZE = 10           # Process tickers in batches of this size

# ---------------------------------------------------------------------------
# Options Advisory Settings
# ---------------------------------------------------------------------------
OPTIONS_EMAIL_RECIPIENT = os.environ.get("OPTIONS_EMAIL_RECIPIENT", "")  # Private advisory
OPTIONS_DTE_WEEKLY = (2, 9)       # Weekly options for portfolio trades
OPTIONS_DTE_NEAR = (5, 14)        # Near-term expiry window (days)
OPTIONS_DTE_MID = (14, 35)        # Mid-term / theta sweet spot
OPTIONS_DTE_FAR = (35, 60)        # Far-term for term structure
OPTIONS_MIN_OPEN_INTEREST = 100   # Min OI to consider a contract liquid
OPTIONS_MIN_PREMIUM_SCORE = 0     # No premium-score floor: trades are judged on edge (research_agents/edge.py)
HV_WINDOW_SHORT = 10              # 10-day realized vol
HV_WINDOW_STANDARD = 20           # 20-day realized vol
HV_WINDOW_LONG = 60               # 60-day realized vol

# ---------------------------------------------------------------------------
# Options Advisory — High-conviction screen (per Abhijit's spec)
# ---------------------------------------------------------------------------
# Optional IV-level screen, OFF by default (0). Set e.g. 0.60 to consider only
# names whose ATM implied volatility is at least 60%. Edge-based selection
# (see OPTIONS_MAX_CONFIRM below) makes a fixed IV bar unnecessary.
OPTIONS_MIN_IV_LEVEL = float(os.environ.get("OPTIONS_MIN_IV_LEVEL", "0"))

# Optional probability-of-profit floor in percent, OFF by default (0). Trades
# must still be liquid, confirmed on the live book, free of earnings before
# expiry, and priced above fair value (positive edge).
OPTIONS_MIN_POP = float(os.environ.get("OPTIONS_MIN_POP", "0"))

# Covered calls are income on shares you already hold, and the intent is to
# KEEP the shares. This is the minimum probability (as a percent) that the
# written call expires out of the money, i.e. you are NOT called away. The
# strike is chosen to meet this bar, trading some premium for a low chance of
# assignment. Higher = safer but less premium (e.g. 90); lower = more premium
# but more chance of being called (e.g. 75).
OPTIONS_COVERED_CALL_MIN_POP = float(
    os.environ.get("OPTIONS_COVERED_CALL_MIN_POP", "85.0")
)

# Sell puts only into a recent dip, so the premium is rich and the risk of a
# further slide is low (a pullback inside an uptrend, not a breakdown). A trade
# qualifies when the stock has dropped at least OPTIONS_PUT_DIP_PCT over the
# last week or from its 20-day high AND is still above its 200-day average.
# Set OPTIONS_PUT_REQUIRE_DIP=0 to allow put-selling in any regime.
OPTIONS_PUT_REQUIRE_DIP = os.environ.get("OPTIONS_PUT_REQUIRE_DIP", "0") != "0"
OPTIONS_PUT_DIP_PCT = float(os.environ.get("OPTIONS_PUT_DIP_PCT", "3.0"))

# Worst-leg bid/ask spread (as % of mid) allowed for a trade to count as
# liquid enough to recommend. Wider = the fill you actually get is uncertain.
OPTIONS_MAX_BID_ASK_PCT = float(os.environ.get("OPTIONS_MAX_BID_ASK_PCT", "0.18"))

# No income target: the goal is maximum expected profit for the risk taken.
# Trades are sized by risk, as a share of your MooMoo buying power:
#   OPTIONS_RISK_PER_TRADE — the most one new trade may put at risk (5%);
#   OPTIONS_MAX_DEPLOY     — the most all new trades together may put at risk
#                            (50%), keeping the rest as dry powder to defend or
#                            roll positions when the market moves against you.
OPTIONS_RISK_PER_TRADE = float(os.environ.get("OPTIONS_RISK_PER_TRADE", "0.05"))
OPTIONS_MAX_DEPLOY = float(os.environ.get("OPTIONS_MAX_DEPLOY", "0.50"))
# Most new trades in any one sector: several short puts on chip names are one
# bet on semiconductors, not several independent trades.
OPTIONS_MAX_PER_SECTOR = int(os.environ.get("OPTIONS_MAX_PER_SECTOR", "3"))

# Which stock universe the options advisory scans:
#   "russell1000" (default, ~1,000 names), "sp500" (~500), or "blue_chips"
#   (~115 mega/large caps). A bigger universe surfaces more candidates but
#   takes proportionally longer to scan and is more likely to hit data-source
#   rate limits.
OPTIONS_UNIVERSE_NAME = os.environ.get("OPTIONS_UNIVERSE_NAME", "russell1000").lower()

# Cap on how many trade ideas the advisory surfaces. Both the weekly portfolio
# (actionable recommendations) and the top-opportunities list are limited to
# this many, best first.
OPTIONS_MAX_RECOMMENDATIONS = int(os.environ.get("OPTIONS_MAX_RECOMMENDATIONS", "10"))

# Liquidity pre-filter. Before the expensive option-chain analysis, rank the
# universe by average dollar volume (a cheap, already-downloaded proxy for
# option liquidity) and keep only the top N names (index ETFs are always kept).
# This skips the option-chain fetch on names that would fail the liquidity gate
# anyway. Set to 0 to disable and analyze the whole universe.
OPTIONS_PREFILTER_TOP_N = int(os.environ.get("OPTIONS_PREFILTER_TOP_N", "300"))

# How trades are chosen: no fixed bars. Each trade is priced at fair value on a
# realized-volatility forecast (research_agents/edge.py); only trades whose
# credit beats fair value can be recommended, ranked by risk-adjusted edge. The
# IV-level screen, POP floor and dip rule above default to OFF and remain only
# as optional knobs. This is how many of the best-scoring trades are confirmed
# on the live MooMoo book each run:
OPTIONS_MAX_CONFIRM = int(os.environ.get("OPTIONS_MAX_CONFIRM", "40"))

# Pull ACTUAL premium from MooMoo OpenD real-time data (two-stage: yfinance
# screens the universe, MooMoo confirms the shortlist at US market open).
# Set to "0" to disable and fall back to yfinance premiums (clearly labeled).
OPTIONS_USE_MOOMOO_REALTIME = os.environ.get("OPTIONS_USE_MOOMOO_REALTIME", "1") != "0"
OPEND_HOST = os.environ.get("OPEND_HOST", "127.0.0.1")
OPEND_PORT = int(os.environ.get("OPEND_PORT", "11111"))
