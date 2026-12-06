import os
import secrets
import json
import uuid
import time
import hashlib
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone, timedelta
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlparse

from flask import Flask, jsonify, request, Response

from market_data import get_market_data
from paper_trading import (
    calculate_signal,
    open_paper_trade,
    check_paper_trade,
    INITIAL_BALANCE
)
from paper_engine import run_paper_engine
from database import (
    get_paper_account,
    supabase,
    get_broker_execution,
    create_broker_execution_intent,
    update_broker_execution
)
from position_monitor import monitor_demo_positions
app = Flask(__name__)

FXAPIS_BASE_URL = "https://api.fxapis.com"
FXAPIS_LOGIN = "6343313"
FXAPIS_SERVER = "Headway-Demo"

SYNTHETIC_WATCHLIST = [
    "CRASH_100", "CRASH_200", "STORM_200", "STORM_500",
    "TOT_100", "VOL_10", "VOL_20", "VOL_80", "VOL_88"
]
# These are the only symbols currently confirmed tradable on this account.
EXECUTION_SYMBOLS = {"CRASH_100", "CRASH_200"}

SCAN_TIMEFRAME = "M5"
SCAN_CANDLE_COUNT = 80
MAX_QUOTE_AGE_SECONDS = 60

# Set ENABLE_DEMO_AUTO_TRADING=true in Render only after validating the scan.
AUTOMATIC_DEMO_EXECUTION_ENABLED = (
    os.environ.get("ENABLE_DEMO_AUTO_TRADING", "false").strip().lower()
    == "true"
)
REAL_MONEY_EXECUTION_ENABLED = False
DEMO_ORDER_VOLUME = Decimal("0.01")
MAX_DEMO_ORDERS_PER_UTC_DAY = 5
ATR_PERIOD = 14
ATR_STOP_MULTIPLIER = Decimal("1.5")
ATR_TARGET_MULTIPLIER = Decimal("3.0")


# --------------------------------------------------
# AUTHENTICATION
# --------------------------------------------------

def authorized():
    supplied_key = request.headers.get("X-Engine-Key", "")
    expected_key = os.environ.get("TRADING_ENGINE_KEY", "")
    return bool(expected_key and secrets.compare_digest(supplied_key, expected_key))


# --------------------------------------------------
# FXAPIS READ CONNECTION
# --------------------------------------------------

def fxapis_get(path, query=None):
    api_key = os.environ.get("FXAPIS_API_KEY", "")
    if not api_key:
        raise RuntimeError("FXAPIS_API_KEY is not configured in Render")

    url = FXAPIS_BASE_URL + path
    if query:
        url += "?" + urlencode(query)

    req = Request(url, headers={
        "Authorization": "Bearer " + api_key,
        "Accept": "application/json"
    }, method="GET")

    try:
        with urlopen(req, timeout=45) as response:
            result = json.loads(response.read().decode("utf-8"))
        if "error" in result:
            error = result["error"]
            raise RuntimeError(error.get("message", "fxapis request failed"))
        return result.get("data")
    except HTTPError as error:
        try:
            details = json.loads(error.read().decode("utf-8"))
            message = details.get("error", {}).get(
                "message", "fxapis HTTP error: " + str(error.code)
            )
        except Exception:
            message = "fxapis HTTP error: " + str(error.code)
        raise RuntimeError(message)
    except URLError:
        raise RuntimeError("Could not connect to fxapis")
    except json.JSONDecodeError:
        raise RuntimeError("fxapis returned invalid JSON")


# --------------------------------------------------
# FXAPIS EXECUTION CONNECTION
# --------------------------------------------------

class FxApiRequestError(RuntimeError):
    def __init__(self, message, status_code, error_code=None, details=None):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.details = details


def fxapis_post_execution(path, payload, idempotency_key):
    api_key = os.environ.get("FXAPIS_EXECUTION_API_KEY", "")
    if not api_key:
        raise RuntimeError("FXAPIS_EXECUTION_API_KEY is not configured in Render")
    if not idempotency_key:
        raise RuntimeError("A unique idempotency key is required")

    req = Request(
        FXAPIS_BASE_URL + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + api_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key
        },
        method="POST"
    )
    try:
        with urlopen(req, timeout=60) as response:
            result = json.loads(response.read().decode("utf-8"))
        if "error" in result:
            error = result["error"]
            raise RuntimeError(error.get("message", "fxapis execution failed"))
        return result.get("data")
    except HTTPError as error:
        try:
            details = json.loads(error.read().decode("utf-8"))
            api_error = details.get("error", {})
            raise FxApiRequestError(
                api_error.get("message", "fxapis execution failed"),
                error.code,
                api_error.get("code"),
                api_error.get("details")
            )
        except json.JSONDecodeError:
            raise RuntimeError("fxapis HTTP error: " + str(error.code))
    except URLError:
        raise RuntimeError("Could not connect to fxapis")
    except json.JSONDecodeError:
        raise RuntimeError("fxapis returned invalid JSON")


# --------------------------------------------------
# VERIFY ACCOUNT AND WAKE IT FOR DEMO TRADING
# --------------------------------------------------

def get_fxapis_demo_account():
    accounts = fxapis_get("/v1/accounts")
    if not isinstance(accounts, list):
        raise RuntimeError("Unexpected fxapis accounts response")

    for account in accounts:
        if (str(account.get("login")) == FXAPIS_LOGIN
                and account.get("server") == FXAPIS_SERVER):
            if account.get("environment") != "demo":
                raise RuntimeError("Safety check failed: account is not marked demo")
            return account
    raise RuntimeError("Headway demo account 6343313 was not found")


def wake_demo_account(account):
    # This endpoint requires accounts:write, so it uses the separate execution key.
    if not os.environ.get("FXAPIS_EXECUTION_API_KEY"):
        raise RuntimeError("FXAPIS_EXECUTION_API_KEY is required to wake the demo account")

    account_id = str(account.get("id", ""))
    if not account_id:
        raise RuntimeError("Demo account ID is missing")

    current_state = str(account.get("state", "")).lower()
    if current_state in ("ready", "online", "connected", "running"):
        return {"state": current_state, "already_ready": True}

    result = fxapis_post_execution(
        "/v1/accounts/" + account_id + "/warm", {}, str(uuid.uuid4())
    )
    result = result or {}

    poll_url = result.get("pollUrl") or result.get("poll_url")
    if not poll_url:
        state = str(result.get("state", "")).lower()
        if state in ("ready", "online", "connected", "running"):
            return result
        raise RuntimeError(
            "Account wake request was accepted but no pollUrl was returned. "
            "Check the FXAPIS account state and try again."
        )

    if poll_url.startswith("/"):
        poll_url = urljoin(FXAPIS_BASE_URL, poll_url)
    parsed = urlparse(poll_url)
    if parsed.scheme != "https" or parsed.netloc != urlparse(FXAPIS_BASE_URL).netloc:
        raise RuntimeError("FXAPIS returned an unexpected account status URL")

    deadline = time.time() + 55
    last_status = None
    while time.time() < deadline:
        time.sleep(2)
        status_req = Request(poll_url, headers={
            "Authorization": "Bearer " + os.environ["FXAPIS_EXECUTION_API_KEY"],
            "Accept": "application/json"
        }, method="GET")
        try:
            with urlopen(status_req, timeout=20) as response:
                status_body = json.loads(response.read().decode("utf-8"))
        except Exception as error:
            raise RuntimeError("Could not check account wake status: " + str(error))

        last_status = status_body.get("data", status_body)
        state = str(last_status.get("state", "")).lower()
        if state in ("ready", "online", "connected", "running"):
            return last_status
        if state in ("failed", "error", "stopped"):
            raise RuntimeError("Demo account could not start: " + json.dumps(last_status))

    raise RuntimeError(
        "Demo account is still starting. Last status: " + json.dumps(last_status)
    )


# --------------------------------------------------
# CANDLE ANALYSIS AND ATR RISK LEVELS
# --------------------------------------------------

def calculate_ema(values, period):
    if len(values) < period:
        return None
    multiplier = 2.0 / (period + 1.0)
    ema = sum(values[:period]) / period
    for value in values[period:]:
        ema = (value * multiplier) + (ema * (1.0 - multiplier))
    return ema


def candle_timestamp(candle):
    for key in ("time", "timestamp", "openTime", "timeMs"):
        value = candle.get(key)
        if value is not None:
            return str(value)
    return None


def calculate_atr(candles, period=ATR_PERIOD):
    if len(candles) < period + 1:
        return None
    true_ranges = []
    try:
        for index in range(1, len(candles)):
            current = candles[index]
            previous_close = float(candles[index - 1]["close"])
            high = float(current["high"])
            low = float(current["low"])
            true_ranges.append(max(
                high - low,
                abs(high - previous_close),
                abs(low - previous_close)
            ))
    except (KeyError, TypeError, ValueError):
        return None
    recent = true_ranges[-period:]
    if len(recent) < period:
        return None
    return sum(recent) / len(recent)


def analyse_candles(candles):
    if not isinstance(candles, list) or len(candles) < 30:
        return {"signal": "HOLD", "reason": "Not enough candle history"}

    # Ignore newest candle because it may still be forming.
    closed = candles[:-1]
    try:
        closes = [float(item["close"]) for item in closed]
    except (KeyError, TypeError, ValueError):
        return {"signal": "HOLD", "reason": "Candle data was incomplete"}

    if len(closes) < 25:
        return {"signal": "HOLD", "reason": "Not enough closed candles"}

    ema_fast = calculate_ema(closes[-40:], 9)
    ema_slow = calculate_ema(closes[-60:], 21)
    if ema_fast is None or ema_slow is None:
        return {"signal": "HOLD", "reason": "EMA calculation unavailable"}

    momentum = closes[-1] - closes[-6]
    if ema_fast > ema_slow and momentum > 0:
        signal = "BUY"
        reason = "Fast EMA is above slow EMA and recent momentum is positive"
    elif ema_fast < ema_slow and momentum < 0:
        signal = "SELL"
        reason = "Fast EMA is below slow EMA and recent momentum is negative"
    else:
        signal = "HOLD"
        reason = "Trend and short-term momentum do not agree"

    atr = calculate_atr(closed)
    latest_time = candle_timestamp(closed[-1])
    return {
        "signal": signal,
        "reason": reason,
        "last_closed_price": closes[-1],
        "ema_fast_9": round(ema_fast, 8),
        "ema_slow_21": round(ema_slow, 8),
        "momentum_5_bars": round(momentum, 8),
        "atr_14": atr,
        "last_closed_candle_time": latest_time,
        "closed_candles_used": len(closes)
    }


# --------------------------------------------------
# SCANNER
# --------------------------------------------------

def scan_synthetic_markets(account=None):
    account = account or get_fxapis_demo_account()
    account_id = str(account.get("id", ""))
    if not account_id:
        raise RuntimeError("fxapis did not return the demo account ID")

    broker_symbols = fxapis_get("/v1/accounts/" + account_id + "/symbols")
    if not isinstance(broker_symbols, list):
        raise RuntimeError("Unexpected broker symbols response")

    symbol_specs = {
        str(item.get("name", "")).upper(): item
        for item in broker_symbols if item.get("name")
    }
    available, skipped = [], []

    for symbol in SYNTHETIC_WATCHLIST:
        spec = symbol_specs.get(symbol.upper())
        if not spec:
            skipped.append({"symbol": symbol, "reason": "Not found in broker symbol list"})
            continue
        if spec.get("tradable") is not True:
            skipped.append({"symbol": symbol, "reason": "Broker reports symbol is not tradable"})
            continue
        available.append({
            "symbol": symbol,
            "volume_min": spec.get("volumeMin"),
            "volume_step": spec.get("volumeStep"),
            "volume_max": spec.get("volumeMax")
        })

    if not available:
        return {
            "account": FXAPIS_LOGIN, "server": FXAPIS_SERVER,
            "environment": "demo", "timeframe": SCAN_TIMEFRAME,
            "markets": [], "skipped": skipped,
            "message": "No watchlist symbols are currently broker-tradable."
        }

    quotes = fxapis_get(
        "/v1/accounts/" + account_id + "/quotes",
        {"symbols": ",".join(item["symbol"] for item in available)}
    )
    if not isinstance(quotes, list):
        raise RuntimeError("Unexpected broker quotes response")
    quote_by_symbol = {
        str(item.get("symbol", "")).upper(): item
        for item in quotes if item.get("symbol")
    }

    results = []
    for item in available:
        symbol = item["symbol"]
        quote = quote_by_symbol.get(symbol.upper())
        row = {
            "symbol": symbol, "tradable": True,
            "volume_min": item["volume_min"],
            "volume_step": item["volume_step"],
            "volume_max": item["volume_max"],
            "signal": "HOLD", "reason": "No usable quote yet",
            "market_open": None, "trade_mode": None,
            "bid": None, "ask": None, "spread": None,
            "quote_age_ms": None
        }
        if not quote:
            row["reason"] = "Broker returned no quote for this symbol"
            results.append(row)
            continue

        row.update({
            "market_open": quote.get("marketOpen"),
            "trade_mode": quote.get("tradeMode"),
            "bid": quote.get("bid"), "ask": quote.get("ask"),
            "spread": quote.get("spread"), "quote_age_ms": quote.get("ageMs"),
            "quote_status": quote.get("status"),
            "quote_time": quote.get("time")
        })

        if quote.get("status") != "ok":
            row["reason"] = "Quote status: " + str(quote.get("status"))
            results.append(row)
            continue
        if quote.get("marketOpen") is not True:
            row["reason"] = "Broker does not confirm market is open"
            results.append(row)
            continue
        if quote.get("tradeMode") != "full":
            row["reason"] = "Broker trade mode is not full"
            results.append(row)
            continue
        try:
            age_ms = float(quote.get("ageMs"))
            if age_ms > MAX_QUOTE_AGE_SECONDS * 1000:
                row["reason"] = "Quote is older than the freshness limit"
                results.append(row)
                continue
        except (TypeError, ValueError):
            row["reason"] = "Quote age could not be verified"
            results.append(row)
            continue

        candles_result = fxapis_get(
            "/v1/accounts/" + account_id + "/candles",
            {"symbol": symbol, "timeframe": SCAN_TIMEFRAME,
             "count": str(SCAN_CANDLE_COUNT)}
        )
        if not isinstance(candles_result, dict):
            row["reason"] = "Unexpected candle response"
            results.append(row)
            continue
        row.update(analyse_candles(candles_result.get("candles", [])))
        results.append(row)

    return {
        "account": FXAPIS_LOGIN, "server": FXAPIS_SERVER,
        "environment": "demo", "timeframe": SCAN_TIMEFRAME,
        "watchlist": SYNTHETIC_WATCHLIST, "markets": results,
        "skipped": skipped,
        "automatic_execution_enabled": AUTOMATIC_DEMO_EXECUTION_ENABLED,
        "real_money": False
    }


# --------------------------------------------------
# DEMO EXECUTION SAFETY AND ORDER SUBMISSION
# --------------------------------------------------

def decimal_text(value):
    return format(Decimal(str(value)).normalize(), "f")


def build_signal_key(account_id, row):
    candle_time = row.get("last_closed_candle_time")
    if not candle_time:
        raise RuntimeError("No stable closed-candle timestamp; refusing duplicate-unsafe order")
    raw = "|".join([
        str(account_id), row["symbol"], SCAN_TIMEFRAME,
        row["signal"], str(candle_time)
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_order_volume(spec):
    try:
        minimum = Decimal(str(spec.get("volume_min")))
        step = Decimal(str(spec.get("volume_step")))
        maximum = Decimal(str(spec.get("volume_max")))
    except (InvalidOperation, TypeError):
        raise RuntimeError("Broker volume limits are missing or invalid")

    volume = DEMO_ORDER_VOLUME
    if step <= 0 or volume < minimum or volume > maximum:
        raise RuntimeError("0.01 lot does not satisfy broker volume limits")
    if (volume - minimum) % step != 0:
        raise RuntimeError("0.01 lot does not match the broker volume step")
    return volume


def calculate_order_stops(row):
    try:
        atr = Decimal(str(row["atr_14"]))
        bid = Decimal(str(row["bid"]))
        ask = Decimal(str(row["ask"]))
    except (KeyError, InvalidOperation, TypeError):
        raise RuntimeError("ATR or current quote is unavailable")

    if atr <= 0 or bid <= 0 or ask <= 0 or ask < bid:
        raise RuntimeError("Invalid ATR or bid/ask quote")

    distance = atr * ATR_STOP_MULTIPLIER
    target_distance = atr * ATR_TARGET_MULTIPLIER

    if row["signal"] == "BUY":
        stop_loss = ask - distance
        take_profit = ask + target_distance
    elif row["signal"] == "SELL":
        stop_loss = bid + distance
        take_profit = bid - target_distance
    else:
        raise RuntimeError("HOLD signal cannot be submitted")

    if stop_loss <= 0 or take_profit <= 0:
        raise RuntimeError("Calculated stop-loss or take-profit is invalid")

    return decimal_text(stop_loss), decimal_text(take_profit)


def count_today_orders():
    midnight = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).isoformat()
    response = (
        supabase.table("broker_execution_log")
        .select("id,status,created_at")
        .eq("account_login", FXAPIS_LOGIN)
        .gte("created_at", midnight)
        .execute()
    )
    return len(response.data or [])


def execute_demo_signals(account, scan_result):
    if not AUTOMATIC_DEMO_EXECUTION_ENABLED:
        return {
            "enabled": False, "orders": [],
            "message": "Demo execution is OFF. Set ENABLE_DEMO_AUTO_TRADING=true in Render to enable."
        }
    if REAL_MONEY_EXECUTION_ENABLED:
        raise RuntimeError("Safety lock: real-money execution must remain disabled")
    if str(account.get("login")) != FXAPIS_LOGIN:
        raise RuntimeError("Safety lock: unexpected MT5 login")
    if account.get("server") != FXAPIS_SERVER or account.get("environment") != "demo":
        raise RuntimeError("Safety lock: account is not the approved Headway demo account")
    if not os.environ.get("FXAPIS_EXECUTION_API_KEY"):
        raise RuntimeError("FXAPIS_EXECUTION_API_KEY is missing")

    account_id = str(account["id"])
    symbols_response = fxapis_get("/v1/accounts/" + account_id + "/symbols")
    specs = {
        str(item.get("name", "")).upper(): item
        for item in (symbols_response or []) if item.get("name")
    }

    order_results = []
    for row in scan_result.get("markets", []):
        symbol = row.get("symbol")
        side = row.get("signal")
        if symbol not in EXECUTION_SYMBOLS or side not in ("BUY", "SELL"):
            continue
        if row.get("market_open") is not True or row.get("trade_mode") != "full":
            order_results.append({"symbol": symbol, "status": "skipped", "reason": "Market is not confirmed open for full trading"})
            continue
        try:
            if float(row.get("quote_age_ms")) > MAX_QUOTE_AGE_SECONDS * 1000:
                order_results.append({"symbol": symbol, "status": "skipped", "reason": "Quote is stale"})
                continue
        except (TypeError, ValueError):
            order_results.append({"symbol": symbol, "status": "skipped", "reason": "Quote freshness unavailable"})
            continue

        spec = specs.get(symbol.upper())
        if not spec or spec.get("tradable") is not True:
            order_results.append({"symbol": symbol, "status": "skipped", "reason": "Symbol not confirmed tradable"})
            continue

        try:
            volume = validate_order_volume({
                "volume_min": spec.get("volumeMin"),
                "volume_step": spec.get("volumeStep"),
                "volume_max": spec.get("volumeMax")
            })
            stop_loss, take_profit = calculate_order_stops(row)
            signal_key = build_signal_key(account_id, row)
            existing = get_broker_execution(signal_key)
            if existing:
                order_results.append({
                    "symbol": symbol, "status": "duplicate_skipped",
                    "reason": "This closed-candle signal already has an execution record",
                    "execution_status": existing.get("status")
                })
                continue

            # Count all attempts conservatively. If the database cannot verify
            # the daily count, the order is not sent.
            if count_today_orders() >= MAX_DEMO_ORDERS_PER_UTC_DAY:
                order_results.append({"symbol": symbol, "status": "daily_limit_reached"})
                break

            idempotency_key = str(uuid.uuid4())
            payload = {
                "symbol": symbol,
                "side": side.lower(),
                "volume": decimal_text(volume),
                "stopLoss": stop_loss,
                "takeProfit": take_profit,
                "comment": "TCNIMIS AutoTrader demo",
                "clientOrderId": "tcnimis-" + signal_key[:24]
            }
            record, created = create_broker_execution_intent(
                signal_key=signal_key,
                idempotency_key=idempotency_key,
                account_login=FXAPIS_LOGIN,
                symbol=symbol,
                side=side.lower(),
                volume=decimal_text(volume),
                request_payload=payload
            )
            if not created:
                order_results.append({"symbol": symbol, "status": "duplicate_skipped"})
                continue

            try:
                response_data = fxapis_post_execution(
                    "/v1/accounts/" + account_id + "/orders/market",
                    payload,
                    idempotency_key
                )
                state = str((response_data or {}).get("state", "accepted")).lower()
                final_status = "filled" if state == "filled" else "accepted"
                update_broker_execution(
                    signal_key, final_status,
                    response_payload=response_data or {}
                )
                order_results.append({
                    "symbol": symbol, "side": side,
                    "status": final_status,
                    "broker_response": response_data
                })
            except FxApiRequestError as error:
                # Never resubmit an unresolved order with a fresh key.
                if error.error_code == "ORDER_UNRESOLVED":
                    status = "unknown"
                elif error.error_code == "SEND_FAILED":
                    status = "send_failed"
                else:
                    status = "rejected"
                update_broker_execution(
                    signal_key, status,
                    response_payload=error.details or {},
                    error_message=str(error)
                )
                order_results.append({
                    "symbol": symbol, "side": side,
                    "status": status, "error": str(error),
                    "broker_error_code": error.error_code
                })
            except Exception as error:
                update_broker_execution(
                    signal_key, "unknown",
                    error_message=str(error)
                )
                order_results.append({
                    "symbol": symbol, "side": side,
                    "status": "unknown", "error": str(error),
                    "message": "Check broker positions and execution log before any retry."
                })
        except Exception as error:
            order_results.append({
                "symbol": symbol, "side": side,
                "status": "not_submitted", "error": str(error)
            })

    return {
        "enabled": True,
        "orders": order_results,
        "daily_order_limit": MAX_DEMO_ORDERS_PER_UTC_DAY,
        "max_volume_per_order": decimal_text(DEMO_ORDER_VOLUME),
        "real_money": False
    }


# --------------------------------------------------
# HOME AND DASHBOARD
# --------------------------------------------------

@app.route("/")
def home():
    return jsonify({
        "name": "TCNIMIS AutoTrader",
        "status": "running",
        "mode": "paper_trading_and_headway_demo",
        "broker_account": FXAPIS_LOGIN,
        "broker_server": FXAPIS_SERVER,
        "synthetic_market_scanner": True,
        "watchlist": SYNTHETIC_WATCHLIST,
        "automatic_demo_execution": AUTOMATIC_DEMO_EXECUTION_ENABLED,
        "real_money": False,
        "message": "Demo execution is controlled by ENABLE_DEMO_AUTO_TRADING."
    })


@app.route("/dashboard")
def dashboard():
    html = r"""
<!DOCTYPE html>
<html><head>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TCNIMIS AutoTrader</title>
<style>
body{margin:0;padding:18px;font-family:Arial,sans-serif;background:#0f172a;color:white}
h2{margin-bottom:5px}.muted{color:#94a3b8}
.panel{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:15px;margin:14px 0;overflow-x:auto}
.stats{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.stat{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:13px;min-width:0}
.stat small{color:#94a3b8}.stat strong{display:block;font-size:20px;margin-top:8px;overflow-wrap:anywhere}
input,button{width:100%;box-sizing:border-box;padding:14px;margin-top:10px;border-radius:8px}
input{background:white;color:#111827;border:0}button{background:#16a34a;color:white;border:0;font-weight:bold}
button:disabled{opacity:.5}.secondary{background:#334155}.blue{background:#2563eb}.orange{background:#c2410c}
table{width:100%;border-collapse:collapse;min-width:650px;font-size:13px}
th,td{text-align:left;padding:10px;border-bottom:1px solid #334155;white-space:nowrap}
th{color:#94a3b8}#status,#fxStatus,#scanStatus{white-space:pre-wrap;overflow-wrap:anywhere;color:#cbd5e1}
</style></head><body>
<h2>TCNIMIS AutoTrader</h2>
<p class="muted">Paper Trading + Headway MT5 Demo AutoTrader</p>
<div class="panel">
<strong>Account Authentication</strong>
<input id="engineKey" type="password" autocomplete="off" placeholder="Enter your private engine key">
<button onclick="loadDashboard()" id="loadButton">LOAD PAPER DASHBOARD</button>
<button onclick="runEngine()" id="runButton">RUN PAPER ENGINE</button>
<button onclick="loadFxAccount()" id="fxButton" class="blue">LOAD HEADWAY MT5 DEMO ACCOUNT</button>
<button onclick="loadInstruments()" id="instrumentButton" class="blue">CHECK BROKER INSTRUMENTS</button>
<button onclick="loadSymbols()" id="symbolButton" class="blue">CHECK BROKER SYMBOLS</button>
<button onclick="scanMarkets()" id="scanButton" class="orange">SCAN ALL 9 SYNTHETIC MARKETS</button>
<button onclick="runAutoCycle()" id="cycleButton" class="orange">RUN AUTO DEMO CYCLE</button>
<button onclick="loadDashboard()" class="secondary">REFRESH PAPER DATA</button>
<p id="status">Enter your private engine key.</p>
</div>
<div class="panel"><h3>Headway MT5 Demo Account</h3>
<p class="muted">Account 6343313 · Headway-Demo</p>
<div id="fxStatus">Not loaded.</div><div id="fxAccount"></div>
<h3>MT5 Open Positions</h3><div id="fxPositions">Not loaded.</div></div>
<div class="panel"><h3>Synthetic Market Scanner</h3>
<p class="muted">M5 analysis. The automatic cycle can submit demo orders only when enabled in Render.</p>
<div id="scanStatus">Not scanned yet.</div><div id="scanResults"></div><div id="scanSkipped"></div>
<h3>Execution Results</h3><div id="executionResults">No execution cycle yet.</div></div>
<div class="panel"><h3>Broker Instruments</h3><div id="fxInstruments">Not loaded.</div></div>
<div class="panel"><h3>Broker Symbols and Trading Limits</h3><div id="fxSymbols">Not loaded.</div></div>
<h3>Paper Account Overview</h3>
<div class="stats">
<div class="stat"><small>Account Equity</small><strong id="equity">--</strong></div>
<div class="stat"><small>Available Balance</small><strong id="balance">--</strong></div>
<div class="stat"><small>Allocated Capital</small><strong id="allocated">--</strong></div>
<div class="stat"><small>Unrealized P/L</small><strong id="pnl">--</strong></div></div>
<div class="panel"><h3>Paper Market Prices</h3><div id="prices" class="muted">Not loaded</div></div>
<div class="panel"><h3>Paper Open Positions</h3><div id="positions" class="muted">Not loaded</div></div>
<div class="panel"><h3>Paper Closed Trades</h3><div id="history" class="muted">Not loaded</div></div>
<p class="muted">Real-money execution is permanently disabled in this application. Demo signals are experimental and do not guarantee profit.</p>
<script>
let busy=false;
function money(v){return "$"+Number(v||0).toFixed(2)}
function esc(v){return String(v==null?"--":v).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]))}
function table(headers,rows){if(!rows||!rows.length)return "<p>No records available.</p>";let h="<table><thead><tr>";headers.forEach(x=>h+="<th>"+esc(x)+"</th>");h+="</tr></thead><tbody>";rows.forEach(r=>{h+="<tr>";r.forEach(v=>h+="<td>"+esc(v)+"</td>");h+="</tr>"});return h+"</tbody></table>"}
async function req(url,method="GET"){let key=document.getElementById("engineKey").value.trim();if(!key)throw Error("Enter your private engine key.");let r=await fetch(url,{method,headers:{"X-Engine-Key":key}});let d=await r.json();if(!r.ok)throw Error(d.error||d.message||"Request failed");return d}
function showPaper(d){document.getElementById("equity").textContent=money(d.account_equity);document.getElementById("balance").textContent=money(d.available_balance);document.getElementById("allocated").textContent=money(d.allocated_capital);let p=document.getElementById("pnl");p.textContent=money(d.unrealized_profit_loss);p.className=d.unrealized_profit_loss>=0?"positive":"negative";
document.getElementById("prices").innerHTML=table(["Asset","Price"],(d.prices||[]).map(x=>[x.symbol,money(x.price)]));
document.getElementById("positions").innerHTML=table(["Asset","Direction","Entry","Current","Stop Loss","Take Profit","P/L"],(d.open_positions||[]).map(x=>[x.symbol,x.direction,x.entry_price,x.current_price,x.stop_loss,x.take_profit,money(x.unrealized_profit_loss)]));
document.getElementById("history").innerHTML=table(["Asset","Direction","Entry","Exit","P/L","Reason"],(d.recent_closed_trades||[]).map(x=>[x.symbol,x.direction,x.entry_price,x.exit_price,money(x.profit_loss),x.exit_reason]))}
async function loadDashboard(){if(busy)return;busy=true;try{showPaper(await req("/dashboard-data"));document.getElementById("status").textContent="Paper dashboard updated."}catch(e){document.getElementById("status").textContent="Error: "+e.message}busy=false}
async function runEngine(){if(busy)return;if(!confirm("Run the paper engine? This can open simulated paper trades."))return;busy=true;try{await req("/paper-engine");showPaper(await req("/dashboard-data"));document.getElementById("status").textContent="Paper engine completed."}catch(e){document.getElementById("status").textContent="Error: "+e.message}busy=false}
async function loadFxAccount(){if(busy)return;busy=true;try{let d=await req("/fxapis/account"),a=d.account,f=d.figures;document.getElementById("fxStatus").textContent="Connected · "+a.state;document.getElementById("fxAccount").innerHTML=table(["Account Detail","Value"],[["Login",a.login],["Server",a.server],["Environment",a.environment],["State",a.state],["Currency",f.currency],["Balance",f.balance],["Equity",f.equity],["Margin",f.margin],["Free Margin",f.freeMargin],["Open Profit",f.profit],["Leverage",f.leverage],["Observed",f.observedAt]]);document.getElementById("fxPositions").innerHTML=table(["Symbol","Side","Volume","Open Price","Current Price","Stop Loss","Take Profit","Profit"],(d.positions||[]).map(p=>[p.symbol,p.side,p.volume,p.openPrice,p.currentPrice,p.stopLoss,p.takeProfit,p.profit]))}catch(e){document.getElementById("fxStatus").textContent="Error: "+e.message}busy=false}
async function loadInstruments(){if(busy)return;busy=true;try{let d=await req("/fxapis/instruments");document.getElementById("fxInstruments").innerHTML=table(["Instrument","Status","Broker Symbol"],(d.instruments||[]).map(x=>[x.instrument,x.status,x.symbol]))}catch(e){document.getElementById("fxInstruments").textContent="Error: "+e.message}busy=false}
async function loadSymbols(){if(busy)return;busy=true;try{let d=await req("/fxapis/symbols");document.getElementById("fxSymbols").innerHTML=table(["Symbol","Tradable","Minimum Volume","Volume Step","Maximum Volume"],(d.symbols||[]).map(x=>[x.name,x.tradable,x.volumeMin,x.volumeStep,x.volumeMax]))}catch(e){document.getElementById("fxSymbols").textContent="Error: "+e.message}busy=false}
function showScan(d){document.getElementById("scanStatus").textContent="Scan complete · "+d.environment+" · "+d.timeframe+" · "+(d.markets||[]).length+" symbols. Demo execution enabled: "+d.automatic_execution_enabled;document.getElementById("scanResults").innerHTML=table(["Symbol","Signal","Market Open","Trade Mode","Bid","Ask","Quote Age ms","ATR","Reason"],(d.markets||[]).map(x=>[x.symbol,x.signal,x.market_open,x.trade_mode,x.bid,x.ask,x.quote_age_ms,x.atr_14,x.reason]));document.getElementById("scanSkipped").innerHTML=d.skipped&&d.skipped.length?"<h4>Skipped symbols</h4>"+table(["Symbol","Reason"],d.skipped.map(x=>[x.symbol,x.reason])):""}
async function scanMarkets(){if(busy)return;busy=true;document.getElementById("scanStatus").textContent="Scanning symbols, quotes and M5 candles...";try{showScan(await req("/fxapis/scan"))}catch(e){document.getElementById("scanStatus").textContent="Scan error: "+e.message}busy=false}
async function runAutoCycle(){if(busy)return;if(!confirm("Run one Headway DEMO scan and execution cycle? It may submit 0.01-lot demo orders only if enabled in Render."))return;busy=true;document.getElementById("scanStatus").textContent="Waking demo account and running cycle...";try{let d=await req("/auto-trade-cycle","POST");showScan(d.scan);document.getElementById("executionResults").innerHTML=table(["Symbol","Side","Status","Reason / Error"],(d.execution.orders||[]).map(x=>[x.symbol,x.side,x.status,x.reason||x.error||x.execution_status||""]));document.getElementById("status").textContent=d.execution.enabled?"Demo cycle completed. Verify positions in MT5.":"Cycle completed in scan-only mode; demo execution is OFF."}catch(e){document.getElementById("scanStatus").textContent="Cycle error: "+e.message}busy=false}
</script></body></html>
"""
    return Response(html, mimetype="text/html")


# --------------------------------------------------
# AUTO DEMO CYCLE
# --------------------------------------------------

@app.route("/auto-trade-cycle", methods=["GET", "POST"])
def auto_trade_cycle():
    if not authorized():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    try:
        account = get_fxapis_demo_account()
        wake_status = wake_demo_account(account)
        # Re-read account after wake so current broker state is reflected.
        account = get_fxapis_demo_account()
        scan = scan_synthetic_markets(account)
        execution = execute_demo_signals(account, scan)
        return jsonify({
            "success": True,
            "account": FXAPIS_LOGIN,
            "server": FXAPIS_SERVER,
            "wake_status": wake_status,
            "scan": scan,
            "execution": execution,
            "real_money": False
        })
    except Exception as error:
        return jsonify({
            "success": False, "error": str(error),
            "automatic_demo_execution": AUTOMATIC_DEMO_EXECUTION_ENABLED,
            "real_money": False
        }), 502


# --------------------------------------------------
# READ-ONLY SYNTHETIC MARKET SCAN
# --------------------------------------------------

@app.route("/fxapis/scan")
def fxapis_scan():
    if not authorized():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    try:
        result = scan_synthetic_markets()
        result["success"] = True
        result["automatic_execution_enabled"] = AUTOMATIC_DEMO_EXECUTION_ENABLED
        return jsonify(result)
    except Exception as error:
        return jsonify({
            "success": False, "error": str(error),
            "automatic_demo_execution": AUTOMATIC_DEMO_EXECUTION_ENABLED,
            "real_money": False
        }), 502


# --------------------------------------------------
# PAPER DASHBOARD DATA
# --------------------------------------------------

@app.route("/dashboard-data")
def dashboard_data():
    if not authorized():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    try:
        account = get_paper_account()
        account_id = account["id"]
        market = get_market_data()
        prices = {item["symbol"]: float(item["price"]) for item in market["crypto"]}

        positions_response = (
            supabase.table("trading_positions").select("*")
            .eq("account_id", account_id).eq("status", "OPEN").execute()
        )
        history_response = (
            supabase.table("trading_positions").select("*")
            .eq("account_id", account_id).eq("status", "CLOSED")
            .order("closed_at", desc=True).limit(20).execute()
        )
        positions = positions_response.data or []
        history = history_response.data or []
        available_balance = float(account["available_balance"])
        allocated_capital = 0.0
        unrealized_pnl = 0.0
        open_positions = []

        for position in positions:
            symbol = position["symbol"]
            entry = float(position["entry_price"])
            quantity = float(position["quantity"])
            amount = float(position["trade_amount"])
            current = prices.get(symbol)
            allocated_capital += amount
            position_pnl = 0.0
            if current is not None:
                if position["direction"] == "BUY":
                    position_pnl = (current - entry) * quantity
                else:
                    position_pnl = (entry - current) * quantity
                unrealized_pnl += position_pnl
            open_positions.append({
                **position, "current_price": current,
                "unrealized_profit_loss": round(position_pnl, 2)
            })

        equity = available_balance + allocated_capital + unrealized_pnl
        return jsonify({
            "success": True, "mode": "paper_trading", "real_money": False,
            "trading_enabled": False,
            "starting_balance": float(account["starting_balance"]),
            "available_balance": round(available_balance, 2),
            "allocated_capital": round(allocated_capital, 2),
            "unrealized_profit_loss": round(unrealized_pnl, 2),
            "account_equity": round(equity, 2),
            "prices": [{"symbol": s, "price": p} for s, p in prices.items()],
            "open_positions": open_positions,
            "recent_closed_trades": history,
            "market_errors": market["errors"]
        })
    except Exception as error:
        return jsonify({"success": False, "error": str(error), "real_money": False}), 500


# --------------------------------------------------
# DEMO POSITION MONITORING
# --------------------------------------------------

@app.route("/fxapis/monitor", methods=["POST"])
def fxapis_monitor():
    if not authorized():
        return jsonify({
            "success": False,
            "error": "Unauthorized"
        }), 401

    try:
        account = get_fxapis_demo_account()

        result = monitor_demo_positions(
            account=account,
            fxapis_get=fxapis_get,
            supabase=supabase,
            account_login=FXAPIS_LOGIN
        )

        return jsonify(result), (
            200 if result.get("success") else 502
        )

    except Exception as error:
        return jsonify({
            "success": False,
            "error": str(error),
            "real_money": False
        }), 502

# --------------------------------------------------
# HEADWAY DEMO ACCOUNT MONITORING
# --------------------------------------------------

@app.route("/fxapis/account")
def fxapis_account():
    if not authorized():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    try:
        account = get_fxapis_demo_account()
        account_id = account["id"]
        figures = fxapis_get("/v1/accounts/" + account_id + "/figures")
        positions = fxapis_get("/v1/accounts/" + account_id + "/positions")
        if not isinstance(figures, dict) or not isinstance(positions, list):
            raise RuntimeError("Unexpected account monitoring response")
        return jsonify({
            "success": True, "provider": "fxapis",
            "account": {
                "id": account.get("id"), "login": account.get("login"),
                "server": account.get("server"), "state": account.get("state"),
                "environment": account.get("environment"),
                "currency": account.get("currency"),
                "leverage": account.get("leverage"),
                "margin_mode": account.get("marginMode")
            },
            "figures": figures, "positions": positions,
            "mode": "demo_account_monitoring", "real_money": False,
            "trading_enabled": False
        })
    except Exception as error:
        return jsonify({
            "success": False, "error": str(error),
            "real_money": False, "trading_enabled": False
        }), 502


# --------------------------------------------------
# BROKER INSTRUMENTS AND SYMBOLS - READ ONLY
# --------------------------------------------------

@app.route("/fxapis/instruments")
def fxapis_instruments():
    if not authorized():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    try:
        account = get_fxapis_demo_account()
        items = fxapis_get("/v1/accounts/" + account["id"] + "/instruments")
        if not isinstance(items, list):
            raise RuntimeError("Unexpected broker instruments response")
        return jsonify({
            "success": True, "account": FXAPIS_LOGIN,
            "server": FXAPIS_SERVER, "instruments": items, "real_money": False
        })
    except Exception as error:
        return jsonify({"success": False, "error": str(error), "real_money": False}), 502


@app.route("/fxapis/symbols")
def fxapis_symbols():
    if not authorized():
        return jsonify({"success": False, "error": "Unauthorized"}), 401
    try:
        account = get_fxapis_demo_account()
        items = fxapis_get("/v1/accounts/" + account["id"] + "/symbols")
        if not isinstance(items, list):
            raise RuntimeError("Unexpected broker symbols response")
        return jsonify({
            "success": True, "account": FXAPIS_LOGIN,
            "server": FXAPIS_SERVER, "symbols": items, "real_money": False
        })
    except Exception as error:
        return jsonify({"success": False, "error": str(error), "real_money": False}), 502


# --------------------------------------------------
# HEALTH, MARKET DATA, PAPER TEST AND PAPER ENGINE
# --------------------------------------------------

@app.route("/health")
def health():
    return jsonify({
        "healthy": True, "broker_connection": "fxapis_headway_demo",
        "synthetic_market_scanner": True,
        "automatic_demo_execution": AUTOMATIC_DEMO_EXECUTION_ENABLED,
        "real_money": False, "watchlist": SYNTHETIC_WATCHLIST
    })


@app.route("/market-data")
def market_data():
    try:
        return jsonify({"success": True, "trading_enabled": False, "data": get_market_data()})
    except Exception as error:
        return jsonify({"success": False, "error": str(error)}), 500


@app.route("/paper-test")
def paper_test():
    previous_price, entry_price, exit_price = 100.00, 101.00, 106.00
    signal = calculate_signal(previous_price, entry_price)
    trade, balance = open_paper_trade("BTCUSDT", signal, entry_price, INITIAL_BALANCE)
    if trade is None:
        return jsonify({"success": False, "error": "Could not open simulated trade"}), 400
    trade, pnl = check_paper_trade(trade, exit_price)
    return jsonify({
        "success": True, "mode": "paper_trading", "real_money": False,
        "initial_balance": INITIAL_BALANCE, "signal": signal,
        "trade": trade, "profit_loss": pnl,
        "simulated_balance": round(balance + pnl, 2)
    })


@app.route("/paper-engine")
def paper_engine():
    if not authorized():
        return jsonify({"success": False, "error": "Unauthorized", "real_money": False}), 401
    try:
        return jsonify(run_paper_engine())
    except Exception as error:
        return jsonify({"success": False, "error": str(error), "real_money": False}), 500


@app.route("/database-test")
def database_test():
    try:
        account = get_paper_account()
        return jsonify({
            "success": True, "database": "connected",
            "account_name": account["account_name"],
            "starting_balance": float(account["starting_balance"]),
            "available_balance": float(account["available_balance"]),
            "real_money": False
        })
    except Exception as error:
        return jsonify({
            "success": False, "database": "connection_failed",
            "error": str(error), "real_money": False
        }), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
