
INITIAL_BALANCE = 1000.00

# Virtual trading settings
TRADE_AMOUNT = 100.00
STOP_LOSS_PERCENT = 0.02
TAKE_PROFIT_PERCENT = 0.04


def calculate_signal(previous_price, current_price):
    if current_price > previous_price:
        return "BUY"
    elif current_price < previous_price:
        return "SELL"
    return "HOLD"


def open_paper_trade(symbol, signal, price, balance):
    if signal == "HOLD":
        return None, balance

    if balance < TRADE_AMOUNT:
        return None, balance

    if price <= 0:
        return None, balance

    quantity = TRADE_AMOUNT / price

    if signal == "BUY":
        stop_loss = price * (1 - STOP_LOSS_PERCENT)
        take_profit = price * (1 + TAKE_PROFIT_PERCENT)
    else:
        stop_loss = price * (1 + STOP_LOSS_PERCENT)
        take_profit = price * (1 - TAKE_PROFIT_PERCENT)

    trade = {
        "symbol": symbol,
        "direction": signal,
        "entry_price": price,
        "quantity": quantity,
        "trade_amount": TRADE_AMOUNT,
        "stop_loss": round(stop_loss, 8),
        "take_profit": round(take_profit, 8),
        "status": "OPEN"
    }

    return trade, balance


def check_paper_trade(trade, current_price):
    if not trade or trade["status"] != "OPEN":
        return trade, 0.0

    if current_price <= 0:
        return trade, 0.0

    direction = trade["direction"]
    exit_reason = None

    if direction == "BUY":
        if current_price <= trade["stop_loss"]:
            exit_reason = "STOP_LOSS"
        elif current_price >= trade["take_profit"]:
            exit_reason = "TAKE_PROFIT"
    else:
        if current_price >= trade["stop_loss"]:
            exit_reason = "STOP_LOSS"
        elif current_price <= trade["take_profit"]:
            exit_reason = "TAKE_PROFIT"

    if exit_reason is None:
        return trade, 0.0

    if direction == "BUY":
        profit_loss = (
            current_price - trade["entry_price"]
        ) * trade["quantity"]
    else:
        profit_loss = (
            trade["entry_price"] - current_price
        ) * trade["quantity"]

    trade["status"] = "CLOSED"
    trade["exit_price"] = current_price
    trade["exit_reason"] = exit_reason
    trade["profit_loss"] = round(profit_loss, 2)

    return trade, round(profit_loss, 2)
