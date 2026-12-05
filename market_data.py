
import json
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError


BINANCE_URL = "https://data-api.binance.vision/api/v3/ticker/price"

FOREX_URL = "https://api.frankfurter.dev/v2/rate"


def fetch_json(url):
    request = Request(
        url,
        headers={"User-Agent": "TCNIMIS-AutoTrader/1.0"}
    )

    with urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def get_crypto_price(symbol):
    symbol = symbol.upper()

    data = fetch_json(
        BINANCE_URL + "?symbol=" + symbol
    )

    return {
        "market": "crypto",
        "symbol": data["symbol"],
        "price": float(data["price"]),
        "source": "Binance",
        "status": "success"
    }


def get_forex_rate(base, quote):
    base = base.upper()
    quote = quote.upper()

    data = fetch_json(
        FOREX_URL + "/" + base + "/" + quote
    )

    return {
        "market": "forex",
        "pair": base + "/" + quote,
        "rate": float(data["rate"]),
        "date": data["date"],
        "source": "Frankfurter ECB reference rate",
        "status": "success"
    }


def get_market_data():
    results = {
        "crypto": [],
        "forex": [],
        "errors": []
    }

    crypto_symbols = [
        "BTCUSDT",
        "ETHUSDT",
        "BNBUSDT",
        "SOLUSDT"
    ]

    forex_pairs = [
        ("EUR", "USD"),
        ("GBP", "USD"),
        ("USD", "JPY")
    ]

    for symbol in crypto_symbols:
        try:
            results["crypto"].append(
                get_crypto_price(symbol)
            )
        except Exception as error:
            results["errors"].append({
                "symbol": symbol,
                "error": str(error)
            })

    for base, quote in forex_pairs:
        try:
            results["forex"].append(
                get_forex_rate(base, quote)
            )
        except Exception as error:
            results["errors"].append({
                "pair": base + "/" + quote,
                "error": str(error)
            })

    return results
