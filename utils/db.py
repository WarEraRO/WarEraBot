import os
import sqlite3
from typing import Optional, Dict
import json
from datetime import datetime, timezone
import utils.dynamo as dynamo
from config import config, TEST_MODE

# When AWS credentials are present every function delegates to dynamo.py;
# --test always uses the local SQLite database in database/
_USE_DYNAMO: bool = not TEST_MODE and bool(
    config.get("AWS_ACCESS_KEY_ID") and config.get("AWS_SECRET_ACCESS_KEY")
)

ROOT = os.path.dirname(os.path.dirname(__file__))
DB_DIR = os.path.join(ROOT, 'database')
DB_PATH = os.path.join(DB_DIR, 'warera_users.db')


def _connect():
    os.makedirs(DB_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """Create tables / confirm they exist.  Uses DynamoDB when credentials are present, except with --test."""
    if _USE_DYNAMO:
        try:
            created = dynamo.ensure_tables()
            if created:
                print("DynamoDB tables confirmed/created for WarEraBot.")
        except Exception as e:
            print(f"DynamoDB ensure_tables failed: {e}")
        return
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                discord_username TEXT,
                display_name TEXT,
                api_id TEXT UNIQUE,
                discord_id TEXT
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_users_discord_username ON users(discord_username)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_users_display_name ON users(display_name)")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_discord_id ON users(discord_id)")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS diplomacies (
                country_name TEXT PRIMARY KEY,
                status TEXT,
                description TEXT,
                diplomacy TEXT
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_diplomacies_status ON diplomacies(status)")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS naps (
                pair_key TEXT PRIMARY KEY,
                country_a_id TEXT NOT NULL,
                country_a_name TEXT NOT NULL,
                country_b_id TEXT NOT NULL,
                country_b_name TEXT NOT NULL,
                created_at TEXT
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_naps_country_a_id ON naps(country_a_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_naps_country_b_id ON naps(country_b_id)")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id TEXT PRIMARY KEY,
                language TEXT,
                disabled_events TEXT
            )
            """
        )
        # databases created before /toggle_event lack the column; JSON list of event names
        cur.execute("PRAGMA table_info(guild_settings)")
        if "disabled_events" not in {row["name"] for row in cur.fetchall()}:
            cur.execute("ALTER TABLE guild_settings ADD COLUMN disabled_events TEXT")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS job_subscriptions (
                job TEXT NOT NULL,
                target_id TEXT NOT NULL,
                discord_id TEXT NOT NULL,
                api_id TEXT,
                created_at TEXT,
                PRIMARY KEY (job, target_id, discord_id)
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_job_subscriptions_discord_id ON job_subscriptions(discord_id)")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS contests (
                contest_id TEXT NOT NULL,
                record_id TEXT NOT NULL,
                data TEXT NOT NULL,
                PRIMARY KEY (contest_id, record_id)
            )
            """
        )
        # generic per-feature state (see get_state): one JSON record per (namespace, record_id)
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_state (
                namespace TEXT NOT NULL,
                record_id TEXT NOT NULL,
                data TEXT NOT NULL,
                updated_at TEXT,
                PRIMARY KEY (namespace, record_id)
            )
            """
        )
        conn.commit()


def save_user(discord_username: str | None, display_name: str | None, api_id: str, discord_id: int | str | None = None) -> None:
    """Insert or update a user mapping."""
    if _USE_DYNAMO:
        return dynamo.save_user(discord_username, display_name, api_id, discord_id)
    if api_id is None:
        return
    discord_id_str = str(discord_id) if discord_id is not None else None
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO users (discord_username, display_name, api_id, discord_id)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(api_id) DO UPDATE SET
                discord_username=excluded.discord_username,
                display_name=excluded.display_name,
                discord_id=excluded.discord_id
            """,
            (discord_username, display_name, api_id, discord_id_str),
        )
        conn.commit()


def find_api_id_by_discord_id(discord_id: int | str) -> Optional[str]:
    if _USE_DYNAMO:
        return dynamo.find_api_id_by_discord_id(discord_id)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT api_id FROM users WHERE discord_id = ? LIMIT 1", (str(discord_id),))
        row = cur.fetchone()
        return row['api_id'] if row else None


def get_api_ids_by_discord_id() -> Dict[str, str]:
    """Return {discord_id: api_id} for every user record that has a Discord id, in one read.

    For each id it gives the same api_id as find_api_id_by_discord_id, so a job that resolves
    many members can read the table once instead of once per member (in DynamoDB mode each
    find_api_id_by_discord_id call is a full-table scan).
    """
    if _USE_DYNAMO:
        return dynamo.get_api_ids_by_discord_id()
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT discord_id, api_id FROM users WHERE discord_id IS NOT NULL")
        out: Dict[str, str] = {}
        for row in cur.fetchall():
            out.setdefault(row['discord_id'], row['api_id'])
        return out


def find_api_id_by_display_name(display_name: str) -> Optional[str]:
    if _USE_DYNAMO:
        return dynamo.find_api_id_by_display_name(display_name)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT api_id FROM users WHERE display_name = ? LIMIT 1", (display_name,))
        row = cur.fetchone()
        return row['api_id'] if row else None


def find_api_id_by_discord_username(discord_username: str) -> Optional[str]:
    if _USE_DYNAMO:
        return dynamo.find_api_id_by_discord_username(discord_username)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT api_id FROM users WHERE discord_username = ? LIMIT 1", (discord_username,))
        row = cur.fetchone()
        return row['api_id'] if row else None


def get_record_by_api_id(api_id: str) -> Optional[Dict]:
    if _USE_DYNAMO:
        return dynamo.get_record_by_api_id(api_id)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT discord_username, display_name, api_id, discord_id FROM users WHERE api_id = ? LIMIT 1", (api_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def get_all_diplomacies() -> Dict[str, Dict]:
    """Return a mapping of country_name -> record dict for all diplomacies."""
    if _USE_DYNAMO:
        return dynamo.get_all_diplomacies()
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT country_name, status, description, diplomacy FROM diplomacies")
        rows = cur.fetchall()
        out: Dict[str, Dict] = {}
        for r in rows:
            diplomacy = r['diplomacy']
            try:
                entries = json.loads(diplomacy) if diplomacy else []
            except Exception:
                entries = []
            out[r['country_name']] = {
                'status': r['status'],
                'description': r['description'],
                'diplomacy': entries,
            }
        return out


def get_diplomacy(country_name: str) -> Optional[Dict]:
    if _USE_DYNAMO:
        return dynamo.get_diplomacy(country_name)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT country_name, status, description, diplomacy FROM diplomacies WHERE country_name = ? LIMIT 1", (country_name,))
        row = cur.fetchone()
        if not row:
            return None
        try:
            entries = json.loads(row['diplomacy']) if row['diplomacy'] else []
        except Exception:
            entries = []
        return {'country_name': row['country_name'], 'status': row['status'], 'description': row['description'], 'diplomacy': entries}


def update_diplomacy(country_name: str, status: str | None = None, description: str | None = None) -> None:
    """Insert or update a diplomacy record for a country."""
    if _USE_DYNAMO:
        return dynamo.update_diplomacy(country_name, status, description)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("INSERT OR IGNORE INTO diplomacies (country_name, status, description, diplomacy) VALUES (?, ?, ?, ?)", (country_name, None, None, json.dumps([])))
        if status is not None and description is not None:
            cur.execute("UPDATE diplomacies SET status = ?, description = ? WHERE country_name = ?", (status, description, country_name))
        elif status is not None:
            cur.execute("UPDATE diplomacies SET status = ? WHERE country_name = ?", (status, country_name))
        elif description is not None:
            cur.execute("UPDATE diplomacies SET description = ? WHERE country_name = ?", (description, country_name))
        conn.commit()


def add_diplomacy_entry(country_name: str, info: str, entry_date: str) -> None:
    entry = {"text": info, "date": entry_date}
    if _USE_DYNAMO:
        return dynamo.add_diplomacy_entry(country_name, info, entry_date)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT status, description, diplomacy FROM diplomacies WHERE country_name = ? LIMIT 1", (country_name,))
        row = cur.fetchone()
        status_val = None
        desc_val = None
        diplomacy_json = None
        if row:
            try:
                diplomacy_json = row['diplomacy']
            except Exception:
                try:
                    diplomacy_json = row[2]
                except Exception:
                    diplomacy_json = None
            try:
                status_val = row['status']
            except Exception:
                try:
                    status_val = row[0]
                except Exception:
                    status_val = None
            try:
                desc_val = row['description']
            except Exception:
                try:
                    desc_val = row[1]
                except Exception:
                    desc_val = None

        if diplomacy_json:
            try:
                entries = json.loads(diplomacy_json)
            except Exception:
                entries = []
        else:
            entries = []

        entries.append(entry)
        cur.execute("INSERT OR REPLACE INTO diplomacies (country_name, status, description, diplomacy) VALUES (?, ?, ?, ?)", (country_name, status_val, desc_val, json.dumps(entries)))
        conn.commit()


def remove_diplomacy_entry(country_name: str, position: int) -> bool:
    """Remove entry at 1-based position from diplomacy list. Returns True if removed."""
    if _USE_DYNAMO:
        return dynamo.remove_diplomacy_entry(country_name, position)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT status, description, diplomacy FROM diplomacies WHERE country_name = ? LIMIT 1", (country_name,))
        row = cur.fetchone()
        if not row:
            return False

        diplomacy_json = None
        try:
            diplomacy_json = row['diplomacy']
        except Exception:
            try:
                diplomacy_json = row[2]
            except Exception:
                diplomacy_json = None

        if not diplomacy_json:
            return False

        try:
            entries = json.loads(diplomacy_json)
        except Exception:
            entries = []

        idx = position - 1
        if idx < 0 or idx >= len(entries):
            return False
        entries.pop(idx)

        try:
            status_val = row['status']
        except Exception:
            try:
                status_val = row[0]
            except Exception:
                status_val = None
        try:
            desc_val = row['description']
        except Exception:
            try:
                desc_val = row[1]
            except Exception:
                desc_val = None

        cur.execute("INSERT OR REPLACE INTO diplomacies (country_name, status, description, diplomacy) VALUES (?, ?, ?, ?)", (country_name, status_val, desc_val, json.dumps(entries)))
        conn.commit()
        return True


def delete_diplomacy(country_name: str) -> bool:
    """Delete the diplomacy record for a country. Returns True if a row was deleted."""
    if _USE_DYNAMO:
        return dynamo.delete_diplomacy(country_name)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM diplomacies WHERE country_name = ?", (country_name,))
        deleted = cur.rowcount
        conn.commit()
        return deleted > 0


def _nap_pair_key(country_a_id: str, country_b_id: str) -> str:
    return ":".join(sorted([str(country_a_id), str(country_b_id)]))


def get_all_naps() -> list[Dict]:
    """Return all non-aggression pact records."""
    if _USE_DYNAMO:
        return dynamo.get_all_naps()
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT pair_key, country_a_id, country_a_name, country_b_id, country_b_name, created_at
            FROM naps
            ORDER BY country_a_name COLLATE NOCASE, country_b_name COLLATE NOCASE
            """
        )
        return [dict(row) for row in cur.fetchall()]


def add_nap(country_a: Dict, country_b: Dict, created_at: str | None = None) -> bool:
    """Add a NAP between two countries. Returns False if it already exists."""
    country_a_id = str(country_a["_id"])
    country_b_id = str(country_b["_id"])
    pair_key = _nap_pair_key(country_a_id, country_b_id)
    if _USE_DYNAMO:
        return dynamo.add_nap(country_a, country_b, created_at)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT OR IGNORE INTO naps (
                pair_key, country_a_id, country_a_name, country_b_id, country_b_name, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                pair_key,
                country_a_id,
                str(country_a["name"]),
                country_b_id,
                str(country_b["name"]),
                created_at,
            ),
        )
        conn.commit()
        return cur.rowcount > 0


def remove_nap(country_a_id: str, country_b_id: str) -> bool:
    """Remove a NAP by country ids. Returns True if a row was deleted."""
    pair_key = _nap_pair_key(country_a_id, country_b_id)
    if _USE_DYNAMO:
        return dynamo.remove_nap(country_a_id, country_b_id)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM naps WHERE pair_key = ?", (pair_key,))
        deleted = cur.rowcount
        conn.commit()
        return deleted > 0


def get_guild_language(guild_id: int | str) -> Optional[str]:
    """The language code saved for a guild with /setlang, or None when none was saved."""
    if _USE_DYNAMO:
        return dynamo.get_guild_language(guild_id)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT language FROM guild_settings WHERE guild_id = ? LIMIT 1", (str(guild_id),))
        row = cur.fetchone()
        return row['language'] if row else None


def set_guild_language(guild_id: int | str, language: str) -> None:
    """Insert or update a guild's language code."""
    if _USE_DYNAMO:
        return dynamo.set_guild_language(guild_id, language)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO guild_settings (guild_id, language)
            VALUES (?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET language=excluded.language
            """,
            (str(guild_id), language),
        )
        conn.commit()


def get_disabled_events(guild_id: int | str) -> list[str]:
    """The event names a developer turned off for a guild with /toggle_event.

    Args:
        guild_id: The Discord guild id.

    Returns:
        The stored event names (see `utils.events`), or an empty list when none were turned off.
    """
    if _USE_DYNAMO:
        return dynamo.get_disabled_events(guild_id)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT disabled_events FROM guild_settings WHERE guild_id = ? LIMIT 1", (str(guild_id),))
        row = cur.fetchone()
        return json.loads(row['disabled_events']) if row and row['disabled_events'] else []


def set_disabled_events(guild_id: int | str, events: list[str]) -> None:
    """Insert or replace the list of event names turned off for a guild.

    Args:
        guild_id: The Discord guild id.
        events: Every event name that should stay off; an empty list turns them all back on.
    """
    if _USE_DYNAMO:
        return dynamo.set_disabled_events(guild_id, events)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO guild_settings (guild_id, disabled_events)
            VALUES (?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET disabled_events=excluded.disabled_events
            """,
            (str(guild_id), json.dumps(sorted(events))),
        )
        conn.commit()


def add_job_subscription(job: str, target_id: str, discord_id: int | str, api_id: str | None, created_at: str | None = None) -> bool:
    """Subscribe a Discord member to a job's pings for one target (e.g. an MU id). False if already subscribed."""
    if _USE_DYNAMO:
        return dynamo.add_job_subscription(job, target_id, discord_id, api_id, created_at)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT OR IGNORE INTO job_subscriptions (job, target_id, discord_id, api_id, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (job, str(target_id), str(discord_id), api_id, created_at),
        )
        conn.commit()
        return cur.rowcount > 0


def remove_job_subscription(job: str, target_id: str, discord_id: int | str) -> bool:
    """Returns True if the subscription existed and was removed."""
    if _USE_DYNAMO:
        return dynamo.remove_job_subscription(job, target_id, discord_id)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM job_subscriptions WHERE job = ? AND target_id = ? AND discord_id = ?",
            (job, str(target_id), str(discord_id)),
        )
        deleted = cur.rowcount
        conn.commit()
        return deleted > 0


def get_job_subscribers(job: str, target_id: str) -> list[Dict]:
    """Every subscription to a job for one target."""
    if _USE_DYNAMO:
        return dynamo.get_job_subscribers(job, target_id)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT job, target_id, discord_id, api_id, created_at FROM job_subscriptions WHERE job = ? AND target_id = ?",
            (job, str(target_id)),
        )
        return [dict(row) for row in cur.fetchall()]


def get_user_job_subscriptions(discord_id: int | str, job: str | None = None) -> list[Dict]:
    """A member's subscriptions, optionally only those of one job."""
    if _USE_DYNAMO:
        return dynamo.get_user_job_subscriptions(discord_id, job)
    with _connect() as conn:
        cur = conn.cursor()
        if job is None:
            cur.execute(
                "SELECT job, target_id, discord_id, api_id, created_at FROM job_subscriptions WHERE discord_id = ?",
                (str(discord_id),),
            )
        else:
            cur.execute(
                "SELECT job, target_id, discord_id, api_id, created_at FROM job_subscriptions WHERE discord_id = ? AND job = ?",
                (str(discord_id), job),
            )
        return [dict(row) for row in cur.fetchall()]


# Contests (/start_contest), all in the `contests` table: each contest record is a row
# (CONTEST_INDEX_ID, <contest id>), so listing contests never reads participants, and each participant
# record is a row (<contest id>, <WarEra user id>). `data` is the record as JSON.
CONTEST_INDEX_ID = "__contests__"


def _save_contest_rows(rows: list[tuple[str, str, Dict]]) -> None:
    if not rows:
        return
    if _USE_DYNAMO:
        return dynamo.save_contest_rows(rows)
    with _connect() as conn:
        cur = conn.cursor()
        cur.executemany(
            "INSERT OR REPLACE INTO contests (contest_id, record_id, data) VALUES (?, ?, ?)",
            [(pk, rk, json.dumps(record)) for pk, rk, record in rows],
        )
        conn.commit()


def _contest_rows(contest_id: str) -> Dict[str, Dict]:
    if _USE_DYNAMO:
        return dynamo.get_contest_rows(contest_id)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT record_id, data FROM contests WHERE contest_id = ?", (contest_id,))
        return {row['record_id']: json.loads(row['data']) for row in cur.fetchall()}


def save_contest(contest: Dict, players: Optional[Dict[str, Dict]] = None) -> None:
    """Insert or replace a contest record (keyed by its "id") and, optionally, participant records by user id.

    Participants are written first and the contest record last: the DynamoDB batch is not atomic, and a
    contest record saved without its participants would mark work as done (a settled battle, a scan
    cursor) whose results were never stored.
    """
    _save_contest_rows([(contest["id"], user_id, player) for user_id, player in (players or {}).items()])
    _save_contest_rows([(CONTEST_INDEX_ID, contest["id"], contest)])


def get_contest(contest_id: str) -> Optional[Dict]:
    """One contest record, or None when it does not exist."""
    if _USE_DYNAMO:
        return dynamo.get_contest_row(CONTEST_INDEX_ID, contest_id)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT data FROM contests WHERE contest_id = ? AND record_id = ?", (CONTEST_INDEX_ID, contest_id))
        row = cur.fetchone()
        return json.loads(row['data']) if row else None


def get_contest_players(contest_id: str) -> Dict[str, Dict]:
    """Every participant record of one contest, {user_id: record}."""
    return _contest_rows(contest_id)


def get_contests() -> list[Dict]:
    """Every contest record, in any status."""
    return list(_contest_rows(CONTEST_INDEX_ID).values())


def delete_contest(contest_id: str) -> None:
    """Delete a contest and all of its participant records."""
    if _USE_DYNAMO:
        return dynamo.delete_contest_rows(CONTEST_INDEX_ID, contest_id)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM contests WHERE contest_id = ?", (contest_id,))
        cur.execute("DELETE FROM contests WHERE contest_id = ? AND record_id = ?", (CONTEST_INDEX_ID, contest_id))
        conn.commit()


# Government MU challenges (/gov_challenge) share the `contests` table under their own index row
# (MU_CHALLENGE_INDEX_ID, <challenge id>), so get_contests() and the points-contest tracker never see them;
# each participating MU's progress is a row (<challenge id>, <MU id>).
MU_CHALLENGE_INDEX_ID = "__mu_challenges__"


def save_mu_challenge(challenge: Dict, units: Optional[Dict[str, Dict]] = None) -> None:
    """Insert or replace a challenge record (keyed by its "id") and, optionally, MU records by MU id.

    The MU records are written first and the challenge record last, as in save_contest: the DynamoDB batch
    is not atomic, and a challenge record saved alone would mark battles read whose money was never stored.
    """
    _save_contest_rows([(challenge["id"], mu_id, unit) for mu_id, unit in (units or {}).items()])
    _save_contest_rows([(MU_CHALLENGE_INDEX_ID, challenge["id"], challenge)])


def get_mu_challenges() -> list[Dict]:
    """Every challenge record, in any status."""
    return list(_contest_rows(MU_CHALLENGE_INDEX_ID).values())


def get_mu_challenge_units(challenge_id: str) -> Dict[str, Dict]:
    """Every MU record of one challenge, {mu_id: record}."""
    return _contest_rows(challenge_id)


# Generic feature state, all in the `bot_state` table: one JSON record per (namespace, record_id), e.g.
# ("mu_daily", <MU id>). A namespace belongs to one feature, and each record should have a single writer,
# because save_state replaces the whole record.


def get_state(namespace: str, record_id: str) -> Optional[Dict]:
    """Return one stored state record, or None when it does not exist.

    Args:
        namespace: The feature that owns the record, e.g. ``"mu_daily"``.
        record_id: The record's id within the namespace, e.g. an MU id.

    Returns:
        The record as saved by save_state, or None.
    """
    if _USE_DYNAMO:
        return dynamo.get_state(namespace, record_id)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("SELECT data FROM bot_state WHERE namespace = ? AND record_id = ?", (namespace, record_id))
        row = cur.fetchone()
        return json.loads(row['data']) if row else None


def save_state(namespace: str, record_id: str, data: Dict) -> None:
    """Insert or replace one state record (the whole record) and stamp its update time (UTC, ISO 8601).

    Args:
        namespace: The feature that owns the record.
        record_id: The record's id within the namespace.
        data: A JSON-serializable dict.
    """
    updated_at = datetime.now(timezone.utc).isoformat()
    if _USE_DYNAMO:
        return dynamo.save_state(namespace, record_id, data, updated_at)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT OR REPLACE INTO bot_state (namespace, record_id, data, updated_at) VALUES (?, ?, ?, ?)",
            (namespace, record_id, json.dumps(data), updated_at),
        )
        conn.commit()


def delete_state(namespace: str, record_id: str) -> None:
    """Delete one state record; a missing record is not an error."""
    if _USE_DYNAMO:
        return dynamo.delete_state(namespace, record_id)
    with _connect() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM bot_state WHERE namespace = ? AND record_id = ?", (namespace, record_id))
        conn.commit()
