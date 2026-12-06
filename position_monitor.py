
from datetime import datetime, timedelta, timezone


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def as_text(value):
    return None if value is None else str(value)


def as_number(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def first_value(data, keys):
    if not isinstance(data, dict):
        return None

    for key in keys:
        value = data.get(key)
        if value is not None and value != "":
            return value

    return None


def unwrap_list(response, keys):
    if isinstance(response, list):
        return response

    if isinstance(response, dict):
        for key in keys:
            if isinstance(response.get(key), list):
                return response[key]

        data = response.get("data")

        if isinstance(data, list):
            return data

        if isinstance(data, dict):
            for key in keys:
                if isinstance(data.get(key), list):
                    return data[key]

    return None


def get_position_ticket(position):
    return first_value(
        position,
        ["brokerPositionId", "positionTicket", "ticket", "positionId"]
    )


def get_position_ids(position):
    identifiers = set()

    for key in [
        "brokerPositionId",
        "positionTicket",
        "ticket",
        "positionId",
        "id"
    ]:
        value = position.get(key)

        if value is not None:
            identifiers.add(str(value))

    return identifiers


def deal_matches_position(deal, position):
    position_ids = get_position_ids(position)

    for key in [
        "brokerPositionId",
        "positionTicket",
        "positionId",
        "position",
        "position_id",
        "ticket"
    ]:
        value = deal.get(key)

        if value is not None and str(value) in position_ids:
            return True

    return False


def is_exit_deal(deal):
    values = []

    for key in [
        "entry",
        "dealEntry",
        "entryType",
        "transactionType",
        "dealType",
        "type"
    ]:
        value = deal.get(key)

        if value is not None:
            values.append(str(value).strip().lower())

    exit_words = (
        "out",
        "close",
        "closed",
        "exit",
        "closing"
    )

    return any(
        word == value or word in value
        for value in values
        for word in exit_words
    )


def identify_close_reason(deals, position):
    reasons = []

    for deal in deals:
        value = first_value(
            deal,
            ["reason", "dealReason", "reasonCode", "closeReason"]
        )

        if value is not None:
            reasons.append(str(value).strip())

    value = first_value(
        position,
        ["closeReason", "reason", "reasonCode"]
    )

    if value is not None:
        reasons.append(str(value).strip())

    if not reasons:
        return "UNKNOWN"

    reason = reasons[-1]
    normalized = reason.lower()

    if "take profit" in normalized or normalized in ("tp", "take_profit"):
        return "TAKE_PROFIT"

    if "stop loss" in normalized or normalized in ("sl", "stop_loss"):
        return "STOP_LOSS"

    if "stop out" in normalized or normalized in ("so", "stop_out"):
        return "STOP_OUT"

    return reason.upper().replace(" ", "_")


def monitor_demo_positions(
    account,
    fxapis_get,
    supabase,
    account_login
):
    """
    Monitor broker positions and save confirmed position states.

    This function does not open, modify, or close trades.
    """

    if not isinstance(account, dict):
        return {
            "success": False,
            "error": "Valid broker account information is required."
        }

    account_id = account.get("id")

    if not account_id:
        return {
            "success": False,
            "error": "Broker account ID is missing."
        }

    environment = str(
        account.get("environment", account.get("type", ""))
    ).lower()

    if "live" in environment or "real" in environment:
        return {
            "success": False,
            "error": "Monitoring is restricted to demo accounts."
        }

    if not account_login:
        return {
            "success": False,
            "error": "Broker account login is missing."
        }

    account_path = f"/v1/accounts/{account_id}"

    try:
        positions_response = fxapis_get(
            account_path + "/positions",
            {"includeClosed": "true"}
        )

        positions = unwrap_list(
            positions_response,
            ["positions", "items", "results"]
        )

        if positions is None:
            return {
                "success": False,
                "error": "Invalid broker positions response.",
                "broker_response": positions_response
            }

        since = (
            datetime.now(timezone.utc) - timedelta(days=30)
        ).isoformat()

        deals_response = fxapis_get(
            account_path + "/deals",
            {"since": since}
        )

        deals = unwrap_list(
            deals_response,
            ["deals", "items", "results"]
        )

        if deals is None:
            return {
                "success": False,
                "error": "Invalid broker deals response.",
                "broker_response": deals_response
            }

    except Exception as exc:
        return {
            "success": False,
            "error": f"Broker request failed: {str(exc)}"
        }

    checked_at = utc_now()

    result = {
        "success": True,
        "account_login": str(account_login),
        "positions_received": len(positions),
        "deals_received": len(deals),
        "open_recorded": 0,
        "closed_recorded": 0,
        "skipped": 0,
        "errors": [],
        "positions": [],
        "checked_at": checked_at
    }

    for position in positions:

        if not isinstance(position, dict):
            result["skipped"] += 1
            continue

        ticket = get_position_ticket(position)

        if ticket is None:
            result["skipped"] += 1
            result["errors"].append(
                "Position skipped: broker position ID missing."
            )
            continue

        ticket = str(ticket)

        symbol = first_value(
            position,
            ["symbol", "instrument", "name"]
        )

        if not symbol:
            result["skipped"] += 1
            result["errors"].append(
                f"Position {ticket}: symbol missing."
            )
            continue

        closed_at = first_value(
            position,
            ["closedAt", "closeTime", "closed_at"]
        )

        is_closed = bool(closed_at)

        matching_deals = [
            deal for deal in deals
            if isinstance(deal, dict)
            and deal_matches_position(deal, position)
        ]

        exit_deals = [
            deal for deal in matching_deals
            if is_exit_deal(deal)
        ]

        close_price = first_value(
            position,
            ["closePrice", "close_price", "priceClose"]
        )

        close_profit = first_value(
            position,
            ["closeProfit", "realizedProfit", "realizedPnl"]
        )

        close_commission = None
        close_swap = None
        close_deal_id = None
        close_reason = "UNKNOWN"

        if is_closed:

            close_reason = identify_close_reason(
                exit_deals,
                position
            )

            if exit_deals:
                last_exit = exit_deals[-1]

                if close_price is None:
                    close_price = first_value(
                        last_exit,
                        ["price", "closePrice", "executionPrice"]
                    )

                if closed_at is None:
                    closed_at = first_value(
                        last_exit,
                        ["time", "timestamp", "createdAt"]
                    )

                close_deal_id = first_value(
                    last_exit,
                    ["dealId", "id", "ticket"]
                )

                if close_profit is None:
                    profits = [
                        as_number(deal.get("profit"))
                        for deal in exit_deals
                    ]

                    profits = [
                        value for value in profits
                        if value is not None
                    ]

                    if profits:
                        close_profit = sum(profits)

                commissions = [
                    as_number(deal.get("commission"))
                    for deal in exit_deals
                ]

                commissions = [
                    value for value in commissions
                    if value is not None
                ]

                if commissions:
                    close_commission = sum(commissions)

                swaps = [
                    as_number(deal.get("swap"))
                    for deal in exit_deals
                ]

                swaps = [
                    value for value in swaps
                    if value is not None
                ]

                if swaps:
                    close_swap = sum(swaps)

        payload = {
            "account_login": str(account_login),
            "broker_position_id": ticket,
            "symbol": str(symbol),

            "side": as_text(
                first_value(position, ["side", "type", "direction"])
            ),

            "volume": as_number(
                first_value(position, ["volume", "lots", "size"])
            ),

            "open_price": as_number(
                first_value(position, ["openPrice", "priceOpen"])
            ),

            "current_price": as_number(
                first_value(position, ["currentPrice", "price"])
            ),

            "stop_loss": as_number(
                first_value(position, ["stopLoss", "sl"])
            ),

            "take_profit": as_number(
                first_value(position, ["takeProfit", "tp"])
            ),

            "floating_profit": as_number(
                first_value(position, ["profit", "floatingProfit"])
            ),

            "swap": as_number(position.get("swap")),

            "opened_at": first_value(
                position,
                ["openedAt", "openTime", "createdAt"]
            ),

            "observed_at": first_value(
                position,
                ["observedAt", "updatedAt", "timestamp"]
            ),

            "status": "CLOSED" if is_closed else "OPEN",

            "closed_at": closed_at if is_closed else None,

            "close_price": (
                as_number(close_price) if is_closed else None
            ),

            "close_profit": (
                as_number(close_profit) if is_closed else None
            ),

            "close_commission": (
                close_commission if is_closed else None
            ),

            "close_swap": close_swap if is_closed else None,

            "close_reason": close_reason if is_closed else None,

            "close_deal_id": (
                as_text(close_deal_id) if is_closed else None
            ),

            "raw_position": position,

            "raw_close_deals": (
                exit_deals if is_closed else []
            ),

            "last_checked_at": checked_at,
            "updated_at": checked_at
        }

        try:
            supabase.table(
                "broker_position_monitor"
            ).upsert(
                payload,
                on_conflict="account_login,broker_position_id"
            ).execute()

            if is_closed:
                result["closed_recorded"] += 1
            else:
                result["open_recorded"] += 1

            result["positions"].append({
                "broker_position_id": ticket,
                "symbol": str(symbol),
                "status": payload["status"],
                "close_reason": payload["close_reason"],
                "close_profit": payload["close_profit"]
            })

        except Exception as exc:
            result["errors"].append(
                f"Database error for position {ticket}: {str(exc)}"
            )

    result["success"] = len(result["errors"]) == 0

    return result
