import aiosqlite
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "leads.db"


async def get_connection() -> aiosqlite.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(DB_PATH)
    conn.row_factory = aiosqlite.Row
    return conn


async def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                company TEXT,
                url TEXT NOT NULL,
                url_hash TEXT NOT NULL UNIQUE,
                stack TEXT,
                budget TEXT,
                source TEXT,
                raw_content TEXT,
                posted INTEGER DEFAULT 0,
                is_vibecode_gig INTEGER DEFAULT 0,
                admin_notified INTEGER DEFAULT 0,
                replies_count INTEGER,
                is_for_all INTEGER,
                hire_rate INTEGER,
                projects_count INTEGER,
                offers_count INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Safe migrations for existing databases
        for col, col_type in [
            ("is_vibecode_gig", "INTEGER DEFAULT 0"),
            ("admin_notified", "INTEGER DEFAULT 0"),
            ("replies_count", "INTEGER"),
            ("is_for_all", "INTEGER"),
            ("hire_rate", "INTEGER"),
            ("projects_count", "INTEGER"),
            ("offers_count", "INTEGER"),
        ]:
            try:
                await db.execute(f"ALTER TABLE leads ADD COLUMN {col} {col_type}")
            except Exception:
                pass

        await db.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                charge_id TEXT NOT NULL UNIQUE,
                payment_type TEXT,
                amount INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP
            )
        """)
        await db.commit()


if __name__ == "__main__":
    import asyncio
    asyncio.run(init_db())
