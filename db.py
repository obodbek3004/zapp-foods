"""Baza: DATABASE_URL bo'lsa PostgreSQL, bo'lmasa lokal SQLite (faqat sinov uchun)."""
import os
import re
import sqlite3

DATABASE_URL = os.environ.get("DATABASE_URL", "")
SQLITE_PATH = os.environ.get("SQLITE_PATH", "zapp.db")
_pool = None
_lite = None

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS products(
        id {pk}, category TEXT NOT NULL, name TEXT NOT NULL, price INTEGER NOT NULL,
        active INTEGER NOT NULL DEFAULT 1, top INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS users(
        id BIGINT PRIMARY KEY, phone TEXT, code_hash TEXT, code_phone TEXT,
        code_expires BIGINT, attempts INTEGER NOT NULL DEFAULT 0)""",
    "CREATE TABLE IF NOT EXISTS sms_log(user_id BIGINT NOT NULL, phone TEXT NOT NULL, ts BIGINT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS orders(
        id {pk}, user_id BIGINT NOT NULL, name TEXT, phone TEXT NOT NULL, items TEXT NOT NULL,
        total INTEGER NOT NULL, note TEXT, address TEXT, lat DOUBLE PRECISION, lon DOUBLE PRECISION,
        pay TEXT, paid INTEGER NOT NULL DEFAULT 0, charge_id TEXT, amount_uzs BIGINT,
        status TEXT NOT NULL, created BIGINT NOT NULL)""",
    "CREATE TABLE IF NOT EXISTS states(key TEXT PRIMARY KEY, data TEXT NOT NULL)",
]


async def init():
    global _pool, _lite
    if DATABASE_URL:
        import asyncpg
        _pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5, statement_cache_size=0)
        pk = "SERIAL PRIMARY KEY"
    else:
        _lite = sqlite3.connect(SQLITE_PATH, isolation_level=None)
        _lite.row_factory = sqlite3.Row
        pk = "INTEGER PRIMARY KEY AUTOINCREMENT"
    for q in SCHEMA:
        await run(q.format(pk=pk))


async def rows(q, *args):
    if _pool:
        return [dict(r) for r in await _pool.fetch(q, *args)]
    cur = _lite.execute(re.sub(r"\$(\d+)", r"?\1", q), args)
    return [dict(r) for r in cur.fetchall()]


async def row(q, *args):
    r = await rows(q, *args)
    return r[0] if r else None


async def run(q, *args):
    await rows(q, *args)


async def close():
    if _pool:
        await _pool.close()
    elif _lite:
        _lite.close()
