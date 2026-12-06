
from market_data import get_market_data
from paper_trading import (
    calculate_signal,
    open_paper_trade,
    check_paper_trade,
    INITIAL_BALANCE,
    TRADE_AMOUNT
)
from database import supabase, get_paper_account


def to_float(value):
    return float(value) if value is not None else 0.0


def run_paper_engine():
    # Retrieve the persistent account from Supabase
    account = get_paper_account()
    account_id = account["id"]
    balance = to_float(account["available_balance"])

    # Retrieve all open positions for this account
    positions_response = (
        supabase.table("trading_positions")
        .select("*")
        .eq("account_id", account_id)
        .eq("status", "OPEN")
        .execute()
    )

    open_positions = {
        position["symbol"]: position
        for position in positions_response.data
    }

    market = get_market_data()
    results = []

    current_prices = {
        item["symbol"]: to_float(item["price"])
        for item in market["crypto"]
    }

    for item in market["crypto"]:
        symbol = item["symbol"]
        price = to_float(item["price"])

        if price <= 0:
            continue

        # Check an existing database position
        if symbol in open_positions:
            position = open_positions[symbol]

            trade = dict(position)
            trade["entry_price"] = to_float(trade["entry_price"])
            trade["quantity"] = to_float(trade["quantity"])
            trade["trade_amount"] = to_float(trade["trade_amount"])
            trade["stop_loss"] = to_float(trade["stop_loss"])
            trade["take_profit"] = to_float(trade["take_profit"])

            trade, profit_loss = check_paper_trade(
                trade,
                price
            )

            if trade["status"] == "CLOSED":
                balance += trade["trade_amount"] + profit_loss

                supabase.table("trading_positions").update({
                    "status": "CLOSED",
                    "exit_price": price,
                    "profit_loss": profit_loss,
                    "exit_reason": trade["exit_reason"],
                    "closed_at": "now()"
                }).eq("id", position["id"]).execute()

                open_positions.pop(symbol)

                results.append({
                    "symbol": symbol,
                    "action": "CLOSED",
                    "reason": trade["exit_reason"],
                    "profit_loss": round(profit_loss, 2)
                })

            else:
                results.append({
                    "symbol": symbol,
                    "action": "HOLDING",
                    "current_price": price
                })

            supabase.table("trading_signals").insert({
                "symbol": symbol,
                "signal": "HOLDING",
                "market_price": price
            }).execute()

            continue

        # Retrieve the previous saved market price
        previous_response = (
            supabase.table("trading_signals")
            .select("market_price")
            .eq("symbol", symbol)
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )

        if not previous_response.data:
            supabase.table("trading_signals").insert({
                "symbol": symbol,
                "signal": "WAITING_FOR_NEXT_PRICE",
                "market_price": price
            }).execute()

            results.append({
                "symbol": symbol,
                "action": "WAITING_FOR_NEXT_PRICE",
                "price": price
            })
            continue

        previous_price = to_float(
            previous_response.data[0]["market_price"]
        )

        signal = calculate_signal(previous_price, price)

        # Save the new signal and market price
        supabase.table("trading_signals").insert({
            "symbol": symbol,
            "signal": signal,
            "market_price": price
        }).execute()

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

                supabase.table("trading_positions").insert({
                    "account_id": account_id,
                    "symbol": symbol,
                    "direction": signal,
                    "entry_price": trade["entry_price"],
                    "quantity": trade["quantity"],
                    "trade_amount": trade["trade_amount"],
                    "stop_loss": trade["stop_loss"],
                    "take_profit": trade["take_profit"],
                    "status": "OPEN"
                }).execute()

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

    # Save the latest account balance
    supabase.table("trading_accounts").update({
        "available_balance": round(balance, 2),
        "updated_at": "now()"
    }).eq("id", account_id).execute()

    # Retrieve updated open positions
    updated_positions_response = (
        supabase.table("trading_positions")
        .select("*")
        .eq("account_id", account_id)
        .eq("status", "OPEN")
        .execute()
    )

    updated_positions = updated_positions_response.data

    # Calculate unrealized profit/loss
    unrealized_profit_loss = 0.0
    allocated_capital = 0.0

    for position in updated_positions:
        symbol = position["symbol"]
        current_price = current_prices.get(symbol)

        allocated_capital += to_float(position["trade_amount"])

        if current_price is None:
            continue

        entry_price = to_float(position["entry_price"])
        quantity = to_float(position["quantity"])

        if position["direction"] == "BUY":
            pnl = (current_price - entry_price) * quantity
        else:
            pnl = (entry_price - current_price) * quantity

        unrealized_profit_loss += pnl

    account_equity = (
        balance
        + allocated_capital
        + unrealized_profit_loss
    )

    # Retrieve recent closed trades
    history_response = (
        supabase.table("trading_positions")
        .select("*")
        .eq("account_id", account_id)
        .eq("status", "CLOSED")
        .order("closed_at", desc=True)
        .limit(20)
        .execute()
    )

    return {
        "success": True,
        "mode": "paper_trading",
        "real_money": False,
        "trading_enabled": False,
        "starting_balance": to_float(account["starting_balance"]),
        "available_balance": round(balance, 2),
        "allocated_capital": round(allocated_capital, 2),
        "unrealized_profit_loss": round(
            unrealized_profit_loss, 2
        ),
        "account_equity": round(account_equity, 2),
        "open_positions": updated_positions,
        "recent_closed_trades": history_response.data,
        "market_results": results,
        "market_errors": market["errors"],
        "forex_status": "Reference rates only; no forex trades"
    }
