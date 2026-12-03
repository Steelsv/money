import asyncio
import sqlite3
from src.config import settings
import src.db as db

print("--- Testing Config ---")
print("BOT_TOKEN:", "***set***" if settings.BOT_TOKEN else "empty")
print("PUBLIC_CHANNEL_ID:", settings.PUBLIC_CHANNEL_ID)
print("VIP_CHANNEL_ID:", settings.VIP_CHANNEL_ID)
print("WEBHOOK_URL:", settings.WEBHOOK_URL)
print("STARS_PRICE_SUB:", settings.STARS_PRICE_SUB)
print("STARS_PRICE_CSV:", settings.STARS_PRICE_CSV)

print("\n--- Initializing DB ---")
asyncio.run(db.init_db())

print("\n--- Verifying SQLite Tables ---")
conn = sqlite3.connect("data/leads.db")
cur = conn.cursor()
cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
tables = [row[0] for row in cur.fetchall()]
print("Tables created:", tables)

for t in ["leads", "payments"]:
    cur.execute(f"PRAGMA table_info({t})")
    cols = [f"{col[1]} ({col[2]})" for col in cur.fetchall()]
    print(f"Table '{t}' columns:", ", ".join(cols))

conn.close()
print("\nVerification OK!")
