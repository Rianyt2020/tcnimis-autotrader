
from flask import Flask, jsonify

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

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
