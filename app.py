
import os
import secrets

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


def authorized():
    supplied_key = request.headers.get("X-Engine-Key", "")
    expected_key = os.environ.get("TRADING_ENGINE_KEY", "")

    return bool(
        expected_key
        and secrets.compare_digest(supplied_key, expected_key)
    )


@app.route("/")
def home():
    return jsonify({
        "name": "TCNIMIS AutoTrader",
        "status": "running",
        "mode": "paper_trading",
        "markets": ["crypto", "forex"],
        "message": "Automated trading system initialized"
    })


@app.route("/dashboard")
def dashboard():
    html = """
    <!DOCTYPE html>
    <html>
    <head>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>TCNIMIS AutoTrader Dashboard</title>
        <style>
            body {
                margin: 0;
                padding: 18px;
                font-family: Arial, sans-serif;
                background: #0f172a;
                color: white;
            }
            h2 { margin-bottom: 5px; }
            .muted { color: #94a3b8; }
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
            .stat small { color: #94a3b8; }
            .stat strong {
                display: block;
                font-size: 20px;
                margin-top: 8px;
                overflow-wrap: anywhere;
            }
            input, button {
                width: 100%;
                box-sizing: border-box;
                padding: 14px;
                margin-top: 10px;
                border-radius: 8px;
            }
            input {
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
            button:disabled { opacity: 0.5; }
            .secondary { background: #334155; }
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
            th { color: #94a3b8; }
            .positive { color: #4ade80; }
            .negative { color: #f87171; }
            #status {
                white-space: pre-wrap;
                overflow-wrap: anywhere;
                color: #cbd5e1;
            }
        </style>
    </head>
    <body>
        <h2>TCNIMIS AutoTrader</h2>
        <p class="muted">Private Paper Trading Dashboard</p>

        <div class="panel">
            <strong>Account Authentication</strong>
            <input id="engineKey" type="password"
                   autocomplete="off"
                   placeholder="Enter your private engine key">
            <button onclick="loadDashboard()" id="loadButton">
                LOAD DASHBOARD
            </button>
            <button onclick="runEngine()" id="runButton">
                RUN PAPER ENGINE
            </button>
            <button onclick="loadDashboard()" class="secondary">
                REFRESH DATA
            </button>
            <p id="status">Enter your key to load your account.</p>
        </div>

        <h3>Account Overview</h3>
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
            <h3>Market Prices</h3>
            <div id="prices" class="muted">Not loaded</div>
        </div>

        <div class="panel">
            <h3>Open Positions</h3>
            <div id="positions" class="muted">Not loaded</div>
        </div>

        <div class="panel">
            <h3>Recent Closed Trades</h3>
            <div id="history" class="muted">Not loaded</div>
        </div>

        <p class="muted">
            Paper trading only. No broker connection. No real-money orders.
        </p>

        <script>
        let busy = false;

        function money(value) {
            return "$" + Number(value || 0).toFixed(2);
        }

        function makeTable(headers, rows) {
            if (!rows || rows.length === 0) {
                return "<p>No records available.</p>";
            }

            let html = "<table><thead><tr>";
            headers.forEach(h => html += "<th>" + h + "</th>");
            html += "</tr></thead><tbody>";

            rows.forEach(row => {
                html += "<tr>";
                row.forEach(value => {
                    const cell = document.createElement("span");
                    cell.textContent = value == null ? "--" : value;
                    html += "<td>" + cell.innerHTML + "</td>";
                });
                html += "</tr>";
            });

            html += "</tbody></table>";
            return html;
        }

        async function requestData(url) {
            const key = document.getElementById("engineKey").value.trim();

            if (!key) {
                throw new Error("Enter your private engine key.");
            }

            const response = await fetch(url, {
                method: "GET",
                headers: {"X-Engine-Key": key}
            });

            const data = await response.json();

            if (!response.ok) {
                throw new Error(data.error || "Request failed.");
            }

            return data;
        }

        async function loadDashboard() {
            if (busy) return;
            busy = true;

            const button = document.getElementById("loadButton");
            button.disabled = true;
            document.getElementById("status").textContent =
                "Loading account data...";

            try {
                const data = await requestData("/dashboard-data");

                document.getElementById("equity").textContent =
                    money(data.account_equity);

                document.getElementById("balance").textContent =
                    money(data.available_balance);

                document.getElementById("allocated").textContent =
                    money(data.allocated_capital);

                const pnl = document.getElementById("pnl");
                pnl.textContent = money(data.unrealized_profit_loss);
                pnl.className = data.unrealized_profit_loss >= 0
                    ? "positive" : "negative";

                document.getElementById("prices").innerHTML =
                    makeTable(
                        ["Asset", "Price"],
                        data.prices.map(p => [
                            p.symbol,
                            money(p.price)
                        ])
                    );

                document.getElementById("positions").innerHTML =
                    makeTable(
                        ["Asset", "Direction", "Entry", "Current",
                         "Stop Loss", "Take Profit", "P/L"],
                        data.open_positions.map(p => [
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
                        ["Asset", "Direction", "Entry", "Exit",
                         "P/L", "Reason"],
                        data.recent_closed_trades.map(p => [
                            p.symbol,
                            p.direction,
                            p.entry_price,
                            p.exit_price,
                            money(p.profit_loss),
                            p.exit_reason
                        ])
                    );

                document.getElementById("status").textContent =
                    "Dashboard updated. Paper trading only.";

            } catch (error) {
                document.getElementById("status").textContent =
                    "Error: " + error.message;
            }

            button.disabled = false;
            busy = false;
        }

        async function runEngine() {
            if (busy) return;
            busy = true;

            const button = document.getElementById("runButton");
            button.disabled = true;
            document.getElementById("status").textContent =
                "Running paper engine...";

            try {
                const result = await requestData("/paper-engine");

                document.getElementById("status").textContent =
                    "Engine completed successfully. Refreshing dashboard...";

                const data = await requestData("/dashboard-data");

                document.getElementById("equity").textContent =
                    money(data.account_equity);
                document.getElementById("balance").textContent =
                    money(data.available_balance);
                document.getElementById("allocated").textContent =
                    money(data.allocated_capital);

                const pnl = document.getElementById("pnl");
                pnl.textContent = money(data.unrealized_profit_loss);
                pnl.className = data.unrealized_profit_loss >= 0
                    ? "positive" : "negative";

                document.getElementById("prices").innerHTML =
                    makeTable(["Asset", "Price"], data.prices.map(p => [
                        p.symbol, money(p.price)
                    ]));

                document.getElementById("positions").innerHTML =
                    makeTable(
                        ["Asset", "Direction", "Entry", "Current",
                         "Stop Loss", "Take Profit", "P/L"],
                        data.open_positions.map(p => [
                            p.symbol, p.direction, p.entry_price,
                            p.current_price, p.stop_loss, p.take_profit,
                            money(p.unrealized_profit_loss)
                        ])
                    );

                document.getElementById("history").innerHTML =
                    makeTable(
                        ["Asset", "Direction", "Entry", "Exit",
                         "P/L", "Reason"],
                        data.recent_closed_trades.map(p => [
                            p.symbol, p.direction, p.entry_price,
                            p.exit_price, money(p.profit_loss),
                            p.exit_reason
                        ])
                    );

                document.getElementById("status").textContent =
                    "Engine completed. Dashboard refreshed.";

            } catch (error) {
                document.getElementById("status").textContent =
                    "Error: " + error.message;
            }

            button.disabled = false;
            busy = false;
        }
        </script>
    </body>
    </html>
    """
    return Response(html, mimetype="text/html")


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


@app.route("/health")
def health():
    return jsonify({
        "healthy": True,
        "trading_enabled": False,
        "real_money": False
    })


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
            balance + profit_loss, 2
        )
    })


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


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
