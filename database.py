
import os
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
