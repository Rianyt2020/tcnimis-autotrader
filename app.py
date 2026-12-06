import os
import secrets
import json
import uuid
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from flask import Flask, jsonify, request, Response

from market_data import get_market_data
from paper_trading import (
    calculate_signal,
    open_paper_trade,
    check_paper_trade,
    INITIAL_BALANCE
)
from paper_engine import run_paper_engine
from database import get_paper_account, supabase


app = Flask(__name__)

FXAPIS_BASE_URL = "https://api.fxapis.com"
FXAPIS_LOGIN = "6343313"
FXAPIS_SERVER = "Headway-Demo"

# Initial watchlist based on the synthetic symbols shown in the user's MT5 screenshot.
SYNTHETIC_WATCHLIST = [
    "CRASH_100",
    "CRASH_200",
    "STORM_200",
    "STORM_500",
    "TOT_100",
    "VOL_10",
    "VOL_20",
    "VOL_80",
    "VOL_88"
]

SCAN_TIMEFRAME = "M5"
SCAN_CANDLE_COUNT = 80
MAX_QUOTE_AGE_SECONDS = 60

# Broker execution is intentionally disabled while the scanner is validated.
AUTOMATIC_DEMO_EXECUTION_ENABLED = False
REAL_MONEY_EXECUTION_ENABLED = False


# --------------------------------------------------
# AUTHENTICATION
# --------------------------------------------------

def authorized():
    supplied_key = request.headers.get("X-Engine-Key", "")
    expected_key = os.environ.get("TRADING_ENGINE_KEY", "")
    return bool(
        expected_key
        and secrets.compare_digest(supplied_key, expected_key)
    )


# --------------------------------------------------
# FXAPIS READ CONNECTION
# --------------------------------------------------

def fxapis_get(path, query=None):
    api_key = os.environ.get("FXAPIS_API_KEY", "")
    if not api_key:
        raise RuntimeError(
            "FXAPIS_API_KEY is not configured in Render"
        )

    url = FXAPIS_BASE_URL + path
    if query:
        url += "?" + urlencode(query)

    req = Request(
        url,
        headers={
            "Authorization": "Bearer " + api_key,
            "Accept": "application/json"
        },
        method="GET"
    )

    try:
        with urlopen(req, timeout=45) as response:
            result = json.loads(response.read().decode("utf-8"))

        if "error" in result:
            error = result["error"]
            raise RuntimeError(
                error.get("message", "fxapis request failed")
            )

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
# VERIFY HEADWAY DEMO ACCOUNT
# --------------------------------------------------

def get_fxapis_demo_account():
    accounts = fxapis_get("/v1/accounts")

    if not isinstance(accounts, list):
        raise RuntimeError("Unexpected fxapis accounts response")

    for account in accounts:
        if (
            str(account.get("login")) == FXAPIS_LOGIN
            and account.get("server") == FXAPIS_SERVER
        ):
            if account.get("environment") != "demo":
                raise RuntimeError(
                    "Safety check failed: account is not marked demo"
                )
            return account

    raise RuntimeError("Headway demo account 6343313 was not found")


# --------------------------------------------------
# FXAPIS EXECUTION ERROR / HELPER
# Retained for controlled future demo testing.
# The scanner below never submits an order.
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
        raise RuntimeError(
            "FXAPIS_EXECUTION_API_KEY is not configured in Render"
        )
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
            raise RuntimeError(
                error.get("message", "fxapis execution failed")
            )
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
# SIMPLE, EXPLAINABLE CANDLE ANALYSIS
# Uses closed candles only; no claim of profitability.
# --------------------------------------------------

def calculate_ema(values, period):
    if len(values) < period:
        return None

    multiplier = 2.0 / (period + 1.0)
    ema = sum(values[:period]) / period

    for value in values[period:]:
        ema = (value * multiplier) + (ema * (1.0 - multiplier))

    return ema


def analyse_candles(candles):
    if not isinstance(candles, list) or len(candles) < 30:
        return {
            "signal": "HOLD",
            "reason": "Not enough candle history"
        }

    # The newest candle is still forming, so exclude it.
    closed = candles[:-1]
    closes = []

    try:
        closes = [float(item["close"]) for item in closed]
    except (KeyError, TypeError, ValueError):
        return {
            "signal": "HOLD",
            "reason": "Candle data was incomplete"
        }

    if len(closes) < 25:
        return {
            "signal": "HOLD",
            "reason": "Not enough closed candles"
        }

    ema_fast = calculate_ema(closes[-40:], 9)
    ema_slow = calculate_ema(closes[-60:], 21)

    if ema_fast is None or ema_slow is None:
        return {
            "signal": "HOLD",
            "reason": "EMA calculation unavailable"
        }

    recent_change = closes[-1] - closes[-6]
    price = closes[-1]

    if ema_fast > ema_slow and recent_change > 0:
        signal = "BUY"
        reason = "Fast EMA is above slow EMA and recent momentum is positive"
    elif ema_fast < ema_slow and recent_change < 0:
        signal = "SELL"
        reason = "Fast EMA is below slow EMA and recent momentum is negative"
    else:
        signal = "HOLD"
        reason = "Trend and short-term momentum do not agree"

    return {
        "signal": signal,
        "reason": reason,
        "last_closed_price": price,
        "ema_fast_9": round(ema_fast, 8),
        "ema_slow_21": round(ema_slow, 8),
        "momentum_5_bars": round(recent_change, 8),
        "closed_candles_used": len(closes)
    }


# --------------------------------------------------
# READ-ONLY MULTI-MARKET SCANNER
# --------------------------------------------------

def scan_synthetic_markets():
    account = get_fxapis_demo_account()
    account_id = str(account.get("id", ""))

    if not account_id:
        raise RuntimeError("fxapis did not return the demo account ID")

    # Confirm the broker's actual symbol catalogue and volume rules.
    broker_symbols = fxapis_get(
        "/v1/accounts/" + account_id + "/symbols"
    )

    if not isinstance(broker_symbols, list):
        raise RuntimeError("Unexpected broker symbols response")

    symbol_specs = {
        str(item.get("name", "")).upper(): item
        for item in broker_symbols
        if item.get("name")
    }

    available = []
    skipped = []

    for symbol in SYNTHETIC_WATCHLIST:
        spec = symbol_specs.get(symbol.upper())

        if not spec:
            skipped.append({
                "symbol": symbol,
                "reason": "Not found in this account's broker symbol list"
            })
            continue

        if spec.get("tradable") is not True:
            skipped.append({
                "symbol": symbol,
                "reason": "Broker reports this symbol is not tradable"
            })
            continue

        available.append({
            "symbol": symbol,
            "volume_min": spec.get("volumeMin"),
            "volume_step": spec.get("volumeStep"),
            "volume_max": spec.get("volumeMax")
        })

    if not available:
        return {
            "account": FXAPIS_LOGIN,
            "server": FXAPIS_SERVER,
            "environment": "demo",
            "timeframe": SCAN_TIMEFRAME,
            "markets": [],
            "skipped": skipped,
            "message": "No watchlist symbols are currently broker-tradable."
        }

    # fxapis supports up to 20 symbols in one quotes request.
    symbols_csv = ",".join(item["symbol"] for item in available)
    quotes = fxapis_get(
        "/v1/accounts/" + account_id + "/quotes",
        {"symbols": symbols_csv}
    )

    if not isinstance(quotes, list):
        raise RuntimeError("Unexpected broker quotes response")

    quote_by_symbol = {
        str(item.get("symbol", "")).upper(): item
        for item in quotes
        if item.get("symbol")
    }

    results = []

    for item in available:
        symbol = item["symbol"]
        quote = quote_by_symbol.get(symbol.upper())

        row = {
            "symbol": symbol,
            "tradable": True,
            "volume_min": item["volume_min"],
            "volume_step": item["volume_step"],
            "volume_max": item["volume_max"],
            "signal": "HOLD",
            "reason": "No usable quote yet",
            "market_open": None,
            "trade_mode": None,
            "bid": None,
            "ask": None,
            "spread": None,
            "quote_age_ms": None
        }

        if not quote:
            row["reason"] = "Broker returned no quote for this symbol"
            results.append(row)
            continue

        row["market_open"] = quote.get("marketOpen")
        row["trade_mode"] = quote.get("tradeMode")
        row["bid"] = quote.get("bid")
        row["ask"] = quote.get("ask")
        row["spread"] = quote.get("spread")
        row["quote_age_ms"] = quote.get("ageMs")

        if quote.get("status") != "ok":
            row["reason"] = "Quote status: " + str(quote.get("status"))
            results.append(row)
            continue

        if quote.get("marketOpen") is False:
            row["reason"] = "Broker reports market closed"
            results.append(row)
            continue

        if quote.get("tradeMode") not in (None, "full"):
            row["reason"] = "Broker trade mode: " + str(quote.get("tradeMode"))
            results.append(row)
            continue

        age_ms = quote.get("ageMs")
        if age_ms is not None:
            try:
                if float(age_ms) > MAX_QUOTE_AGE_SECONDS * 1000:
                    row["reason"] = "Quote is older than the freshness limit"
                    results.append(row)
                    continue
            except (TypeError, ValueError):
                row["reason"] = "Quote age could not be verified"
                results.append(row)
                continue

        # Fetch M5 candles individually. Keep the scan below the provider's
        # documented per-account read budget; do not loop continuously.
        candles_result = fxapis_get(
            "/v1/accounts/" + account_id + "/candles",
            {
                "symbol": symbol,
                "timeframe": SCAN_TIMEFRAME,
                "count": str(SCAN_CANDLE_COUNT)
            }
        )

        if not isinstance(candles_result, dict):
            row["reason"] = "Unexpected candle response"
            results.append(row)
            continue

        analysis = analyse_candles(candles_result.get("candles", []))
        row.update(analysis)
        row["quote_status"] = quote.get("status")
        row["quote_time"] = quote.get("time")
        results.append(row)

    return {
        "account": FXAPIS_LOGIN,
        "server": FXAPIS_SERVER,
        "environment": "demo",
        "timeframe": SCAN_TIMEFRAME,
        "watchlist": SYNTHETIC_WATCHLIST,
        "markets": results,
        "skipped": skipped,
        "automatic_execution": False,
        "real_money": False,
        "message": (
            "Read-only scan complete. Signals are experimental and do not "
            "place orders or guarantee profitable trades."
        )
    }


# --------------------------------------------------
# HOME
# --------------------------------------------------

@app.route("/")
def home():
    return jsonify({
        "name": "TCNIMIS AutoTrader",
        "status": "running",
        "mode": "paper_trading_and_demo_monitoring",
        "broker": "Headway",
        "broker_account": FXAPIS_LOGIN,
        "broker_server": FXAPIS_SERVER,
        "broker_monitoring": True,
        "synthetic_market_scanner": True,
        "watchlist": SYNTHETIC_WATCHLIST,
        "automatic_market_scanning": False,
        "automatic_demo_execution": False,
        "real_money": False,
        "trading_enabled": False,
        "message": (
            "Paper trading, Headway demo monitoring and a manually "
            "triggered read-only synthetic-market scan are available. "
            "No broker orders are placed by the scanner."
        )
    })


# --------------------------------------------------
# DASHBOARD
# --------------------------------------------------

@app.route("/dashboard")
def dashboard():
    html = """
    <!DOCTYPE html>
    <html>
    <head>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>TCNIMIS AutoTrader</title>
        <style>
            body { margin:0; padding:18px; font-family:Arial,sans-serif;
                   background:#0f172a; color:white; }
            h2 { margin-bottom:5px; }
            .muted { color:#94a3b8; }
            .panel { background:#1e293b; border:1px solid #334155;
                     border-radius:12px; padding:15px; margin:14px 0;
                     overflow-x:auto; }
            .stats { display:grid; grid-template-columns:1fr 1fr; gap:10px; }
            .stat { background:#1e293b; border:1px solid #334155;
                    border-radius:10px; padding:13px; min-width:0; }
            .stat small { color:#94a3b8; }
            .stat strong { display:block; font-size:20px; margin-top:8px;
                           overflow-wrap:anywhere; }
            input, button, select { width:100%; box-sizing:border-box;
                                    padding:14px; margin-top:10px;
                                    border-radius:8px; }
            input, select { background:white; color:#111827; border:0; }
            button { background:#16a34a; color:white; border:0;
                     font-weight:bold; }
            button:disabled { opacity:.5; }
            .secondary { background:#334155; }
            .blue { background:#2563eb; }
            .orange { background:#c2410c; }
            table { width:100%; border-collapse:collapse; min-width:650px;
                    font-size:13px; }
            th, td { text-align:left; padding:10px;
                     border-bottom:1px solid #334155; white-space:nowrap; }
            th { color:#94a3b8; }
            .positive { color:#4ade80; }
            .negative { color:#f87171; }
            #status,#fxStatus,#scanStatus { white-space:pre-wrap;
                                           overflow-wrap:anywhere;
                                           color:#cbd5e1; }
        </style>
    </head>
    <body>
        <h2>TCNIMIS AutoTrader</h2>
        <p class="muted">Paper Trading + Headway MT5 Demo Monitoring + Synthetic Scanner</p>

        <div class="panel">
            <strong>Account Authentication</strong>
            <input id="engineKey" type="password" autocomplete="off"
                   placeholder="Enter your private engine key">
            <button onclick="loadDashboard()" id="loadButton">LOAD PAPER DASHBOARD</button>
            <button onclick="runEngine()" id="runButton">RUN PAPER ENGINE</button>
            <button onclick="loadFxAccount()" id="fxButton" class="blue">
                LOAD HEADWAY MT5 DEMO ACCOUNT
            </button>
            <button onclick="loadInstruments()" id="instrumentButton" class="blue">
                CHECK BROKER INSTRUMENTS
            </button>
            <button onclick="loadSymbols()" id="symbolButton" class="blue">
                CHECK BROKER SYMBOLS
            </button>
            <button onclick="scanMarkets()" id="scanButton" class="orange">
                SCAN ALL 9 SYNTHETIC MARKETS
            </button>
            <button onclick="loadDashboard()" class="secondary">REFRESH PAPER DATA</button>
            <p id="status">Enter your private engine key.</p>
        </div>

        <div class="panel">
            <h3>Headway MT5 Demo Account</h3>
            <p class="muted">Account 6343313 · Headway-Demo</p>
            <div id="fxStatus">Not loaded.</div>
            <div id="fxAccount"></div>
            <h3>MT5 Open Positions</h3>
            <div id="fxPositions">Not loaded.</div>
        </div>

        <div class="panel">
            <h3>Synthetic Market Scanner</h3>
            <p class="muted">
                Read-only M5 analysis of the nine selected synthetic indices.
                This scanner does not open or close broker trades.
            </p>
            <div id="scanStatus">Not scanned yet.</div>
            <div id="scanResults"></div>
            <div id="scanSkipped"></div>
        </div>

        <div class="panel">
            <h3>Broker Instruments</h3>
            <div id="fxInstruments">Not loaded.</div>
        </div>

        <div class="panel">
            <h3>Broker Symbols and Trading Limits</h3>
            <div id="fxSymbols">Not loaded.</div>
        </div>

        <h3>Paper Account Overview</h3>
        <div class="stats">
            <div class="stat"><small>Account Equity</small><strong id="equity">--</strong></div>
            <div class="stat"><small>Available Balance</small><strong id="balance">--</strong></div>
            <div class="stat"><small>Allocated Capital</small><strong id="allocated">--</strong></div>
            <div class="stat"><small>Unrealized P/L</small><strong id="pnl">--</strong></div>
        </div>

        <div class="panel"><h3>Paper Market Prices</h3><div id="prices" class="muted">Not loaded</div></div>
        <div class="panel"><h3>Paper Open Positions</h3><div id="positions" class="muted">Not loaded</div></div>
        <div class="panel"><h3>Paper Closed Trades</h3><div id="history" class="muted">Not loaded</div></div>

        <p class="muted">
            Broker scanner is read-only. Automatic demo execution and real-money
            execution are disabled. Signals are experimental and are not a
            guarantee of profit.
        </p>

        <script>
        let busy = false;

        function money(value) {
            return "$" + Number(value || 0).toFixed(2);
        }

        function makeTable(headers, rows) {
            if (!rows || rows.length === 0) return "<p>No records available.</p>";
            let html = "<table><thead><tr>";
            headers.forEach(h => { html += "<th>" + escapeHtml(h) + "</th>"; });
            html += "</tr></thead><tbody>";
            rows.forEach(row => {
                html += "<tr>";
                row.forEach(value => {
                    html += "<td>" + escapeHtml(value == null ? "--" : value) + "</td>";
                });
                html += "</tr>";
            });
            return html + "</tbody></table>";
        }

        function escapeHtml(value) {
            return String(value).replace(/[&<>"']/g, c => ({
                "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"
            }[c]));
        }

        async function requestData(url) {
            const key = document.getElementById("engineKey").value.trim();
            if (!key) throw new Error("Enter your private engine key.");
            const response = await fetch(url, {
                method:"GET",
                headers:{"X-Engine-Key":key}
            });
            const data = await response.json();
            if (!response.ok) throw new Error(data.error || data.message || "Request failed.");
            return data;
        }

        function displayPaperData(data) {
            document.getElementById("equity").textContent = money(data.account_equity);
            document.getElementById("balance").textContent = money(data.available_balance);
            document.getElementById("allocated").textContent = money(data.allocated_capital);
            const pnl = document.getElementById("pnl");
            pnl.textContent = money(data.unrealized_profit_loss);
            pnl.className = data.unrealized_profit_loss >= 0 ? "positive" : "negative";
            document.getElementById("prices").innerHTML = makeTable(
                ["Asset","Price"], (data.prices || []).map(p => [p.symbol,money(p.price)])
            );
            document.getElementById("positions").innerHTML = makeTable(
                ["Asset","Direction","Entry","Current","Stop Loss","Take Profit","P/L"],
                (data.open_positions || []).map(p => [
                    p.symbol,p.direction,p.entry_price,p.current_price,p.stop_loss,
                    p.take_profit,money(p.unrealized_profit_loss)
                ])
            );
            document.getElementById("history").innerHTML = makeTable(
                ["Asset","Direction","Entry","Exit","P/L","Reason"],
                (data.recent_closed_trades || []).map(p => [
                    p.symbol,p.direction,p.entry_price,p.exit_price,
                    money(p.profit_loss),p.exit_reason
                ])
            );
        }

        async function loadDashboard() {
            if (busy) return;
            busy = true;
            const button = document.getElementById("loadButton");
            button.disabled = true;
            document.getElementById("status").textContent = "Loading paper account data...";
            try {
                const data = await requestData("/dashboard-data");
                displayPaperData(data);
                document.getElementById("status").textContent = "Paper dashboard updated.";
            } catch (error) {
                document.getElementById("status").textContent = "Error: " + error.message;
            }
            button.disabled = false;
            busy = false;
        }

        async function runEngine() {
            if (busy) return;
            if (!confirm("Run the paper engine? This can open simulated paper trades.")) return;
            busy = true;
            const button = document.getElementById("runButton");
            button.disabled = true;
            document.getElementById("status").textContent = "Running paper engine...";
            try {
                await requestData("/paper-engine");
                const data = await requestData("/dashboard-data");
                displayPaperData(data);
                document.getElementById("status").textContent =
                    "Paper engine completed. Dashboard refreshed.";
            } catch (error) {
                document.getElementById("status").textContent = "Error: " + error.message;
            }
            button.disabled = false;
            busy = false;
        }

        async function loadFxAccount() {
            if (busy) return;
            busy = true;
            const button = document.getElementById("fxButton");
            button.disabled = true;
            document.getElementById("fxStatus").textContent =
                "Reading Headway demo account...";
            try {
                const data = await requestData("/fxapis/account");
                const a = data.account;
                const f = data.figures;
                document.getElementById("fxStatus").textContent = "Connected · " + a.state;
                document.getElementById("fxAccount").innerHTML = makeTable(
                    ["Account Detail","Value"],
                    [
                        ["Login",a.login],["Server",a.server],["Environment",a.environment],
                        ["Connection State",a.state],["Currency",f.currency],
                        ["Balance",f.balance],["Equity",f.equity],["Margin",f.margin],
                        ["Free Margin",f.freeMargin],["Open Profit",f.profit],
                        ["Leverage",f.leverage],["Figures Observed",f.observedAt]
                    ]
                );
                document.getElementById("fxPositions").innerHTML = makeTable(
                    ["Symbol","Side","Volume","Open Price","Current Price","Stop Loss","Take Profit","Profit"],
                    (data.positions || []).map(p => [
                        p.symbol,p.side,p.volume,p.openPrice,p.currentPrice,
                        p.stopLoss,p.takeProfit,p.profit
                    ])
                );
            } catch (error) {
                document.getElementById("fxStatus").textContent = "fxapis error: " + error.message;
                document.getElementById("fxAccount").innerHTML = "";
                document.getElementById("fxPositions").innerHTML = "";
            }
            button.disabled = false;
            busy = false;
        }

        async function loadInstruments() {
            if (busy) return;
            busy = true;
            const button = document.getElementById("instrumentButton");
            button.disabled = true;
            document.getElementById("fxInstruments").textContent = "Loading broker instruments...";
            try {
                const data = await requestData("/fxapis/instruments");
                document.getElementById("fxInstruments").innerHTML = makeTable(
                    ["Instrument","Status","Broker Symbol"],
                    (data.instruments || []).map(item => [item.instrument,item.status,item.symbol])
                );
            } catch (error) {
                document.getElementById("fxInstruments").textContent = "Error: " + error.message;
            }
            button.disabled = false;
            busy = false;
        }

        async function loadSymbols() {
            if (busy) return;
            busy = true;
            const button = document.getElementById("symbolButton");
            button.disabled = true;
            document.getElementById("fxSymbols").textContent =
                "Loading broker symbols and trading limits...";
            try {
                const data = await requestData("/fxapis/symbols");
                document.getElementById("fxSymbols").innerHTML = makeTable(
                    ["Symbol","Tradable","Minimum Volume","Volume Step","Maximum Volume"],
                    (data.symbols || []).map(item => [
                        item.name,item.tradable,item.volumeMin,item.volumeStep,item.volumeMax
                    ])
                );
            } catch (error) {
                document.getElementById("fxSymbols").textContent = "Error: " + error.message;
            }
            button.disabled = false;
            busy = false;
        }

        async function scanMarkets() {
            if (busy) return;
            busy = true;
            const button = document.getElementById("scanButton");
            button.disabled = true;
            document.getElementById("scanStatus").textContent =
                "Checking broker symbols, quotes and M5 candles. This may take a little time...";
            document.getElementById("scanResults").innerHTML = "";
            document.getElementById("scanSkipped").innerHTML = "";
            try {
                const data = await requestData("/fxapis/scan");
                document.getElementById("scanStatus").textContent =
                    "Scan complete · " + data.environment + " · " + data.timeframe +
                    " · " + (data.markets || []).length + " supported watchlist symbols checked. " +
                    "No orders were placed.";
                document.getElementById("scanResults").innerHTML = makeTable(
                    ["Symbol","Signal","Market Open","Trade Mode","Bid","Ask","Quote Age ms","Reason"],
                    (data.markets || []).map(p => [
                        p.symbol,p.signal,p.market_open,p.trade_mode,p.bid,p.ask,
                        p.quote_age_ms,p.reason
                    ])
                );
                if (data.skipped && data.skipped.length) {
                    document.getElementById("scanSkipped").innerHTML =
                        "<h4>Skipped symbols</h4>" + makeTable(
                            ["Symbol","Reason"],
                            data.skipped.map(p => [p.symbol,p.reason])
                        );
                }
            } catch (error) {
                document.getElementById("scanStatus").textContent =
                    "Scan error: " + error.message +
                    ". If the account is in standby, load the demo account and try once more.";
            }
            button.disabled = false;
            busy = false;
        }
        </script>
    </body>
    </html>
    """
    return Response(html, mimetype="text/html")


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
        return jsonify(result)
    except Exception as error:
        return jsonify({
            "success": False,
            "error": str(error),
            "automatic_demo_execution": False,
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

        prices = {
            item["symbol"]: float(item["price"])
            for item in market["crypto"]
        }

        positions_response = (
            supabase.table("trading_positions")
            .select("*")
            .eq("account_id", account_id)
            .eq("status", "OPEN")
            .execute()
        )

        history_response = (
            supabase.table("trading_positions")
            .select("*")
            .eq("account_id", account_id)
            .eq("status", "CLOSED")
            .order("closed_at", desc=True)
            .limit(20)
            .execute()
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
                **position,
                "current_price": current,
                "unrealized_profit_loss": round(position_pnl, 2)
            })

        equity = available_balance + allocated_capital + unrealized_pnl

        return jsonify({
            "success": True,
            "mode": "paper_trading",
            "real_money": False,
            "trading_enabled": False,
            "starting_balance": float(account["starting_balance"]),
            "available_balance": round(available_balance, 2),
            "allocated_capital": round(allocated_capital, 2),
            "unrealized_profit_loss": round(unrealized_pnl, 2),
            "account_equity": round(equity, 2),
            "prices": [
                {"symbol": symbol, "price": price}
                for symbol, price in prices.items()
            ],
            "open_positions": open_positions,
            "recent_closed_trades": history,
            "market_errors": market["errors"]
        })

    except Exception as error:
        return jsonify({
            "success": False,
            "error": str(error),
            "real_money": False
        }), 500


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
        figures_result = fxapis_get(
            "/v1/accounts/" + account_id + "/figures"
        )
        positions_result = fxapis_get(
            "/v1/accounts/" + account_id + "/positions"
        )

        if not isinstance(figures_result, dict):
            raise RuntimeError("Unexpected account figures response")
        if not isinstance(positions_result, list):
            raise RuntimeError("Unexpected positions response")

        return jsonify({
            "success": True,
            "provider": "fxapis",
            "account": {
                "id": account.get("id"),
                "login": account.get("login"),
                "server": account.get("server"),
                "state": account.get("state"),
                "environment": account.get("environment"),
                "currency": account.get("currency"),
                "leverage": account.get("leverage"),
                "margin_mode": account.get("marginMode")
            },
            "figures": figures_result,
            "positions": positions_result,
            "mode": "demo_account_monitoring",
            "real_money": False,
            "trading_enabled": False
        })
    except Exception as error:
        return jsonify({
            "success": False,
            "error": str(error),
            "real_money": False,
            "trading_enabled": False
        }), 502


# --------------------------------------------------
# BROKER INSTRUMENT MAPPING - READ ONLY
# --------------------------------------------------

@app.route("/fxapis/instruments")
def fxapis_instruments():
    if not authorized():
        return jsonify({"success": False, "error": "Unauthorized"}), 401

    try:
        account = get_fxapis_demo_account()
        account_id = account["id"]
        instruments = fxapis_get(
            "/v1/accounts/" + account_id + "/instruments"
        )
        if not isinstance(instruments, list):
            raise RuntimeError("Unexpected broker instruments response")

        return jsonify({
            "success": True,
            "account": FXAPIS_LOGIN,
            "server": FXAPIS_SERVER,
            "instruments": instruments,
            "real_money": False,
            "trading_enabled": False
        })
    except Exception as error:
        return jsonify({
            "success": False,
            "error": str(error),
            "real_money": False
        }), 502


# --------------------------------------------------
# BROKER SYMBOLS AND VOLUME LIMITS - READ ONLY
# --------------------------------------------------

@app.route("/fxapis/symbols")
def fxapis_symbols():
    if not authorized():
        return jsonify({"success": False, "error": "Unauthorized"}), 401

    try:
        account = get_fxapis_demo_account()
        account_id = account["id"]
        symbols = fxapis_get(
            "/v1/accounts/" + account_id + "/symbols"
        )
        if not isinstance(symbols, list):
            raise RuntimeError("Unexpected broker symbols response")

        return jsonify({
            "success": True,
            "account": FXAPIS_LOGIN,
            "server": FXAPIS_SERVER,
            "symbols": symbols,
            "real_money": False,
            "trading_enabled": False
        })
    except Exception as error:
        return jsonify({
            "success": False,
            "error": str(error),
            "real_money": False
        }), 502


# --------------------------------------------------
# HEALTH CHECK
# --------------------------------------------------

@app.route("/health")
def health():
    return jsonify({
        "healthy": True,
        "trading_enabled": False,
        "real_money": False,
        "broker_connection": "fxapis_headway_demo",
        "synthetic_market_scanner": True,
        "automatic_demo_execution": False,
        "watchlist": SYNTHETIC_WATCHLIST
    })


# --------------------------------------------------
# MARKET DATA
# --------------------------------------------------

@app.route("/market-data")
def market_data():
    try:
        data = get_market_data()
        return jsonify({
            "success": True,
            "trading_enabled": False,
            "data": data
        })
    except Exception as error:
        return jsonify({
            "success": False,
            "error": str(error)
        }), 500


# --------------------------------------------------
# PAPER TRADING TEST
# --------------------------------------------------

@app.route("/paper-test")
def paper_test():
    previous_price = 100.00
    entry_price = 101.00
    exit_price = 106.00

    signal = calculate_signal(previous_price, entry_price)
    trade, balance = open_paper_trade(
        "BTCUSDT", signal, entry_price, INITIAL_BALANCE
    )

    if trade is None:
        return jsonify({
            "success": False,
            "error": "Could not open simulated trade"
        }), 400

    trade, profit_loss = check_paper_trade(trade, exit_price)

    return jsonify({
        "success": True,
        "mode": "paper_trading",
        "real_money": False,
        "initial_balance": INITIAL_BALANCE,
        "signal": signal,
        "trade": trade,
        "profit_loss": profit_loss,
        "simulated_balance": round(balance + profit_loss, 2)
    })


# --------------------------------------------------
# PAPER ENGINE
# --------------------------------------------------

@app.route("/paper-engine")
def paper_engine():
    if not authorized():
        return jsonify({
            "success": False,
            "error": "Unauthorized",
            "real_money": False
        }), 401

    try:
        result = run_paper_engine()
        return jsonify(result)
    except Exception as error:
        return jsonify({
            "success": False,
            "error": str(error),
            "real_money": False
        }), 500


# --------------------------------------------------
# DATABASE TEST
# --------------------------------------------------

@app.route("/database-test")
def database_test():
    try:
        account = get_paper_account()
        return jsonify({
            "success": True,
            "database": "connected",
            "account_name": account["account_name"],
            "starting_balance": float(account["starting_balance"]),
            "available_balance": float(account["available_balance"]),
            "real_money": False
        })
    except Exception as error:
        return jsonify({
            "success": False,
            "database": "connection_failed",
            "error": str(error),
            "real_money": False
        }), 500


# --------------------------------------------------
# START APPLICATION
# --------------------------------------------------

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
