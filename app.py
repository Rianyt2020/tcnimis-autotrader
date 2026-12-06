
import os
import secrets

from flask import Flask, jsonify, request
from market_data import get_market_data

from paper_trading import (
    calculate_signal,
    open_paper_trade,
    check_paper_trade,
    INITIAL_BALANCE
)

from paper_engine import run_paper_engine
from database import get_paper_account

app = Flask(__name__)


@app.route("/")
def home():
    return jsonify({
        "name": "TCNIMIS AutoTrader",
        "status": "running",
        "mode": "paper_trading",
        "markets": ["crypto", "forex"],
        "message": "Automated trading system initialized"
    })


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
    supplied_key = request.headers.get("X-Engine-Key", "")
    expected_key = os.environ.get("TRADING_ENGINE_KEY", "")

    if not expected_key or not secrets.compare_digest(
        supplied_key, expected_key
    ):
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
