
import os
from datetime import datetime, timezone

from supabase import create_client

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")

if not SUPABASE_URL or not SUPABASE_KEY:
    raise RuntimeError("Supabase environment variables are missing")

supabase = create_client(SUPABASE_URL, SUPABASE_KEY)


def get_paper_account():
    response = (
        supabase.table("trading_accounts")
        .select("*")
        .eq("account_name", "TCNIMIS-PAPER-ACCOUNT")
        .limit(1)
        .execute()
    )

    if not response.data:
        raise RuntimeError("Paper trading account not found")

    return response.data[0]


def get_broker_execution(signal_key):
    response = (
        supabase.table("broker_execution_log")
        .select("*")
        .eq("signal_key", signal_key)
        .limit(1)
        .execute()
    )

    return response.data[0] if response.data else None


def create_broker_execution_intent(
    signal_key,
    idempotency_key,
    account_login,
    symbol,
    side,
    volume,
    request_payload
):
    existing = get_broker_execution(signal_key)

    if existing:
        return existing, False

    record = {
        "signal_key": signal_key,
        "idempotency_key": idempotency_key,
        "account_login": str(account_login),
        "symbol": symbol,
        "side": side,
        "volume": float(volume),
        "status": "pending",
        "request_payload": request_payload or {},
        "response_payload": {},
        "updated_at": datetime.now(timezone.utc).isoformat()
    }

    try:
        response = (
            supabase.table("broker_execution_log")
            .insert(record)
            .execute()
        )

        if response.data:
            return response.data[0], True

        raise RuntimeError("Could not save broker execution intent")

    except Exception:
        existing = get_broker_execution(signal_key)

        if existing:
            return existing, False

        raise


def update_broker_execution(
    signal_key,
    status,
    response_payload=None,
    error_message=None
):
    update_data = {
        "status": status,
        "updated_at": datetime.now(timezone.utc).isoformat()
    }

    if response_payload is not None:
        update_data["response_payload"] = response_payload

    if error_message is not None:
        update_data["error_message"] = str(error_message)

    response = (
        supabase.table("broker_execution_log")
        .update(update_data)
        .eq("signal_key", signal_key)
        .execute()
    )

    if not response.data:
        raise RuntimeError(
            "Broker execution record was not found: " + signal_key
        )

    return response.data[0]
