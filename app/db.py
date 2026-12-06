import os
import sqlite3
from contextlib import contextmanager

DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "people.db")

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS households (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    mailing_name TEXT,
    notes TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS addresses (
    id INTEGER PRIMARY KEY,
    household_id INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    line1 TEXT, line2 TEXT, city TEXT, state TEXT, postal_code TEXT,
    country TEXT DEFAULT 'USA',
    is_current INTEGER NOT NULL DEFAULT 0,
    start_date TEXT, end_date TEXT,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS members (
    id INTEGER PRIMARY KEY,
    household_id INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'person',          -- person | pet
    first_name TEXT NOT NULL,
    middle_name TEXT, last_name TEXT, maiden_name TEXT, nickname TEXT,
    species TEXT,                                 -- pets only
    birth_month INTEGER, birth_day INTEGER, birth_year INTEGER,
    email TEXT, phone TEXT, notes TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    archived_reason TEXT,                         -- e.g. Passed away, Moved out
    archived_date TEXT,
    sort_order INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS important_dates (
    id INTEGER PRIMARY KEY,
    household_id INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    member_id INTEGER REFERENCES members(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    month INTEGER NOT NULL, day INTEGER NOT NULL, year INTEGER
);

CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    description TEXT
);

CREATE TABLE IF NOT EXISTS group_members (
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    household_id INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    PRIMARY KEY (group_id, household_id)
);

CREATE TABLE IF NOT EXISTS card_log (
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    household_id INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    year INTEGER NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0,
    received INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (group_id, household_id, year)
);

CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    notes TEXT,
    month INTEGER NOT NULL, day INTEGER NOT NULL,
    year INTEGER,                                  -- set = one-time; null = every year
    lead_days INTEGER NOT NULL DEFAULT 0,
    group_id INTEGER REFERENCES groups(id) ON DELETE SET NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

-- Street names per ZIP from Census TIGER address ranges, for correcting misread street names.
CREATE TABLE IF NOT EXISTS streets (
    zip TEXT NOT NULL,
    name TEXT NOT NULL,          -- as published, e.g. "N Orchard Ln"
    norm TEXT NOT NULL,          -- normalized for matching, e.g. "N ORCHARD LN"
    lo INTEGER, hi INTEGER,      -- lowest/highest house number on this street in this ZIP
    state TEXT NOT NULL,
    PRIMARY KEY (zip, norm)
);
CREATE TABLE IF NOT EXISTS street_states (
    state TEXT PRIMARY KEY,      -- USPS abbreviation
    year INTEGER, counties INTEGER, streets INTEGER, loaded_at TEXT
);
CREATE TABLE IF NOT EXISTS zip_counties (
    zip TEXT NOT NULL, county TEXT NOT NULL,   -- Census ZCTA-to-county relationship, 5-digit county GEOID
    PRIMARY KEY (zip, county)
);
CREATE TABLE IF NOT EXISTS street_counties (
    file TEXT PRIMARY KEY,       -- county GEOID whose street list is stored
    state TEXT NOT NULL, year INTEGER, loaded_at TEXT
);
CREATE TABLE IF NOT EXISTS envelope_styles (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    template TEXT NOT NULL,      -- free text with tokens, see app/envelope.py
    sort_order INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS import_batches (
    id TEXT PRIMARY KEY,         -- random token in the preview URL
    created_at TEXT NOT NULL,
    payload TEXT NOT NULL        -- JSON: proposed households with their people
);
CREATE TABLE IF NOT EXISTS usps_cache (
    key TEXT PRIMARY KEY,        -- normalized request
    response TEXT NOT NULL,      -- JSON
    fetched_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS ix_members_household ON members(household_id);
CREATE INDEX IF NOT EXISTS ix_addresses_household ON addresses(household_id);
CREATE INDEX IF NOT EXISTS ix_dates_household ON important_dates(household_id);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def get_db():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# Columns added after the first release. Each is added once if missing.
MIGRATIONS = {
    "users": {
        "role": "TEXT NOT NULL DEFAULT 'admin'",  # admin or user; accounts from before roles are admins
        "pw_version": "INTEGER NOT NULL DEFAULT 0",  # bumped when the password changes, signing out old sessions
    },
    "households": {"import_id": "TEXT",   # which contacts import created it, for Undo
                   "followup_since": "TEXT",    # date someone marked it out of date; NULL when it's fine
                   "followup_note": "TEXT"},    # what might be out of date   # which contacts import created it, for Undo
    "members": {"import_id": "TEXT",
                "other_names": "TEXT",   # previous or other last names, one per line (replaces maiden_name)
                "age_group": "TEXT"},    # adult | child; NULL: worked out from the birthday, else adult
    "groups": {"envelope_style_id": "INTEGER"},   # how envelopes for this group are addressed; NULL: the first style
    "street_states": {
        "total": "INTEGER",          # counties in the state; less than `counties` done means partly loaded
    },
    "addresses": {
        "usps_status": "TEXT",       # Y, D, S, N (USPS DPV codes), 'none' (no match), 'error', or NULL (unchecked)
        "usps_checked_at": "TEXT",
        "usps_suggestion": "TEXT",   # JSON of USPS-standardized fields when they differ from what's saved
        "usps_queued": "INTEGER DEFAULT 0",
        "street_status": "TEXT",     # streets.correct() status for the saved line1, NULL = not checked yet
        "street_suggestion": "TEXT", # JSON list of suggested line1 values, NULL when none or dismissed
        "street_queued": "INTEGER DEFAULT 1",
    },
}


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    with get_db() as db:
        db.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r["name"] for r in db.execute(f"PRAGMA table_info({table})")}
            for col, decl in cols.items():
                if col not in have:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        if not db.execute("SELECT 1 FROM envelope_styles").fetchone():
            from .envelope import DEFAULT_STYLES
            db.executemany("INSERT INTO envelope_styles(name, template, sort_order) VALUES (?, ?, ?)",
                           [(n, t, i) for i, (n, t) in enumerate(DEFAULT_STYLES)])
        # maiden_name became other_names (several allowed); move any old values over once
        db.execute("UPDATE members SET other_names = maiden_name, maiden_name = NULL "
                   "WHERE maiden_name IS NOT NULL AND maiden_name != ''")


def meta_get(db, key, default=None):
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(db, key, value):
    db.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
