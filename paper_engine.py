
from market_data import get_market_data
from paper_trading import (
    calculate_signal,
    open_paper_trade,
    check_paper_trade,
    INITIAL_BALANCE,
    TRADE_AMOUNT
)

# Temporary in-memory paper-trading account
balance = INITIAL_BALANCE
previous_prices = {}
open_trades = {}
trade_history = []


def run_paper_engine():
    global balance

    market = get_market_data()
    results = []

    current_prices = {
        item["symbol"]: float(item["price"])
        for item in market["crypto"]
    }

    for item in market["crypto"]:
        symbol = item["symbol"]
        price = float(item["price"])

        if price <= 0:
            continue

        previous = previous_prices.get(symbol)

        # Check an existing simulated trade
        if symbol in open_trades:
            trade, profit_loss = check_paper_trade(
                open_trades[symbol],
                price
            )

            if trade["status"] == "CLOSED":
                balance += TRADE_AMOUNT + profit_loss

                trade_history.append(trade)
                del open_trades[symbol]

                results.append({
                    "symbol": symbol,
                    "action": "CLOSED",
                    "reason": trade["exit_reason"],
                    "profit_loss": profit_loss
                })

            else:
                results.append({
                    "symbol": symbol,
                    "action": "HOLDING",
                    "current_price": price
                })

            previous_prices[symbol] = price
            continue

        # First observation: save price, wait for another reading
        if previous is None:
            previous_prices[symbol] = price

            results.append({
                "symbol": symbol,
                "action": "WAITING_FOR_NEXT_PRICE",
                "price": price
            })
            continue

        signal = calculate_signal(previous, price)

        if signal == "HOLD":
            results.append({
                "symbol": symbol,
                "action": "HOLD",
                "price": price
            })

        elif balance >= TRADE_AMOUNT:
            trade, _ = open_paper_trade(
                symbol,
                signal,
                price,
                balance
            )

            if trade:
                balance -= TRADE_AMOUNT
                open_trades[symbol] = trade

                results.append({
                    "symbol": symbol,
                    "action": "OPENED",
                    "direction": signal,
                    "entry_price": price,
                    "stop_loss": trade["stop_loss"],
                    "take_profit": trade["take_profit"]
                })

        else:
            results.append({
                "symbol": symbol,
                "action": "INSUFFICIENT_VIRTUAL_BALANCE"
            })

        previous_prices[symbol] = price

    # Calculate unrealized profit/loss
    unrealized_profit_loss = 0.0

    for symbol, trade in open_trades.items():
        current_price = current_prices.get(symbol)

        if current_price is None:
            continue

        if trade["direction"] == "BUY":
            pnl = (
                current_price - trade["entry_price"]
            ) * trade["quantity"]
        else:
            pnl = (
                trade["entry_price"] - current_price
            ) * trade["quantity"]

        unrealized_profit_loss += pnl

    # Calculate allocated capital
    allocated_capital = sum(
        trade["trade_amount"]
        for trade in open_trades.values()
    )

    # Calculate total account equity
    account_equity = (
        balance
        + allocated_capital
        + unrealized_profit_loss
    )

    return {
        "success": True,
        "mode": "paper_trading",
        "real_money": False,
        "trading_enabled": False,
        "starting_balance": INITIAL_BALANCE,
        "available_balance": round(balance, 2),
        "allocated_capital": round(allocated_capital, 2),
        "unrealized_profit_loss": round(
            unrealized_profit_loss, 2
        ),
        "account_equity": round(account_equity, 2),
        "open_positions": list(open_trades.values()),
        "recent_closed_trades": trade_history[-20:],
        "market_results": results,
        "market_errors": market["errors"],
        "forex_status": "Reference rates only; no forex trades"
    }
