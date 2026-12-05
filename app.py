
from flask import Flask, jsonify
from market_data import get_market_data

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


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
