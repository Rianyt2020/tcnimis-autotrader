
import os
import secrets
import json
import uuid

from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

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

DEMO_TEST_SYMBOL = "EURUSD"
DEMO_TEST_VOLUME = "0.01"


# --------------------------------------------------
# AUTHENTICATION
# --------------------------------------------------

def authorized():

    supplied_key = request.headers.get(
        "X-Engine-Key", ""
    )

    expected_key = os.environ.get(
        "TRADING_ENGINE_KEY", ""
    )

    return bool(
        expected_key
        and secrets.compare_digest(
            supplied_key,
            expected_key
        )
    )


# --------------------------------------------------
# FXAPIS READ CONNECTION
# --------------------------------------------------

def fxapis_get(path):

    api_key = os.environ.get(
        "FXAPIS_API_KEY", ""
    )

    if not api_key:
        raise RuntimeError(
            "FXAPIS_API_KEY is not configured in Render"
        )

    req = Request(
        FXAPIS_BASE_URL + path,
        headers={
            "Authorization": "Bearer " + api_key,
            "Accept": "application/json"
        },
        method="GET"
    )

    try:

        with urlopen(req, timeout=30) as response:

            result = json.loads(
                response.read().decode("utf-8")
            )

        if "error" in result:

            error = result["error"]

            raise RuntimeError(
                error.get(
                    "message",
                    "fxapis request failed"
                )
            )

        return result.get("data")

    except HTTPError as error:

        try:

            details = json.loads(
                error.read().decode("utf-8")
            )

            message = details.get(
                "error", {}
            ).get(
                "message",
                "fxapis request failed"
            )

        except Exception:

            message = (
                "fxapis HTTP error: "
                + str(error.code)
            )

        raise RuntimeError(message)

    except URLError:

        raise RuntimeError(
            "Could not connect to fxapis"
        )

    except json.JSONDecodeError:

        raise RuntimeError(
            "fxapis returned invalid JSON"
        )


# --------------------------------------------------
# VERIFY HEADWAY DEMO ACCOUNT
# --------------------------------------------------

def get_fxapis_demo_account():

    accounts = fxapis_get("/v1/accounts")

    if not isinstance(accounts, list):

        raise RuntimeError(
            "Unexpected fxapis accounts response"
        )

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

    raise RuntimeError(
        "Headway demo account 6343313 was not found"
    )


# --------------------------------------------------
# FXAPIS EXECUTION ERROR
# --------------------------------------------------

class FxApiRequestError(RuntimeError):

    def __init__(
        self,
        message,
        status_code,
        error_code=None,
        details=None
    ):

        super().__init__(message)

        self.status_code = status_code
        self.error_code = error_code
        self.details = details


# --------------------------------------------------
# FXAPIS ORDER EXECUTION
# Uses separate execution key
# --------------------------------------------------

def fxapis_post_execution(
    path,
    payload,
    idempotency_key
):

    api_key = os.environ.get(
        "FXAPIS_EXECUTION_API_KEY", ""
    )

    if not api_key:

        raise RuntimeError(
            "FXAPIS_EXECUTION_API_KEY is not configured in Render"
        )

    if not idempotency_key:

        raise RuntimeError(
            "A unique idempotency key is required"
        )

    req = Request(
        FXAPIS_BASE_URL + path,

        data=json.dumps(
            payload
        ).encode("utf-8"),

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

            result = json.loads(
                response.read().decode("utf-8")
            )

        if "error" in result:

            error = result["error"]

            raise RuntimeError(
                error.get(
                    "message",
                    "fxapis execution failed"
                )
            )

        return result.get("data")

    except HTTPError as error:

        try:

            details = json.loads(
                error.read().decode("utf-8")
            )

            api_error = details.get(
                "error", {}
            )

            raise FxApiRequestError(
                api_error.get(
                    "message",
                    "fxapis execution failed"
                ),
                error.code,
                api_error.get("code"),
                api_error.get("details")
            )

        except json.JSONDecodeError:

            raise RuntimeError(
                "fxapis HTTP error: "
                + str(error.code)
            )

    except URLError:

        raise RuntimeError(
            "Could not connect to fxapis"
        )

    except json.JSONDecodeError:

        raise RuntimeError(
            "fxapis returned invalid JSON"
        )


# --------------------------------------------------
# HOME
# --------------------------------------------------

@app.route("/")
def home():

    return jsonify({

        "name": "TCNIMIS AutoTrader",

        "status": "running",

        "mode": "paper_trading_and_demo_execution",

        "broker": "Headway",

        "broker_account": FXAPIS_LOGIN,

        "broker_server": FXAPIS_SERVER,

        "broker_monitoring": True,

        "demo_order_endpoint": True,

        "automatic_market_scanning": False,

        "real_money": False,

        "trading_enabled": False,

        "message": (
            "Paper trading and protected Headway demo "
            "order testing are available. Automatic "
            "market scanning is not enabled yet."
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

        <meta name="viewport"
        content="width=device-width, initial-scale=1">

        <title>TCNIMIS AutoTrader</title>

        <style>

            body {
                margin: 0;
                padding: 18px;
                font-family: Arial, sans-serif;
                background: #0f172a;
                color: white;
            }

            h2 {
                margin-bottom: 5px;
            }

            .muted {
                color: #94a3b8;
            }

            .panel {
                background: #1e293b;
                border: 1px solid #334155;
                border-radius: 12px;
                padding: 15px;
                margin: 14px 0;
                overflow-x: auto;
            }

            .stats {
                display: grid;
                grid-template-columns: 1fr 1fr;
                gap: 10px;
            }

            .stat {
                background: #1e293b;
                border: 1px solid #334155;
                border-radius: 10px;
                padding: 13px;
                min-width: 0;
            }

            .stat small {
                color: #94a3b8;
            }

            .stat strong {
                display: block;
                font-size: 20px;
                margin-top: 8px;
                overflow-wrap: anywhere;
            }

            input, button, select {
                width: 100%;
                box-sizing: border-box;
                padding: 14px;
                margin-top: 10px;
                border-radius: 8px;
            }

            input, select {
                background: white;
                color: #111827;
                border: 0;
            }

            button {
                background: #16a34a;
                color: white;
                border: 0;
                font-weight: bold;
            }

            button:disabled {
                opacity: 0.5;
            }

            .secondary {
                background: #334155;
            }

            .blue {
                background: #2563eb;
            }

            .orange {
                background: #c2410c;
            }

            table {
                width: 100%;
                border-collapse: collapse;
                min-width: 650px;
                font-size: 13px;
            }

            th, td {
                text-align: left;
                padding: 10px;
                border-bottom: 1px solid #334155;
                white-space: nowrap;
            }

            th {
                color: #94a3b8;
            }

            .positive {
                color: #4ade80;
            }

            .negative {
                color: #f87171;
            }

            #status, #fxStatus, #orderStatus {
                white-space: pre-wrap;
                overflow-wrap: anywhere;
                color: #cbd5e1;
            }

        </style>

    </head>

    <body>

        <h2>TCNIMIS AutoTrader</h2>

        <p class="muted">
            Paper Trading + Headway MT5 Demo Execution
        </p>


        <div class="panel">

            <strong>Account Authentication</strong>

            <input
                id="engineKey"
                type="password"
                autocomplete="off"
                placeholder="Enter your private engine key"
            >

            <button onclick="loadDashboard()" id="loadButton">
                LOAD PAPER DASHBOARD
            </button>

            <button onclick="runEngine()" id="runButton">
                RUN PAPER ENGINE
            </button>

            <button
                onclick="loadFxAccount()"
                id="fxButton"
                class="blue"
            >
                LOAD HEADWAY MT5 DEMO ACCOUNT
            </button>

            <button
                onclick="loadInstruments()"
                id="instrumentButton"
                class="blue"
            >
                CHECK BROKER INSTRUMENTS
            </button>

            <button
                onclick="loadSymbols()"
                id="symbolButton"
                class="blue"
            >
                CHECK BROKER SYMBOLS
            </button>

            <button
                onclick="loadDashboard()"
                class="secondary"
            >
                REFRESH PAPER DATA
            </button>

            <p id="status">
                Enter your private engine key.
            </p>

        </div>


        <div class="panel">

            <h3>Headway MT5 Demo Account</h3>

            <p class="muted">
                Account 6343313 · Headway-Demo
            </p>

            <div id="fxStatus">
                Not loaded.
            </div>

            <div id="fxAccount"></div>

            <h3>MT5 Open Positions</h3>

            <div id="fxPositions">
                Not loaded.
            </div>

        </div>


        <div class="panel">

            <h3>Controlled Demo Order Test</h3>

            <p class="muted">
                Headway demo account 6343313.
                EURUSD only. Fixed volume 0.01 lots.
                One order per day according to your API key limit.
            </p>

            <select id="demoSide">

                <option value="buy">
                    BUY EURUSD
                </option>

                <option value="sell">
                    SELL EURUSD
                </option>

            </select>

            <button
                id="demoOrderButton"
                class="orange"
                onclick="placeDemoOrder()"
            >
                PLACE ONE DEMO ORDER
            </button>

            <p id="orderStatus">
                No order submitted.
            </p>

        </div>


        <div class="panel">

            <h3>Broker Instruments</h3>

            <div id="fxInstruments">
                Not loaded.
            </div>

        </div>


        <div class="panel">

            <h3>Broker Symbols and Trading Limits</h3>

            <div id="fxSymbols">
                Not loaded.
            </div>

        </div>


        <h3>Paper Account Overview</h3>

        <div class="stats">

            <div class="stat">
                <small>Account Equity</small>
                <strong id="equity">--</strong>
            </div>

            <div class="stat">
                <small>Available Balance</small>
                <strong id="balance">--</strong>
            </div>

            <div class="stat">
                <small>Allocated Capital</small>
                <strong id="allocated">--</strong>
            </div>

            <div class="stat">
                <small>Unrealized P/L</small>
                <strong id="pnl">--</strong>
            </div>

        </div>


        <div class="panel">

            <h3>Paper Market Prices</h3>

            <div id="prices" class="muted">
                Not loaded
            </div>

        </div>


        <div class="panel">

            <h3>Paper Open Positions</h3>

            <div id="positions" class="muted">
                Not loaded
            </div>

        </div>


        <div class="panel">

            <h3>Paper Closed Trades</h3>

            <div id="history" class="muted">
                Not loaded
            </div>

        </div>


        <p class="muted">
            Paper trading is separate from broker trading.
            Demo execution is restricted by the server and API key.
            Automatic all-market scanning is not enabled yet.
        </p>


        <script>

        let busy = false;
        let orderBusy = false;
        let demoOrderKey = null;


        function money(value) {

            return "$" + Number(value || 0).toFixed(2);

        }


        function makeTable(headers, rows) {

            if (!rows || rows.length === 0) {

                return "<p>No records available.</p>";

            }

            let html = "<table><thead><tr>";

            headers.forEach(h => {

                html += "<th>" + h + "</th>";

            });

            html += "</tr></thead><tbody>";

            rows.forEach(row => {

                html += "<tr>";

                row.forEach(value => {

                    const cell =
                        document.createElement("span");

                    cell.textContent =
                        value == null ? "--" : value;

                    html += "<td>" + cell.innerHTML + "</td>";

                });

                html += "</tr>";

            });

            html += "</tbody></table>";

            return html;

        }


        async function requestData(url) {

            const key = document
                .getElementById("engineKey")
                .value.trim();

            if (!key) {

                throw new Error(
                    "Enter your private engine key."
                );

            }

            const response = await fetch(url, {

                method: "GET",

                headers: {
                    "X-Engine-Key": key
                }

            });

            const data = await response.json();

            if (!response.ok) {

                throw new Error(
                    data.error ||
                    data.message ||
                    "Request failed."
                );

            }

            return data;

        }


        function displayPaperData(data) {

            document.getElementById("equity").textContent =
                money(data.account_equity);

            document.getElementById("balance").textContent =
                money(data.available_balance);

            document.getElementById("allocated").textContent =
                money(data.allocated_capital);

            const pnl =
                document.getElementById("pnl");

            pnl.textContent =
                money(data.unrealized_profit_loss);

            pnl.className =
                data.unrealized_profit_loss >= 0
                    ? "positive"
                    : "negative";


            document.getElementById("prices").innerHTML =
                makeTable(
                    ["Asset", "Price"],
                    (data.prices || []).map(p => [
                        p.symbol,
                        money(p.price)
                    ])
                );


            document.getElementById("positions").innerHTML =
                makeTable(
                    [
                        "Asset",
                        "Direction",
                        "Entry",
                        "Current",
                        "Stop Loss",
                        "Take Profit",
                        "P/L"
                    ],
                    (data.open_positions || []).map(p => [
                        p.symbol,
                        p.direction,
                        p.entry_price,
                        p.current_price,
                        p.stop_loss,
                        p.take_profit,
                        money(p.unrealized_profit_loss)
                    ])
                );


            document.getElementById("history").innerHTML =
                makeTable(
                    [
                        "Asset",
                        "Direction",
                        "Entry",
                        "Exit",
                        "P/L",
                        "Reason"
                    ],
                    (data.recent_closed_trades || []).map(p => [
                        p.symbol,
                        p.direction,
                        p.entry_price,
                        p.exit_price,
                        money(p.profit_loss),
                        p.exit_reason
                    ])
                );

        }


        async function loadDashboard() {

            if (busy) return;

            busy = true;

            const button =
                document.getElementById("loadButton");

            button.disabled = true;

            document.getElementById("status").textContent =
                "Loading paper account data...";

            try {

                const data =
                    await requestData("/dashboard-data");

                displayPaperData(data);

                document.getElementById("status").textContent =
                    "Paper dashboard updated.";

            } catch (error) {

                document.getElementById("status").textContent =
                    "Error: " + error.message;

            }

            button.disabled = false;
            busy = false;

        }


        async function runEngine() {

            if (busy) return;

            if (!confirm(
                "Run the paper engine? This can open simulated paper trades."
            )) {
                return;
            }

            busy = true;

            const button =
                document.getElementById("runButton");

            button.disabled = true;

            document.getElementById("status").textContent =
                "Running paper engine...";

            try {

                await requestData("/paper-engine");

                const data =
                    await requestData("/dashboard-data");

                displayPaperData(data);

                document.getElementById("status").textContent =
                    "Paper engine completed. Dashboard refreshed.";

            } catch (error) {

                document.getElementById("status").textContent =
                    "Error: " + error.message;

            }

            button.disabled = false;
            busy = false;

        }


        async function loadFxAccount() {

            if (busy) return;

            busy = true;

            const button =
                document.getElementById("fxButton");

            button.disabled = true;

            document.getElementById("fxStatus").textContent =
                "Connecting to fxapis and reading Headway demo account...";

            try {

                const data =
                    await requestData("/fxapis/account");

                const a = data.account;
                const f = data.figures;

                document.getElementById("fxStatus").textContent =
                    "Connected · " + a.state;

                document.getElementById("fxAccount").innerHTML =
                    makeTable(
                        ["Account Detail", "Value"],
                        [
                            ["Login", a.login],
                            ["Server", a.server],
                            ["Environment", a.environment],
                            ["Connection State", a.state],
                            ["Currency", f.currency],
                            ["Balance", f.balance],
                            ["Equity", f.equity],
                            ["Margin", f.margin],
                            ["Free Margin", f.freeMargin],
                            ["Open Profit", f.profit],
                            ["Leverage", f.leverage],
                            ["Figures Observed", f.observedAt]
                        ]
                    );


                const positions = data.positions || [];

                document.getElementById("fxPositions").innerHTML =
                    makeTable(
                        [
                            "Symbol",
                            "Side",
                            "Volume",
                            "Open Price",
                            "Current Price",
                            "Stop Loss",
                            "Take Profit",
                            "Profit"
                        ],
                        positions.map(p => [
                            p.symbol,
                            p.side,
                            p.volume,
                            p.openPrice,
                            p.currentPrice,
                            p.stopLoss,
                            p.takeProfit,
                            p.profit
                        ])
                    );

            } catch (error) {

                document.getElementById("fxStatus").textContent =
                    "fxapis error: " + error.message;

                document.getElementById("fxAccount").innerHTML = "";
                document.getElementById("fxPositions").innerHTML = "";

            }

            button.disabled = false;
            busy = false;

        }


        async function loadInstruments() {

            if (busy) return;

            busy = true;

            const button =
                document.getElementById("instrumentButton");

            button.disabled = true;

            document.getElementById("fxInstruments").textContent =
                "Loading broker instruments...";

            try {

                const data =
                    await requestData("/fxapis/instruments");

                const instruments = data.instruments || [];

                document.getElementById("fxInstruments").innerHTML =
                    makeTable(
                        ["Instrument", "Status", "Broker Symbol"],
                        instruments.map(item => [
                            item.instrument,
                            item.status,
                            item.symbol
                        ])
                    );

            } catch (error) {

                document.getElementById("fxInstruments").textContent =
                    "Error: " + error.message;

            }

            button.disabled = false;
            busy = false;

        }


        async function loadSymbols() {

            if (busy) return;

            busy = true;

            const button =
                document.getElementById("symbolButton");

            button.disabled = true;

            document.getElementById("fxSymbols").textContent =
                "Loading broker symbols and trading limits...";

            try {

                const data =
                    await requestData("/fxapis/symbols");

                const symbols = data.symbols || [];

                document.getElementById("fxSymbols").innerHTML =
                    makeTable(
                        [
                            "Symbol",
                            "Tradable",
                            "Minimum Volume",
                            "Volume Step",
                            "Maximum Volume"
                        ],
                        symbols.map(item => [
                            item.name,
                            item.tradable,
                            item.volumeMin,
                            item.volumeStep,
                            item.volumeMax
                        ])
                    );

            } catch (error) {

                document.getElementById("fxSymbols").textContent =
                    "Error: " + error.message;

            }

            button.disabled = false;
            busy = false;

        }


        function createIdempotencyKey() {

            if (
                window.crypto &&
                typeof window.crypto.randomUUID === "function"
            ) {

                return window.crypto.randomUUID();

            }

            const bytes = new Uint8Array(16);

            window.crypto.getRandomValues(bytes);

            return Array.from(bytes)
                .map(b => b.toString(16).padStart(2, "0"))
                .join("");

        }


        async function placeDemoOrder() {

            if (orderBusy) return;

            const side =
                document.getElementById("demoSide").value;

            const confirmed = confirm(
                "Confirm ONE " + side.toUpperCase() +
                " EURUSD order of 0.01 lots on Headway DEMO account 6343313? " +
                "This test order has no attached stop-loss or take-profit."
            );

            if (!confirmed) return;

            const key = document
                .getElementById("engineKey")
                .value.trim();

            if (!key) {

                alert("Enter your private dashboard engine key.");

                return;

            }

            if (!demoOrderKey) {

                demoOrderKey = createIdempotencyKey();

            }

            orderBusy = true;

            const button =
                document.getElementById("demoOrderButton");

            button.disabled = true;

            document.getElementById("orderStatus").textContent =
                "Sending one demo order. Please wait. Do not retry.";

            try {

                const response = await fetch(
                    "/fxapis/demo-order",
                    {
                        method: "POST",

                        headers: {
                            "Content-Type": "application/json",
                            "X-Engine-Key": key,
                            "Idempotency-Key": demoOrderKey
                        },

                        body: JSON.stringify({
                            symbol: "EURUSD",
                            side: side
                        })
                    }
                );

                const data = await response.json();

                document.getElementById("orderStatus").textContent =
                    JSON.stringify(data, null, 2);

                if (data.success) {

                    button.textContent =
                        "ORDER REQUEST ACCEPTED";

                    button.disabled = true;

                    document.getElementById("orderStatus").textContent +=
                        "\\n\\nRefresh Headway MT5 account positions to verify execution.";

                } else if (
                    data.error_code === "ORDER_UNRESOLVED"
                ) {

                    button.disabled = true;

                    document.getElementById("orderStatus").textContent +=
                        "\\n\\nOrder outcome is unresolved. Do not submit another order. Check fxapis order status first.";

                } else {

                    button.disabled = false;

                }

            } catch (error) {

                document.getElementById("orderStatus").textContent =
                    "Connection problem. The order outcome is unknown. " +
                    "Do not submit another order until its status is checked.";

                button.disabled = true;

            }

            orderBusy = false;

        }

        </script>

    </body>
    </html>
    """

    return Response(
        html,
        mimetype="text/html"
    )


# --------------------------------------------------
# DEMO ORDER EXECUTION
# --------------------------------------------------

@app.route("/fxapis/demo-order", methods=["POST"])
def fxapis_demo_order():

    if not authorized():

        return jsonify({
            "success": False,
            "error": "Unauthorized"
        }), 401

    try:

        payload = request.get_json(
            silent=True
        ) or {}

        symbol = str(
            payload.get("symbol", "")
        ).upper()

        side = str(
            payload.get("side", "")
        ).lower()

        if symbol != DEMO_TEST_SYMBOL:

            return jsonify({
                "success": False,
                "error": "Initial test is restricted to EURUSD."
            }), 400

        if side not in ("buy", "sell"):

            return jsonify({
                "success": False,
                "error": "Side must be buy or sell."
            }), 400

        idempotency_key = request.headers.get(
            "Idempotency-Key", ""
        ).strip()

        if (
            not idempotency_key
            or len(idempotency_key) > 128
        ):

            return jsonify({
                "success": False,
                "error": "A valid idempotency key is required."
            }), 400

        # Verify the exact Headway demo account.
        account = get_fxapis_demo_account()

        if (
            str(account.get("login")) != FXAPIS_LOGIN
            or account.get("server") != FXAPIS_SERVER
            or account.get("environment") != "demo"
        ):

            raise RuntimeError(
                "Safety check failed. Headway demo account not verified."
            )

        account_id = str(
            account.get("id", "")
        )

        if not account_id:

            raise RuntimeError(
                "fxapis did not return the demo account ID."
            )

        # Confirm the broker reports EURUSD as tradable.
        symbols = fxapis_get(
            "/v1/accounts/" + account_id + "/symbols"
        )

        if not isinstance(symbols, list):

            raise RuntimeError(
                "Could not verify broker symbol specifications."
            )

        eurusd = None

        for item in symbols:

            if str(item.get("name", "")).upper() == "EURUSD":

                eurusd = item
                break

        if not eurusd:

            raise RuntimeError(
                "EURUSD was not found in the broker symbol list."
            )

        if eurusd.get("tradable") is not True:

            raise RuntimeError(
                "Broker reports EURUSD is not tradable."
            )

        # Check the broker's minimum and volume step.
        minimum = float(
            eurusd.get("volumeMin", 0)
        )

        step = float(
            eurusd.get("volumeStep", 0)
        )

        maximum = float(
            eurusd.get("volumeMax", 0)
        )

        volume = float(DEMO_TEST_VOLUME)

        if (
            volume < minimum
            or volume > maximum
            or step <= 0
        ):

            raise RuntimeError(
                "0.01 lots does not meet the broker's volume limits."
            )

        # Fixed order volume. Never trust a browser-supplied volume.
        order_payload = {
            "symbol": DEMO_TEST_SYMBOL,
            "side": side,
            "volume": DEMO_TEST_VOLUME
        }

        # Use the unique key supplied by the browser.
        result = fxapis_post_execution(
            "/v1/accounts/" + account_id + "/orders/market",
            order_payload,
            idempotency_key
        )

        return jsonify({

            "success": True,

            "message": (
                "fxapis accepted the demo order request. "
                "Verify the executed position in MT5."
            ),

            "account": FXAPIS_LOGIN,

            "server": FXAPIS_SERVER,

            "environment": "demo",

            "symbol": DEMO_TEST_SYMBOL,

            "side": side,

            "volume": DEMO_TEST_VOLUME,

            "order": result,

            "real_money": False

        }), 200

    except FxApiRequestError as error:

        return jsonify({

            "success": False,

            "error": str(error),

            "error_code": error.error_code,

            "details": error.details,

            "real_money": False

        }), error.status_code

    except Exception as error:

        return jsonify({

            "success": False,

            "error": str(error),

            "real_money": False

        }), 502


# --------------------------------------------------
# PAPER DASHBOARD DATA
# --------------------------------------------------

@app.route("/dashboard-data")
def dashboard_data():

    if not authorized():

        return jsonify({
            "success": False,
            "error": "Unauthorized"
        }), 401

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

        available_balance = float(
            account["available_balance"]
        )

        allocated_capital = 0.0

        unrealized_pnl = 0.0

        open_positions = []

        for position in positions:

            symbol = position["symbol"]

            entry = float(
                position["entry_price"]
            )

            quantity = float(
                position["quantity"]
            )

            amount = float(
                position["trade_amount"]
            )

            current = prices.get(symbol)

            allocated_capital += amount

            position_pnl = 0.0

            if current is not None:

                if position["direction"] == "BUY":

                    position_pnl = (
                        current - entry
                    ) * quantity

                else:

                    position_pnl = (
                        entry - current
                    ) * quantity

                unrealized_pnl += position_pnl

            open_positions.append({

                **position,

                "current_price": current,

                "unrealized_profit_loss": round(
                    position_pnl,
                    2
                )

            })

        equity = (
            available_balance
            + allocated_capital
            + unrealized_pnl
        )

        return jsonify({

            "success": True,

            "mode": "paper_trading",

            "real_money": False,

            "trading_enabled": False,

            "starting_balance": float(
                account["starting_balance"]
            ),

            "available_balance": round(
                available_balance,
                2
            ),

            "allocated_capital": round(
                allocated_capital,
                2
            ),

            "unrealized_profit_loss": round(
                unrealized_pnl,
                2
            ),

            "account_equity": round(
                equity,
                2
            ),

            "prices": [
                {
                    "symbol": symbol,
                    "price": price
                }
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

        return jsonify({
            "success": False,
            "error": "Unauthorized"
        }), 401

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

            raise RuntimeError(
                "Unexpected account figures response"
            )

        if not isinstance(positions_result, list):

            raise RuntimeError(
                "Unexpected positions response"
            )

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
# BROKER INSTRUMENT MAPPING
# READ ONLY
# --------------------------------------------------

@app.route("/fxapis/instruments")
def fxapis_instruments():

    if not authorized():

        return jsonify({
            "success": False,
            "error": "Unauthorized"
        }), 401

    try:

        account = get_fxapis_demo_account()

        account_id = account["id"]

        instruments = fxapis_get(
            "/v1/accounts/" + account_id + "/instruments"
        )

        if not isinstance(instruments, list):

            raise RuntimeError(
                "Unexpected broker instruments response"
            )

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
# BROKER SYMBOLS AND VOLUME LIMITS
# READ ONLY
# --------------------------------------------------

@app.route("/fxapis/symbols")
def fxapis_symbols():

    if not authorized():

        return jsonify({
            "success": False,
            "error": "Unauthorized"
        }), 401

    try:

        account = get_fxapis_demo_account()

        account_id = account["id"]

        symbols = fxapis_get(
            "/v1/accounts/" + account_id + "/symbols"
        )

        if not isinstance(symbols, list):

            raise RuntimeError(
                "Unexpected broker symbols response"
            )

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

        "demo_order_endpoint": True,

        "automatic_market_scanning": False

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

    signal = calculate_signal(
        previous_price,
        entry_price
    )

    trade, balance = open_paper_trade(
        "BTCUSDT",
        signal,
        entry_price,
        INITIAL_BALANCE
    )

    if trade is None:

        return jsonify({

            "success": False,

            "error": "Could not open simulated trade"

        }), 400

    trade, profit_loss = check_paper_trade(
        trade,
        exit_price
    )

    return jsonify({

        "success": True,

        "mode": "paper_trading",

        "real_money": False,

        "initial_balance": INITIAL_BALANCE,

        "signal": signal,

        "trade": trade,

        "profit_loss": profit_loss,

        "simulated_balance": round(
            balance + profit_loss,
            2
        )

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

            "starting_balance": float(
                account["starting_balance"]
            ),

            "available_balance": float(
                account["available_balance"]
            ),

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

    app.run(
        host="0.0.0.0",
        port=5000
    )
