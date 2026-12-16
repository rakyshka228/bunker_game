import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path


DATABASE_PATH = Path(
    os.environ.get(
        "BUNKER_DATABASE_PATH",
        str(Path(__file__).resolve().parent / "instance" / "bunker.sqlite3"),
    )
).resolve()


@contextmanager
def database():
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(DATABASE_PATH), timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize():
    with database() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                nickname TEXT NOT NULL UNIQUE COLLATE NOCASE,
                profile_description TEXT NOT NULL DEFAULT '',
                password_hash TEXT NOT NULL,
                created_at REAL NOT NULL,
                session_token_hash TEXT,
                games_played INTEGER NOT NULL DEFAULT 0,
                games_expelled INTEGER NOT NULL DEFAULT 0,
                cards_revealed INTEGER NOT NULL DEFAULT 0,
                actions_used INTEGER NOT NULL DEFAULT 0,
                votes_cast INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS email_verifications (
                email TEXT PRIMARY KEY COLLATE NOCASE,
                code_hash TEXT NOT NULL,
                expires_at REAL NOT NULL,
                last_sent_at REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                nickname TEXT NOT NULL,
                password_hash TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS packs (
                id TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                name TEXT NOT NULL COLLATE NOCASE,
                data_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(owner_id, name)
            );
            """
        )
        account_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(accounts)")
        }
        if "profile_description" not in account_columns:
            connection.execute(
                "ALTER TABLE accounts ADD COLUMN profile_description TEXT NOT NULL DEFAULT ''"
            )
