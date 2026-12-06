import asyncpg
import datetime
from config import DATABASE_URL, DEFAULTS

_pool: asyncpg.Pool | None = None
TZ_UTC5 = datetime.timezone(datetime.timedelta(hours=5))


def _today_utc5() -> datetime.date:
    return datetime.datetime.now(TZ_UTC5).date()


async def init_db():
    global _pool
    _pool = await asyncpg.create_pool(
        DATABASE_URL,
        min_size=0,
        max_size=5,
        max_inactive_connection_lifetime=60,
        command_timeout=15,
    )
    async with _pool.acquire() as con:
        await con.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
        """)
        await con.execute("""
            CREATE TABLE IF NOT EXISTS purchases (
                id SERIAL PRIMARY KEY,
                item_id BIGINT UNIQUE NOT NULL,
                price NUMERIC NOT NULL,
                phone TEXT,
                country TEXT,
                country_code TEXT,
                status TEXT NOT NULL DEFAULT 'bought',
                error TEXT,
                bought_at TIMESTAMPTZ DEFAULT now(),
                updated_at TIMESTAMPTZ DEFAULT now()
            );
        """)
        await con.execute("""
            CREATE TABLE IF NOT EXISTS daily_spend (
                day DATE PRIMARY KEY,
                spent NUMERIC NOT NULL DEFAULT 0,
                count INT NOT NULL DEFAULT 0
            );
        """)
        await con.execute("ALTER TABLE daily_spend ADD COLUMN IF NOT EXISTS count INT NOT NULL DEFAULT 0")
        for k, v in DEFAULTS.items():
            await con.execute(
                "INSERT INTO settings (key, value) VALUES ($1, $2) "
                "ON CONFLICT (key) DO NOTHING",
                k, str(v),
            )
        await con.execute(
            "INSERT INTO settings (key, value) VALUES ('queue_remaining', '0') "
            "ON CONFLICT (key) DO NOTHING"
        )
        await con.execute(
            "INSERT INTO settings (key, value) VALUES ('worker_enabled', '1') "
            "ON CONFLICT (key) DO NOTHING"
        )
        for col_def in (
            "sell_item_id BIGINT",
            "sell_price NUMERIC",
            "buy_url TEXT",
            "sell_url TEXT",
            "hex_key TEXT",
            "dc_id INT",
            "telegram_user_id TEXT",
            "spam_status TEXT",
            "sold_at TIMESTAMPTZ",
        ):
            await con.execute(f"ALTER TABLE purchases ADD COLUMN IF NOT EXISTS {col_def}")


async def get_setting(key: str) -> str:
    async with _pool.acquire() as con:
        row = await con.fetchrow("SELECT value FROM settings WHERE key=$1", key)
        return row["value"] if row else str(DEFAULTS.get(key, ""))


async def get_settings() -> dict:
    async with _pool.acquire() as con:
        rows = await con.fetch("SELECT key, value FROM settings")
        merged = {k: str(v) for k, v in DEFAULTS.items()}
        for r in rows:
            merged[r["key"]] = r["value"]
        return merged


async def set_setting(key: str, value):
    async with _pool.acquire() as con:
        await con.execute(
            "INSERT INTO settings (key, value) VALUES ($1, $2) "
            "ON CONFLICT (key) DO UPDATE SET value=$2",
            key, str(value),
        )


async def get_today_spent() -> float:
    today = _today_utc5()
    async with _pool.acquire() as con:
        row = await con.fetchrow("SELECT spent FROM daily_spend WHERE day=$1", today)
        return float(row["spent"]) if row else 0.0


async def get_today_count() -> int:
    today = _today_utc5()
    async with _pool.acquire() as con:
        row = await con.fetchrow("SELECT count FROM daily_spend WHERE day=$1", today)
        return int(row["count"]) if row else 0


async def add_spent(amount: float):
    today = _today_utc5()
    async with _pool.acquire() as con:
        await con.execute("""
            INSERT INTO daily_spend (day, spent, count) VALUES ($1, $2, 1)
            ON CONFLICT (day) DO UPDATE SET
                spent = daily_spend.spent + $2,
                count = daily_spend.count + 1
        """, today, amount)


async def get_queue() -> int:
    val = await get_setting("queue_remaining")
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


async def add_queue(delta: int):
    async with _pool.acquire() as con:
        async with con.transaction():
            row = await con.fetchrow(
                "SELECT value FROM settings WHERE key='queue_remaining' FOR UPDATE"
            )
            current = int(row["value"]) if row else 0
            new_val = max(0, current + delta)
            await con.execute(
                "INSERT INTO settings (key, value) VALUES ('queue_remaining', $1) "
                "ON CONFLICT (key) DO UPDATE SET value=$1",
                str(new_val),
            )
    return new_val


async def set_queue(value: int):
    await set_setting("queue_remaining", max(0, value))


async def queue_consume_one() -> bool:
    async with _pool.acquire() as con:
        async with con.transaction():
            row = await con.fetchrow(
                "SELECT value FROM settings WHERE key='queue_remaining' FOR UPDATE"
            )
            current = int(row["value"]) if row else 0
            if current <= 0:
                return False
            await con.execute(
                "UPDATE settings SET value=$1 WHERE key='queue_remaining'",
                str(current - 1),
            )
            return True


async def is_enabled() -> bool:
    return (await get_setting("worker_enabled")) == "1"


async def set_enabled(enabled: bool):
    await set_setting("worker_enabled", "1" if enabled else "0")


async def get_known_item_ids(item_ids: list[int]) -> set[int]:
    if not item_ids:
        return set()
    async with _pool.acquire() as con:
        rows = await con.fetch(
            "SELECT item_id FROM purchases WHERE item_id = ANY($1::bigint[])",
            item_ids,
        )
        return {int(r["item_id"]) for r in rows}


async def add_purchase(
    item_id: int,
    price: float,
    phone: str = "",
    country: str = "—",
    country_code: str = "",
):
    async with _pool.acquire() as con:
        await con.execute("""
            INSERT INTO purchases (item_id, price, phone, country, country_code, status)
            VALUES ($1, $2, $3, $4, $5, 'bought')
            ON CONFLICT (item_id) DO NOTHING
        """, item_id, price, phone, country, country_code)


async def update_purchase_info(
    item_id: int,
    phone: str,
    country: str,
    country_code: str,
    telegram_user_id: str | None = None,
):
    async with _pool.acquire() as con:
        await con.execute("""
            UPDATE purchases
            SET phone=$2,
                country=$3,
                country_code=$4,
                telegram_user_id=COALESCE($5, telegram_user_id),
                updated_at=now()
            WHERE item_id=$1
        """, item_id, phone, country, country_code, telegram_user_id)


async def update_purchase_status(item_id: int, status: str, error: str | None = None):
    async with _pool.acquire() as con:
        await con.execute("""
            UPDATE purchases SET status=$2, error=$3, updated_at=now()
            WHERE item_id=$1
        """, item_id, status, error)


async def mark_sold(item_id: int, sell_price: float | None = None):
    async with _pool.acquire() as con:
        if sell_price is not None:
            await con.execute("""
                UPDATE purchases
                SET status='sold', sell_price=$2, sold_at=COALESCE(sold_at, now()), updated_at=now()
                WHERE item_id=$1
            """, item_id, sell_price)
        else:
            await con.execute("""
                UPDATE purchases
                SET status='sold', sold_at=COALESCE(sold_at, now()), updated_at=now()
                WHERE item_id=$1
            """, item_id)


async def mark_deleted(item_id: int):
    await update_purchase_status(item_id, "deleted", "Удалён с продажи (убыток)")


async def get_revenue_stats() -> dict:
    today = _today_utc5()
    async with _pool.acquire() as con:
        today_sold = await con.fetchrow("""
            SELECT
                COUNT(*) AS cnt,
                COALESCE(SUM(COALESCE(sell_price, 0)), 0) AS gross,
                COALESCE(SUM(price), 0) AS buy_cost
            FROM purchases
            WHERE status='sold'
              AND (COALESCE(sold_at, updated_at) AT TIME ZONE 'Asia/Dushanbe')::date = $1
        """, today)

        today_deleted = await con.fetchrow("""
            SELECT COUNT(*) AS cnt, COALESCE(SUM(price), 0) AS loss
            FROM purchases
            WHERE status='deleted'
              AND (updated_at AT TIME ZONE 'Asia/Dushanbe')::date = $1
        """, today)

        total_sold = await con.fetchrow("""
            SELECT
                COUNT(*) AS cnt,
                COALESCE(SUM(COALESCE(sell_price, 0)), 0) AS gross,
                COALESCE(SUM(price), 0) AS buy_cost
            FROM purchases
            WHERE status='sold'
        """)

        total_deleted = await con.fetchrow("""
            SELECT COUNT(*) AS cnt, COALESCE(SUM(price), 0) AS loss
            FROM purchases
            WHERE status='deleted'
        """)

        listed_now = await con.fetchrow("""
            SELECT
                COUNT(*) AS cnt,
                COALESCE(SUM(price), 0) AS buy_cost,
                COALESCE(SUM(COALESCE(sell_price, 0)), 0) AS sell_gross
            FROM purchases
            WHERE status='listed'
        """)

    t_gross = float(today_sold["gross"])
    t_net = t_gross * 0.97
    t_buy = float(today_sold["buy_cost"])
    t_del_loss = float(today_deleted["loss"])

    all_gross = float(total_sold["gross"])
    all_net = all_gross * 0.97
    all_buy = float(total_sold["buy_cost"])
    all_del_loss = float(total_deleted["loss"])

    return {
        "today_sold_count": int(today_sold["cnt"]),
        "today_sold_gross": t_gross,
        "today_sold_net": t_net,
        "today_sold_buy_cost": t_buy,
        "today_deleted_count": int(today_deleted["cnt"]),
        "today_deleted_loss": t_del_loss,
        "today_net_profit": t_net - t_buy - t_del_loss,
        "total_sold_count": int(total_sold["cnt"]),
        "total_sold_gross": all_gross,
        "total_sold_net": all_net,
        "total_sold_buy_cost": all_buy,
        "total_deleted_count": int(total_deleted["cnt"]),
        "total_deleted_loss": all_del_loss,
        "total_net_profit": all_net - all_buy - all_del_loss,
        "listed_count": int(listed_now["cnt"]),
        "listed_buy_cost": float(listed_now["buy_cost"]),
        "listed_sell_net": float(listed_now["sell_gross"]) * 0.97,
    }


async def recent_purchases(limit: int = 10):
    async with _pool.acquire() as con:
        return await con.fetch(
            "SELECT * FROM purchases ORDER BY bought_at DESC LIMIT $1", limit
        )


async def set_purchase_extra(
    item_id: int,
    *,
    sell_item_id: int | None = None,
    sell_price: float | None = None,
    buy_url: str | None = None,
    sell_url: str | None = None,
    hex_key: str | None = None,
    dc_id: int | None = None,
    telegram_user_id: str | None = None,
    spam_status: str | None = None,
):
    fields = {
        "sell_item_id": sell_item_id,
        "sell_price": sell_price,
        "buy_url": buy_url,
        "sell_url": sell_url,
        "hex_key": hex_key,
        "dc_id": dc_id,
        "telegram_user_id": telegram_user_id,
        "spam_status": spam_status,
    }
    fields = {k: v for k, v in fields.items() if v is not None}
    if not fields:
        return
    set_clause = ", ".join(f"{k}=${i+2}" for i, k in enumerate(fields))
    values = list(fields.values())
    async with _pool.acquire() as con:
        await con.execute(
            f"UPDATE purchases SET {set_clause}, updated_at=now() WHERE item_id=$1",
            item_id, *values,
        )


async def get_purchase(item_id: int):
    async with _pool.acquire() as con:
        return await con.fetchrow("SELECT * FROM purchases WHERE item_id=$1", item_id)


async def list_listed_purchases(limit: int = 200):
    async with _pool.acquire() as con:
        return await con.fetch(
            "SELECT * FROM purchases WHERE status='listed' "
            "ORDER BY updated_at DESC LIMIT $1", limit
        )


async def list_sold_purchases(limit: int = 50):
    async with _pool.acquire() as con:
        return await con.fetch(
            "SELECT * FROM purchases WHERE status='sold' "
            "ORDER BY COALESCE(sold_at, updated_at) DESC LIMIT $1", limit
        )


async def list_problem_purchases(limit: int = 50):
    async with _pool.acquire() as con:
        return await con.fetch(
            "SELECT * FROM purchases WHERE hex_key IS NOT NULL "
            "AND status NOT IN ('listed', 'sold', 'deleted') "
            "ORDER BY updated_at DESC LIMIT $1", limit
        )
