"""The database: users, their login sessions, boats, who belongs to each boat, join requests, bookings and who has signed on to each. SQLite, one file, mode 600.

Calls are plain blocking functions that return plain dicts; the server runs them in a thread (`Store.run`). Rules that depend on several rows (a boat's owner shares may not
add up to more than 100%, two bookings of one boat may not overlap, a booking holds at most its capacity) are checked here, inside the transaction that writes, so two
requests at once cannot both get past them. Anything the user may be told is a StoreError.
"""
from __future__ import annotations

import asyncio
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from . import ledger

SCHEMA_VERSION = 11

NAME_CHARS = 60
BOAT_NAME_CHARS = 80
TEXT_CHARS = 2000
MIN_BOOKING_SECONDS = 15 * 60
MAX_BOOKING_SECONDS = 30 * 24 * 3600

SCHEMA = """
CREATE TABLE users (
  id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, name TEXT NOT NULL, password_hash TEXT NOT NULL, created_at REAL NOT NULL,
  login_count INTEGER NOT NULL DEFAULT 0, last_login_at REAL, email_trips INTEGER NOT NULL DEFAULT 1, mail_token TEXT, phone TEXT NOT NULL DEFAULT '');
CREATE TABLE auth_sessions (
  token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE, created_at REAL NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE boats (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, home_port TEXT NOT NULL, description TEXT NOT NULL, timezone TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected')), created_by TEXT NOT NULL REFERENCES users(id), created_at REAL NOT NULL,
  decided_at REAL);
CREATE TABLE memberships (
  boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK (role IN ('owner', 'crew')), share_percent REAL, created_at REAL NOT NULL, PRIMARY KEY (boat_id, user_id),
  CHECK ((role = 'owner' AND share_percent > 0 AND share_percent <= 100) OR (role = 'crew' AND share_percent IS NULL)));
CREATE INDEX memberships_user ON memberships(user_id);
CREATE TABLE join_requests (
  id TEXT PRIMARY KEY, boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK (role IN ('owner', 'crew')), share_percent REAL, message TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'declined')), created_at REAL NOT NULL, decided_by TEXT, decided_at REAL);
CREATE UNIQUE INDEX join_requests_one_pending ON join_requests(boat_id, user_id) WHERE status = 'pending';
CREATE TABLE bookings (
  id TEXT PRIMARY KEY, boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE, created_by TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title TEXT NOT NULL, start_utc REAL NOT NULL, end_utc REAL NOT NULL, capacity INTEGER, notes TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL DEFAULT 0,
  CHECK (end_utc > start_utc));
CREATE INDEX bookings_boat_time ON bookings(boat_id, start_utc);
CREATE TABLE signons (
  booking_id TEXT NOT NULL REFERENCES bookings(id) ON DELETE CASCADE, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE, created_at REAL NOT NULL,
  PRIMARY KEY (booking_id, user_id));
CREATE TABLE share_history (
  id INTEGER PRIMARY KEY, boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  old_share REAL, new_share REAL, created_at REAL NOT NULL);
CREATE INDEX share_history_boat ON share_history(boat_id, id);
CREATE TABLE calendar_feeds (
  user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, token TEXT NOT NULL UNIQUE, created_at REAL NOT NULL);
CREATE TABLE boat_photos (
  boat_id TEXT PRIMARY KEY REFERENCES boats(id) ON DELETE CASCADE, data BLOB NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE password_resets (
  token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE, created_at REAL NOT NULL, expires_at REAL NOT NULL, used_at REAL);
"""

# Version 2 keeps a history of owners' shares (who joined with what, who changed theirs, who left). The owners that exist when it is made start with the share they joined with.
MIGRATE_1_TO_2 = """
CREATE TABLE share_history (
  id INTEGER PRIMARY KEY, boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  old_share REAL, new_share REAL, created_at REAL NOT NULL);
CREATE INDEX share_history_boat ON share_history(boat_id, id);
INSERT INTO share_history (boat_id, user_id, old_share, new_share, created_at) SELECT boat_id, user_id, NULL, share_percent, created_at FROM memberships WHERE role = 'owner';
"""

# Version 3 adds the private calendar-feed links, and when each booking last changed (what the feed tells calendars).
MIGRATE_2_TO_3 = """
CREATE TABLE calendar_feeds (
  user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, token TEXT NOT NULL UNIQUE, created_at REAL NOT NULL);
ALTER TABLE bookings ADD COLUMN updated_at REAL NOT NULL DEFAULT 0;
UPDATE bookings SET updated_at = created_at;
"""

# Version 4 adds a photo for each boat, kept in the database so the nightly backup holds it.
MIGRATE_3_TO_4 = """
CREATE TABLE boat_photos (
  boat_id TEXT PRIMARY KEY REFERENCES boats(id) ON DELETE CASCADE, data BLOB NOT NULL, updated_at REAL NOT NULL);
"""

# Version 5 is for mail: whether a person wants emails about trips, the secret in their one-click unsubscribe link (made for everyone already registered), and password-reset links.
MIGRATE_4_TO_5 = """
ALTER TABLE users ADD COLUMN email_trips INTEGER NOT NULL DEFAULT 1;
ALTER TABLE users ADD COLUMN mail_token TEXT;
UPDATE users SET mail_token = lower(hex(randomblob(24))) WHERE mail_token IS NULL;
CREATE TABLE password_resets (
  token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE, created_at REAL NOT NULL, expires_at REAL NOT NULL, used_at REAL);
"""

# Version 6 keeps a telephone number for each person (those registered before it start without one and are asked for it in Your account).
MIGRATE_5_TO_6 = """
ALTER TABLE users ADD COLUMN phone TEXT NOT NULL DEFAULT '';
"""


MIGRATE_6_TO_7 = """
CREATE TABLE inventory_items (
  id TEXT PRIMARY KEY, boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE, name TEXT NOT NULL,
  category TEXT NOT NULL DEFAULT '', location TEXT NOT NULL DEFAULT '', quantity INTEGER NOT NULL DEFAULT 1 CHECK (quantity >= 0),
  condition TEXT NOT NULL DEFAULT '', serial TEXT NOT NULL DEFAULT '', value_cents INTEGER CHECK (value_cents IS NULL OR value_cents >= 0),
  notes TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL REFERENCES users(id), updated_at REAL NOT NULL);
CREATE INDEX inventory_boat ON inventory_items(boat_id, name);
CREATE TABLE inventory_links (
  id TEXT PRIMARY KEY, item_id TEXT NOT NULL REFERENCES inventory_items(id) ON DELETE CASCADE,
  label TEXT NOT NULL DEFAULT '', url TEXT NOT NULL, created_at REAL NOT NULL);
CREATE INDEX inventory_links_item ON inventory_links(item_id);
CREATE TABLE checklist_templates (
  id TEXT PRIMARY KEY, boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE, name TEXT NOT NULL,
  created_by TEXT NOT NULL REFERENCES users(id), created_at REAL NOT NULL);
CREATE TABLE checklist_template_items (
  template_id TEXT NOT NULL REFERENCES checklist_templates(id) ON DELETE CASCADE, position INTEGER NOT NULL, text TEXT NOT NULL,
  PRIMARY KEY (template_id, position));
CREATE TABLE checklist_runs (
  id TEXT PRIMARY KEY, boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE, name TEXT NOT NULL,
  booking_id TEXT REFERENCES bookings(id) ON DELETE SET NULL, created_by TEXT NOT NULL REFERENCES users(id), created_at REAL NOT NULL);
CREATE TABLE checklist_run_items (
  run_id TEXT NOT NULL REFERENCES checklist_runs(id) ON DELETE CASCADE, position INTEGER NOT NULL, text TEXT NOT NULL,
  checked_by TEXT REFERENCES users(id), checked_at REAL, PRIMARY KEY (run_id, position));
CREATE TABLE engine_hour_readings (
  id TEXT PRIMARY KEY, boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE, date TEXT NOT NULL,
  hours REAL NOT NULL CHECK (hours >= 0), created_by TEXT NOT NULL REFERENCES users(id), created_at REAL NOT NULL);
CREATE INDEX hours_boat ON engine_hour_readings(boat_id);
CREATE TABLE maintenance_schedules (
  id TEXT PRIMARY KEY, boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE, description TEXT NOT NULL,
  every_days INTEGER CHECK (every_days IS NULL OR every_days > 0), every_hours REAL CHECK (every_hours IS NULL OR every_hours > 0),
  last_done_date TEXT, last_done_hours REAL, base_date TEXT NOT NULL, base_hours REAL NOT NULL DEFAULT 0,
  created_by TEXT NOT NULL REFERENCES users(id), created_at REAL NOT NULL,
  CHECK (every_days IS NOT NULL OR every_hours IS NOT NULL));
CREATE TABLE maintenance_entries (
  id TEXT PRIMARY KEY, boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE, date TEXT NOT NULL, engine_hours REAL,
  description TEXT NOT NULL, cost_cents INTEGER CHECK (cost_cents IS NULL OR cost_cents >= 0),
  schedule_id TEXT REFERENCES maintenance_schedules(id) ON DELETE SET NULL,
  created_by TEXT NOT NULL REFERENCES users(id), created_at REAL NOT NULL);
CREATE INDEX maintenance_boat ON maintenance_entries(boat_id, date);
CREATE TABLE boat_gallery (
  id TEXT PRIMARY KEY, boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE, data BLOB NOT NULL,
  caption TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL REFERENCES users(id), created_at REAL NOT NULL);
CREATE INDEX gallery_boat ON boat_gallery(boat_id, created_at);
CREATE TABLE cost_entries (
  id TEXT PRIMARY KEY, boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE, date TEXT NOT NULL, description TEXT NOT NULL,
  category TEXT NOT NULL DEFAULT '', amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
  paid_by TEXT NOT NULL REFERENCES users(id), created_by TEXT NOT NULL REFERENCES users(id), created_at REAL NOT NULL);
CREATE INDEX costs_boat ON cost_entries(boat_id, date);
"""


MIGRATE_7_TO_8 = """
CREATE TABLE ledger_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE,
  source_id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('cost', 'settlement')),
  entry_no INTEGER NOT NULL, date TEXT NOT NULL, memo TEXT NOT NULL DEFAULT '', account TEXT NOT NULL,
  debit_cents INTEGER NOT NULL DEFAULT 0 CHECK (debit_cents >= 0),
  credit_cents INTEGER NOT NULL DEFAULT 0 CHECK (credit_cents >= 0),
  CHECK ((debit_cents > 0) <> (credit_cents > 0)));
CREATE INDEX ledger_boat ON ledger_lines(boat_id, date, id);
CREATE INDEX ledger_source ON ledger_lines(source_id);
"""


MIGRATE_8_TO_9 = """
CREATE TABLE company_accounts (
  boat_id TEXT PRIMARY KEY REFERENCES boats(id) ON DELETE CASCADE, label TEXT NOT NULL,
  updated_by TEXT NOT NULL REFERENCES users(id), updated_at REAL NOT NULL);
DROP INDEX costs_boat;
ALTER TABLE cost_entries RENAME TO cost_entries_old;
CREATE TABLE cost_entries (
  id TEXT PRIMARY KEY, boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE, date TEXT NOT NULL, description TEXT NOT NULL,
  category TEXT NOT NULL DEFAULT '', amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
  paid_by TEXT REFERENCES users(id), paid_by_company INTEGER NOT NULL DEFAULT 0 CHECK (paid_by_company IN (0, 1)),
  created_by TEXT NOT NULL REFERENCES users(id), created_at REAL NOT NULL,
  CHECK ((paid_by IS NOT NULL) <> (paid_by_company = 1)));
INSERT INTO cost_entries (id, boat_id, date, description, category, amount_cents, paid_by, created_by, created_at)
  SELECT id, boat_id, date, description, category, amount_cents, paid_by, created_by, created_at FROM cost_entries_old;
DROP TABLE cost_entries_old;
CREATE INDEX costs_boat ON cost_entries(boat_id, date);
DROP INDEX ledger_boat;
DROP INDEX ledger_source;
ALTER TABLE ledger_lines RENAME TO ledger_lines_old;
CREATE TABLE ledger_lines (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  boat_id TEXT NOT NULL REFERENCES boats(id) ON DELETE CASCADE,
  source_id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('cost', 'settlement', 'contribution')),
  entry_no INTEGER NOT NULL, date TEXT NOT NULL, memo TEXT NOT NULL DEFAULT '', account TEXT NOT NULL,
  debit_cents INTEGER NOT NULL DEFAULT 0 CHECK (debit_cents >= 0),
  credit_cents INTEGER NOT NULL DEFAULT 0 CHECK (credit_cents >= 0),
  CHECK ((debit_cents > 0) <> (credit_cents > 0)));
INSERT INTO ledger_lines SELECT * FROM ledger_lines_old;
DROP TABLE ledger_lines_old;
CREATE INDEX ledger_boat ON ledger_lines(boat_id, date, id);
CREATE INDEX ledger_source ON ledger_lines(source_id);
"""


MIGRATE_9_TO_10 = """
ALTER TABLE boats ADD COLUMN legal_owner TEXT NOT NULL DEFAULT '';
"""


MIGRATE_10_TO_11 = """
ALTER TABLE ledger_lines ADD COLUMN created_by TEXT;
ALTER TABLE ledger_lines ADD COLUMN created_at REAL;
ALTER TABLE ledger_lines ADD COLUMN adjusts TEXT;
ALTER TABLE ledger_lines ADD COLUMN reason TEXT NOT NULL DEFAULT '';
CREATE INDEX ledger_adjusts ON ledger_lines(adjusts);
"""


class StoreError(Exception):
    """A request the store refuses (a duplicate email, an overlapping booking). The message is safe to show the user."""


class Store:
    def __init__(self, path: str) -> None:
        self.path = str(path)
        parent = Path(self.path).parent
        parent.mkdir(parents=True, exist_ok=True)
        if not Path(self.path).exists():
            fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)          # the file exists with its final permissions before anything is written to it
            os.close(fd)
        with self._connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.executescript(SCHEMA)
                db.executescript(MIGRATE_6_TO_7)
                db.executescript(MIGRATE_7_TO_8)
                db.executescript(MIGRATE_8_TO_9)
                db.executescript(MIGRATE_9_TO_10)
                db.executescript(MIGRATE_10_TO_11)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif version in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10):
                if version == 1:
                    db.executescript(MIGRATE_1_TO_2)
                if version in (1, 2):
                    db.executescript(MIGRATE_2_TO_3)
                if version in (1, 2, 3):
                    db.executescript(MIGRATE_3_TO_4)
                if version in (1, 2, 3, 4):
                    db.executescript(MIGRATE_4_TO_5)
                if version < 6:
                    db.executescript(MIGRATE_5_TO_6)
                if version < 7:
                    db.executescript(MIGRATE_6_TO_7)
                if version < 8:
                    db.executescript(MIGRATE_7_TO_8)
                if version < 9:
                    db.executescript(MIGRATE_8_TO_9)
                if version < 10:
                    db.executescript(MIGRATE_9_TO_10)
                db.executescript(MIGRATE_10_TO_11)
                _backfill_ledger(db)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif version != SCHEMA_VERSION:
                raise StoreError(f"the database has schema version {version}; this program expects {SCHEMA_VERSION}")
        os.chmod(self.path, 0o600)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA journal_mode = WAL")
            with db:                                                          # one transaction per call
                yield db

    async def run(self, function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run one of the blocking methods off the event loop."""
        return await asyncio.to_thread(function, *args, **kwargs)

    # ---- users and login sessions -----------------------------------------------------------------------------------------------------------------------------

    def create_user(self, email: str, name: str, password_hash: str, phone: str = "") -> str:
        user_id = uuid.uuid4().hex
        try:
            with self._connect() as db:
                db.execute("INSERT INTO users (id, email, name, password_hash, created_at, mail_token, phone) VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (user_id, email, name, password_hash, time.time(), secrets.token_urlsafe(24), phone))
        except sqlite3.IntegrityError:
            raise StoreError("that email is already registered")
        return user_id

    def user_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        with self._connect() as db:
            row = db.execute("SELECT id, email, name, phone, password_hash FROM users WHERE email = ?", (email,)).fetchone()
        return dict(row) if row else None

    def count_users(self) -> int:
        with self._connect() as db:
            return db.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def accounts_created_since(self, since: float) -> int:
        with self._connect() as db:
            return db.execute("SELECT COUNT(*) FROM users WHERE created_at >= ?", (since,)).fetchone()[0]

    def create_login(self, user_id: str, token_hash: str, lifetime_seconds: float) -> None:
        now = time.time()
        with self._connect() as db:
            db.execute("DELETE FROM auth_sessions WHERE expires_at < ?", (now,))
            db.execute("UPDATE users SET login_count = login_count + 1, last_login_at = ? WHERE id = ?", (now, user_id))
            db.execute("INSERT INTO auth_sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)", (token_hash, user_id, now, now + lifetime_seconds))

    def user_for_login(self, token_hash: str) -> Optional[Dict[str, Any]]:
        with self._connect() as db:
            row = db.execute("SELECT u.id, u.email, u.name, u.phone, u.email_trips FROM auth_sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = ? AND s.expires_at > ?",
                             (token_hash, time.time())).fetchone()
        return dict(row) if row else None

    def end_login(self, token_hash: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,))

    def user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as db:
            row = db.execute("SELECT id, email, name, phone, email_trips, mail_token FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None

    def update_profile(self, user_id: str, name: str, phone: str) -> None:
        with self._connect() as db:
            if not db.execute("UPDATE users SET name = ?, phone = ? WHERE id = ?", (name, phone, user_id)).rowcount:
                raise StoreError("no such user")

    def change_password(self, user_id: str, new_password_hash: str, keep_token_hash: str) -> None:
        """Set a new password and end every login of that person but the one making the change (whoever had the old password is out); their reset links are cancelled."""
        with self._connect() as db:
            db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_password_hash, user_id))
            db.execute("DELETE FROM auth_sessions WHERE user_id = ? AND token_hash != ?", (user_id, keep_token_hash))
            db.execute("DELETE FROM password_resets WHERE user_id = ?", (user_id,))

    def list_users(self) -> List[Dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT u.id, u.email, u.name, u.phone, u.created_at, u.last_login_at, (SELECT COUNT(*) FROM memberships m WHERE m.user_id = u.id) AS boats "
                              "FROM users u ORDER BY u.name COLLATE NOCASE, u.email").fetchall()
        return [dict(r) for r in rows]

    def update_user(self, user_id: str, name: str, email: str, phone: str) -> None:
        """The administrator changes someone's name, email or phone. Changing the email ends that person's logins."""
        try:
            with self._connect() as db:
                old = db.execute("SELECT email FROM users WHERE id = ?", (user_id,)).fetchone()
                if not old:
                    raise StoreError("no such user")
                db.execute("UPDATE users SET name = ?, email = ?, phone = ? WHERE id = ?", (name, email, phone, user_id))
                if old["email"] != email:
                    db.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
                    db.execute("DELETE FROM password_resets WHERE user_id = ?", (user_id,))
        except sqlite3.IntegrityError:
            raise StoreError("that email is already registered")

    def delete_user(self, user_id: str) -> None:
        """Remove an account with its logins, memberships, requests, trips and sign-ons. A person who is the only owner of a boat cannot be removed: the boat would have no owner.
        Boats they added but others own go on, credited to another owner."""
        with self._connect() as db:
            if not db.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone():
                raise StoreError("no such user")
            alone = db.execute("SELECT b.name FROM memberships m JOIN boats b ON b.id = m.boat_id WHERE m.user_id = ? AND m.role = 'owner' "
                               "AND (SELECT COUNT(*) FROM memberships o WHERE o.boat_id = m.boat_id AND o.role = 'owner') = 1 ORDER BY b.name COLLATE NOCASE", (user_id,)).fetchall()
            if alone:
                names = ", ".join(f'"{r["name"]}"' for r in alone)
                raise StoreError(f"this person is the only owner of {names}; delete the boat first, or make someone else an owner")
            db.execute("UPDATE boats SET created_by = (SELECT o.user_id FROM memberships o WHERE o.boat_id = boats.id AND o.role = 'owner' AND o.user_id != ? ORDER BY o.created_at LIMIT 1) "
                       "WHERE created_by = ?", (user_id, user_id))
            db.execute("DELETE FROM users WHERE id = ?", (user_id,))

    # ---- mail: who is told what -------------------------------------------------------------------------------------------------------------------------------

    def boat_owners(self, boat_id: str) -> List[Dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT u.id, u.email, u.name FROM memberships m JOIN users u ON u.id = m.user_id WHERE m.boat_id = ? AND m.role = 'owner' ORDER BY u.name", (boat_id,)).fetchall()
        return [dict(r) for r in rows]

    def boat_members_to_tell(self, boat_id: str, exclude_user_id: str) -> List[Dict[str, Any]]:
        """Everyone on a boat but one person (who is told what happened to it)."""
        with self._connect() as db:
            rows = db.execute("SELECT u.id, u.email, u.name FROM memberships m JOIN users u ON u.id = m.user_id WHERE m.boat_id = ? AND u.id != ? ORDER BY u.name", (boat_id, exclude_user_id)).fetchall()
        return [dict(r) for r in rows]

    def trip_recipients(self, boat_id: str, exclude_user_id: str) -> List[Dict[str, Any]]:
        """The members of a boat, except one, who want to hear about trips; each with the secret of their own unsubscribe link."""
        with self._connect() as db:
            rows = db.execute("SELECT u.id, u.email, u.name, u.mail_token FROM memberships m JOIN users u ON u.id = m.user_id WHERE m.boat_id = ? AND u.id != ? AND u.email_trips = 1 "
                              "ORDER BY u.name", (boat_id, exclude_user_id)).fetchall()
        return [dict(r) for r in rows]

    def set_email_trips(self, user_id: str, wanted: bool) -> None:
        with self._connect() as db:
            db.execute("UPDATE users SET email_trips = ? WHERE id = ?", (1 if wanted else 0, user_id))

    def unsubscribe_trips(self, mail_token: str) -> bool:
        """The one-click link in a trip email: stop trip emails for whoever holds this secret. False when no one does."""
        if not mail_token:
            return False
        with self._connect() as db:
            return db.execute("UPDATE users SET email_trips = 0 WHERE mail_token = ?", (mail_token,)).rowcount > 0

    # ---- forgotten passwords ----------------------------------------------------------------------------------------------------------------------------------

    def create_password_reset(self, user_id: str, token_hash: str, lifetime_seconds: float) -> None:
        now = time.time()
        with self._connect() as db:
            db.execute("DELETE FROM password_resets WHERE expires_at < ? OR used_at IS NOT NULL", (now,))
            db.execute("INSERT INTO password_resets (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)", (token_hash, user_id, now, now + lifetime_seconds))

    def reset_password(self, token_hash: str, new_password_hash: str) -> str:
        """Use a reset link once: set the new password, end every login of that person (whoever had the old password is out), and cancel their other reset links."""
        now = time.time()
        with self._connect() as db:
            row = db.execute("SELECT user_id FROM password_resets WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?", (token_hash, now)).fetchone()
            if not row:
                raise StoreError("this link has expired or was already used; ask for a new one")
            user_id = row["user_id"]
            db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_password_hash, user_id))
            db.execute("UPDATE password_resets SET used_at = ? WHERE token_hash = ?", (now, token_hash))
            db.execute("DELETE FROM password_resets WHERE user_id = ? AND token_hash != ?", (user_id, token_hash))
            db.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
        return user_id

    # ---- boats ------------------------------------------------------------------------------------------------------------------------------------------------

    def create_boat(self, user_id: str, name: str, home_port: str, description: str, timezone: str, share_percent: float, legal_owner: str = "") -> str:
        """A new boat waits for the administrator's approval; its creator is its first owner, with the share they say they hold."""
        _check_share(share_percent)
        boat_id, now = uuid.uuid4().hex, time.time()
        with self._connect() as db:
            db.execute("INSERT INTO boats (id, name, home_port, description, timezone, legal_owner, status, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                       (boat_id, name, home_port, description, timezone, _optional_text(legal_owner, 120), user_id, now))
            db.execute("INSERT INTO memberships (boat_id, user_id, role, share_percent, created_at) VALUES (?, ?, 'owner', ?, ?)", (boat_id, user_id, share_percent, now))
            _log_share(db, boat_id, user_id, None, share_percent, now)
        return boat_id

    def update_boat(self, boat_id: str, name: str, home_port: str, description: str, timezone: str, legal_owner: str = "") -> None:
        """Change a boat's details. Its bookings keep the moment they are at (UTC); a new time zone only changes the days and hours they are shown on.
        The legal owner is whoever holds title: a company, or a person."""
        with self._connect() as db:
            changed = db.execute("UPDATE boats SET name = ?, home_port = ?, description = ?, timezone = ?, legal_owner = ? WHERE id = ?",
                                 (name, home_port, description, timezone, legal_owner, boat_id)).rowcount
        if not changed:
            raise StoreError("no such boat")

    def delete_boat(self, boat_id: str) -> None:
        """Remove a boat with its members, requests, trips, sign-ons, share history and photo."""
        with self._connect() as db:
            if not db.execute("DELETE FROM boats WHERE id = ?", (boat_id,)).rowcount:
                raise StoreError("no such boat")

    def set_photo(self, boat_id: str, data: bytes) -> None:
        """Keep a boat's photo (already checked and re-encoded by photos.process_photo); a new one replaces the old."""
        with self._connect() as db:
            if not db.execute("SELECT 1 FROM boats WHERE id = ?", (boat_id,)).fetchone():
                raise StoreError("no such boat")
            db.execute("INSERT INTO boat_photos (boat_id, data, updated_at) VALUES (?, ?, ?) ON CONFLICT(boat_id) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at",
                       (boat_id, data, time.time()))

    def get_photo(self, boat_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as db:
            row = db.execute("SELECT data, updated_at FROM boat_photos WHERE boat_id = ?", (boat_id,)).fetchone()
        return dict(row) if row else None

    def delete_photo(self, boat_id: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM boat_photos WHERE boat_id = ?", (boat_id,))

    def get_boat(self, boat_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as db:
            row = db.execute(_BOAT_SELECT + " WHERE b.id = ?", (boat_id,)).fetchone()
        return dict(row) if row else None

    def approved_boats(self) -> List[Dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(_BOAT_SELECT + " WHERE b.status = 'approved' ORDER BY b.name COLLATE NOCASE").fetchall()
        return [dict(r) for r in rows]

    def boats_of_user(self, user_id: str) -> List[Dict[str, Any]]:
        """Every boat the user belongs to, approved or not (their own unapproved boat is theirs to see)."""
        with self._connect() as db:
            rows = db.execute(_BOAT_SELECT + " WHERE b.id IN (SELECT boat_id FROM memberships WHERE user_id = ?) ORDER BY b.name COLLATE NOCASE", (user_id,)).fetchall()
        return [dict(r) for r in rows]

    def pending_boats(self) -> List[Dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(_BOAT_SELECT + " WHERE b.status = 'pending' ORDER BY b.created_at").fetchall()
        return [dict(r) for r in rows]

    def decide_boat(self, boat_id: str, approve: bool) -> None:
        with self._connect() as db:
            changed = db.execute("UPDATE boats SET status = ?, decided_at = ? WHERE id = ? AND status = 'pending'",
                                 ("approved" if approve else "rejected", time.time(), boat_id)).rowcount
        if not changed:
            raise StoreError("that boat is not waiting for a decision")

    def set_share(self, boat_id: str, user_id: str, share_percent: float) -> None:
        """An owner changes their own share: lower it whenever they like (that frees room for a new owner), or raise it into room nobody holds."""
        _check_share(share_percent)
        with self._connect() as db:
            row = db.execute("SELECT share_percent FROM memberships WHERE boat_id = ? AND user_id = ? AND role = 'owner'", (boat_id, user_id)).fetchone()
            if not row:
                raise StoreError("only an owner of this boat has a share")
            old = row["share_percent"]
            if abs(share_percent - old) < 1e-9:
                raise StoreError(f"your share is already {old:g}%")
            others = db.execute("SELECT COALESCE(SUM(share_percent), 0) FROM memberships WHERE boat_id = ? AND role = 'owner' AND user_id != ?", (boat_id, user_id)).fetchone()[0]
            if share_percent > 100.0 - others + 1e-9:
                raise StoreError(f"at most {100.0 - others:g}% is available to you: the other owners hold {others:g}%")
            db.execute("UPDATE memberships SET share_percent = ? WHERE boat_id = ? AND user_id = ?", (share_percent, boat_id, user_id))
            _log_share(db, boat_id, user_id, old, share_percent, time.time())

    def share_history(self, boat_id: str, limit: int = 30) -> List[Dict[str, Any]]:
        """The latest changes to the owners' shares, newest first: old is None for someone joining, new is None for someone leaving."""
        with self._connect() as db:
            rows = db.execute("SELECT h.user_id, u.name, h.old_share, h.new_share, h.created_at FROM share_history h JOIN users u ON u.id = h.user_id WHERE h.boat_id = ? "
                              "ORDER BY h.id DESC LIMIT ?", (boat_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def roles_of_user(self, user_id: str) -> Dict[str, str]:
        with self._connect() as db:
            return {r["boat_id"]: r["role"] for r in db.execute("SELECT boat_id, role FROM memberships WHERE user_id = ?", (user_id,)).fetchall()}

    def pending_requests_of_user(self, user_id: str) -> Dict[str, Dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(_REQUEST_SELECT + " WHERE r.user_id = ? AND r.status = 'pending'", (user_id,)).fetchall()
        return {r["boat_id"]: dict(r) for r in rows}

    def members(self, boat_id: str) -> List[Dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT m.user_id, u.name, u.phone, m.role, m.share_percent FROM memberships m JOIN users u ON u.id = m.user_id WHERE m.boat_id = ? "
                              "ORDER BY m.role DESC, m.share_percent DESC, u.name COLLATE NOCASE", (boat_id,)).fetchall()
        return [dict(r) for r in rows]

    def role_of(self, boat_id: str, user_id: str) -> Optional[str]:
        with self._connect() as db:
            row = db.execute("SELECT role FROM memberships WHERE boat_id = ? AND user_id = ?", (boat_id, user_id)).fetchone()
        return row["role"] if row else None

    def remove_member(self, boat_id: str, user_id: str) -> None:
        """Take a member off a boat, with their sign-ons and the bookings they made. A boat always keeps at least one owner."""
        with self._connect() as db:
            row = db.execute("SELECT role, share_percent FROM memberships WHERE boat_id = ? AND user_id = ?", (boat_id, user_id)).fetchone()
            if not row:
                raise StoreError("that person is not a member of this boat")
            if row["role"] == "owner":
                _log_share(db, boat_id, user_id, row["share_percent"], None, time.time())
            if row["role"] == "owner" and db.execute("SELECT COUNT(*) FROM memberships WHERE boat_id = ? AND role = 'owner'", (boat_id,)).fetchone()[0] == 1:
                raise StoreError("a boat must keep at least one owner")
            db.execute("DELETE FROM signons WHERE user_id = ? AND booking_id IN (SELECT id FROM bookings WHERE boat_id = ?)", (user_id, boat_id))
            db.execute("DELETE FROM bookings WHERE boat_id = ? AND created_by = ?", (boat_id, user_id))
            db.execute("DELETE FROM memberships WHERE boat_id = ? AND user_id = ?", (boat_id, user_id))

    # ---- join requests ----------------------------------------------------------------------------------------------------------------------------------------

    def request_join(self, boat_id: str, user_id: str, role: str, share_percent: Optional[float], message: str) -> str:
        if role not in ("owner", "crew"):
            raise StoreError("choose owner or crew")
        if role == "owner":
            _check_share(share_percent)
        else:
            share_percent = None
        request_id = uuid.uuid4().hex
        with self._connect() as db:
            boat = db.execute("SELECT status FROM boats WHERE id = ?", (boat_id,)).fetchone()
            if not boat or boat["status"] != "approved":
                raise StoreError("that boat is not open for requests")
            if db.execute("SELECT 1 FROM memberships WHERE boat_id = ? AND user_id = ?", (boat_id, user_id)).fetchone():
                raise StoreError("you already belong to this boat")
            try:
                db.execute("INSERT INTO join_requests (id, boat_id, user_id, role, share_percent, message, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
                           (request_id, boat_id, user_id, role, share_percent, message, time.time()))
            except sqlite3.IntegrityError:
                raise StoreError("you already have a request waiting for this boat")
        return request_id

    def get_request(self, request_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as db:
            row = db.execute(_REQUEST_SELECT + " WHERE r.id = ?", (request_id,)).fetchone()
        return dict(row) if row else None

    def pending_requests(self, boat_ids: Optional[List[str]] = None, role: Optional[str] = None) -> List[Dict[str, Any]]:
        """Waiting requests, oldest first; for some boats only (None means all), and for one role only (None means both)."""
        clauses, args = ["r.status = 'pending'"], []     # type: List[str], List[Any]
        if boat_ids is not None:
            if not boat_ids:
                return []
            clauses.append("r.boat_id IN (%s)" % ",".join("?" * len(boat_ids)))
            args += boat_ids
        if role:
            clauses.append("r.role = ?")
            args.append(role)
        with self._connect() as db:
            rows = db.execute(_REQUEST_SELECT + " WHERE " + " AND ".join(clauses) + " ORDER BY r.created_at", args).fetchall()
        return [dict(r) for r in rows]

    def request_of_user(self, boat_id: str, user_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as db:
            row = db.execute(_REQUEST_SELECT + " WHERE r.boat_id = ? AND r.user_id = ? AND r.status = 'pending'", (boat_id, user_id)).fetchone()
        return dict(row) if row else None

    def decide_request(self, request_id: str, decider_id: str, approve: bool) -> None:
        """Approving makes the person a member. An owner's share must fit: the shares of a boat's owners may not add up to more than 100%."""
        with self._connect() as db:
            req = db.execute("SELECT * FROM join_requests WHERE id = ? AND status = 'pending'", (request_id,)).fetchone()
            if not req:
                raise StoreError("that request is not waiting for a decision")
            now = time.time()
            if approve:
                if db.execute("SELECT 1 FROM memberships WHERE boat_id = ? AND user_id = ?", (req["boat_id"], req["user_id"])).fetchone():
                    raise StoreError("that person already belongs to this boat")
                if req["role"] == "owner":
                    held = db.execute("SELECT COALESCE(SUM(share_percent), 0) FROM memberships WHERE boat_id = ? AND role = 'owner'", (req["boat_id"],)).fetchone()[0]
                    if held + req["share_percent"] > 100.0 + 1e-9:
                        raise StoreError(f"the owners already hold {held:g}% of this boat, so a {req['share_percent']:g}% share does not fit; "
                                         "an owner must lower their own share first")
                db.execute("INSERT INTO memberships (boat_id, user_id, role, share_percent, created_at) VALUES (?, ?, ?, ?, ?)",
                           (req["boat_id"], req["user_id"], req["role"], req["share_percent"], now))
                if req["role"] == "owner":
                    _log_share(db, req["boat_id"], req["user_id"], None, req["share_percent"], now)
            db.execute("UPDATE join_requests SET status = ?, decided_by = ?, decided_at = ? WHERE id = ?", ("approved" if approve else "declined", decider_id, now, request_id))

    # ---- bookings and sign-ons --------------------------------------------------------------------------------------------------------------------------------

    def create_booking(self, boat_id: str, user_id: str, title: str, start: float, end: float, capacity: Optional[int], notes: str) -> str:
        """The booker is signed on to their own booking. A booking may not overlap another booking of the same boat."""
        _check_times(start, end)
        _check_capacity(capacity, 1)
        booking_id, now = uuid.uuid4().hex, time.time()
        with self._connect() as db:
            _check_no_overlap(db, boat_id, start, end, None)
            db.execute("INSERT INTO bookings (id, boat_id, created_by, title, start_utc, end_utc, capacity, notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (booking_id, boat_id, user_id, title, start, end, capacity, notes, now, now))
            db.execute("INSERT INTO signons (booking_id, user_id, created_at) VALUES (?, ?, ?)", (booking_id, user_id, now))
        return booking_id

    def update_booking(self, booking_id: str, title: str, start: float, end: float, capacity: Optional[int], notes: str) -> None:
        _check_times(start, end)
        with self._connect() as db:
            row = db.execute("SELECT boat_id FROM bookings WHERE id = ?", (booking_id,)).fetchone()
            if not row:
                raise StoreError("that booking does not exist")
            _check_capacity(capacity, db.execute("SELECT COUNT(*) FROM signons WHERE booking_id = ?", (booking_id,)).fetchone()[0])
            _check_no_overlap(db, row["boat_id"], start, end, booking_id)
            db.execute("UPDATE bookings SET title = ?, start_utc = ?, end_utc = ?, capacity = ?, notes = ?, updated_at = ? WHERE id = ?",
                       (title, start, end, capacity, notes, time.time(), booking_id))

    def delete_booking(self, booking_id: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM bookings WHERE id = ?", (booking_id,))

    def get_booking(self, booking_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as db:
            row = db.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
        return dict(row) if row else None

    def bookings_between(self, boat_id: str, start: float, end: float) -> List[Dict[str, Any]]:
        """The boat's bookings that overlap [start, end), earliest first, each with the names of everyone signed on."""
        with self._connect() as db:
            rows = db.execute("SELECT b.id, b.title, b.start_utc, b.end_utc, b.capacity, b.notes, b.created_by, u.name AS created_by_name FROM bookings b "
                              "JOIN users u ON u.id = b.created_by WHERE b.boat_id = ? AND b.start_utc < ? AND b.end_utc > ? ORDER BY b.start_utc, b.id",
                              (boat_id, end, start)).fetchall()
            bookings = [dict(r) for r in rows]
            for booking in bookings:
                crew = db.execute("SELECT s.user_id, u.name FROM signons s JOIN users u ON u.id = s.user_id WHERE s.booking_id = ? ORDER BY s.created_at, u.name",
                                  (booking["id"],)).fetchall()
                booking["aboard"] = [dict(c) for c in crew]
        return bookings

    def sign_on(self, booking_id: str, user_id: str) -> None:
        with self._connect() as db:
            row = db.execute("SELECT capacity FROM bookings WHERE id = ?", (booking_id,)).fetchone()
            if not row:
                raise StoreError("that booking does not exist")
            if db.execute("SELECT 1 FROM signons WHERE booking_id = ? AND user_id = ?", (booking_id, user_id)).fetchone():
                raise StoreError("you are already signed on")
            if row["capacity"] is not None and db.execute("SELECT COUNT(*) FROM signons WHERE booking_id = ?", (booking_id,)).fetchone()[0] >= row["capacity"]:
                raise StoreError("this trip is full")
            db.execute("INSERT INTO signons (booking_id, user_id, created_at) VALUES (?, ?, ?)", (booking_id, user_id, time.time()))
            db.execute("UPDATE bookings SET updated_at = ? WHERE id = ?", (time.time(), booking_id))

    def sign_off(self, booking_id: str, user_id: str) -> None:
        with self._connect() as db:
            booking = db.execute("SELECT created_by FROM bookings WHERE id = ?", (booking_id,)).fetchone()
            if booking and booking["created_by"] == user_id:
                raise StoreError("the person who made a booking stays aboard it; delete the booking instead")
            if not db.execute("DELETE FROM signons WHERE booking_id = ? AND user_id = ?", (booking_id, user_id)).rowcount:
                raise StoreError("that person is not signed on")
            db.execute("UPDATE bookings SET updated_at = ? WHERE id = ?", (time.time(), booking_id))


    # ---- the private calendar feed ----------------------------------------------------------------------------------------------------------------------------

    def feed_token(self, user_id: str) -> str:
        """The secret in the person's calendar-feed address, made on first use. Anyone who holds it can read the person's trips, so it is shown only to them."""
        with self._connect() as db:
            db.execute("INSERT OR IGNORE INTO calendar_feeds (user_id, token, created_at) VALUES (?, ?, ?)", (user_id, secrets.token_urlsafe(32), time.time()))
            return db.execute("SELECT token FROM calendar_feeds WHERE user_id = ?", (user_id,)).fetchone()["token"]

    def reset_feed_token(self, user_id: str) -> str:
        """A new secret; the old address stops working."""
        with self._connect() as db:
            token = secrets.token_urlsafe(32)
            db.execute("INSERT INTO calendar_feeds (user_id, token, created_at) VALUES (?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET token = excluded.token, created_at = excluded.created_at",
                       (user_id, token, time.time()))
        return token

    def user_for_feed(self, token: str) -> Optional[Dict[str, Any]]:
        with self._connect() as db:
            row = db.execute("SELECT u.id, u.name FROM calendar_feeds f JOIN users u ON u.id = f.user_id WHERE f.token = ?", (token,)).fetchone()
        return dict(row) if row else None

    def feed_trips(self, user_id: str, since: float, until: float) -> List[Dict[str, Any]]:
        """Trips of every approved boat the person belongs to that overlap [since, until), earliest first, each with the names aboard."""
        with self._connect() as db:
            rows = db.execute("SELECT k.id, k.boat_id, k.title, k.start_utc, k.end_utc, k.capacity, k.notes, k.updated_at, b.name AS boat_name, b.home_port, u.name AS created_by_name "
                              "FROM bookings k JOIN boats b ON b.id = k.boat_id AND b.status = 'approved' JOIN memberships m ON m.boat_id = b.id AND m.user_id = ? "
                              "JOIN users u ON u.id = k.created_by WHERE k.end_utc > ? AND k.start_utc < ? ORDER BY k.start_utc, k.id", (user_id, since, until)).fetchall()
            trips = [dict(r) for r in rows]
            for trip in trips:
                trip["aboard"] = [r["name"] for r in db.execute("SELECT u.name FROM signons s JOIN users u ON u.id = s.user_id WHERE s.booking_id = ? ORDER BY s.created_at, u.name", (trip["id"],))]
        return trips



    # ---- the boat's workspace: inventory, checklists, maintenance, gallery, costs --------------------------------------------------------------

    def list_inventory(self, boat_id: str) -> List[Dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT i.*, u.name AS updated_by_name FROM inventory_items i JOIN users u ON u.id = i.updated_by "
                              "WHERE i.boat_id = ? ORDER BY i.category COLLATE NOCASE, i.name COLLATE NOCASE", (boat_id,)).fetchall()
            items = [dict(r) for r in rows]
            for item in items:
                item["links"] = [dict(r) for r in db.execute("SELECT id, label, url FROM inventory_links WHERE item_id = ? ORDER BY created_at, id",
                                                             (item["id"],)).fetchall()]
        return items

    def add_inventory_link(self, item_id: str, boat_id: str, label: str, url: str) -> str:
        """A link to a manual or document. Only web addresses are kept; anything else (a file path, a script) is refused."""
        url = _clean_url(url)
        label = _optional_text(label, 120) or url
        link_id = uuid.uuid4().hex
        with self._connect() as db:
            if not db.execute("SELECT 1 FROM inventory_items WHERE id = ? AND boat_id = ?", (item_id, boat_id)).fetchone():
                raise StoreError("that item is not on this boat")
            if db.execute("SELECT COUNT(*) FROM inventory_links WHERE item_id = ?", (item_id,)).fetchone()[0] >= MAX_LINKS_PER_ITEM:
                raise StoreError(f"an item holds at most {MAX_LINKS_PER_ITEM} links")
            db.execute("INSERT INTO inventory_links (id, item_id, label, url, created_at) VALUES (?, ?, ?, ?, ?)", (link_id, item_id, label, url, time.time()))
        return link_id

    def delete_inventory_link(self, link_id: str, item_id: str, boat_id: str) -> None:
        with self._connect() as db:
            cur = db.execute("DELETE FROM inventory_links WHERE id = ? AND item_id = ? AND item_id IN (SELECT id FROM inventory_items WHERE boat_id = ?)",
                             (link_id, item_id, boat_id))
            if cur.rowcount == 0:
                raise StoreError("that link is not on this item")

    def create_inventory_item(self, boat_id: str, user_id: str, fields: Dict[str, Any]) -> str:
        item = _clean_inventory(fields)
        item_id, now = uuid.uuid4().hex, time.time()
        with self._connect() as db:
            _require_boat(db, boat_id)
            db.execute("INSERT INTO inventory_items (id, boat_id, name, category, location, quantity, condition, serial, value_cents, notes, updated_by, updated_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (item_id, boat_id, item["name"], item["category"], item["location"], item["quantity"], item["condition"], item["serial"],
                        item["value_cents"], item["notes"], user_id, now))
        return item_id

    def update_inventory_item(self, item_id: str, boat_id: str, user_id: str, fields: Dict[str, Any]) -> None:
        item = _clean_inventory(fields)
        with self._connect() as db:
            cur = db.execute("UPDATE inventory_items SET name = ?, category = ?, location = ?, quantity = ?, condition = ?, serial = ?, value_cents = ?, "
                             "notes = ?, updated_by = ?, updated_at = ? WHERE id = ? AND boat_id = ?",
                             (item["name"], item["category"], item["location"], item["quantity"], item["condition"], item["serial"], item["value_cents"],
                              item["notes"], user_id, time.time(), item_id, boat_id))
            if cur.rowcount == 0:
                raise StoreError("that item is not on this boat")

    def delete_inventory_item(self, item_id: str, boat_id: str) -> None:
        with self._connect() as db:
            cur = db.execute("DELETE FROM inventory_items WHERE id = ? AND boat_id = ?", (item_id, boat_id))
            if cur.rowcount == 0:
                raise StoreError("that item is not on this boat")

    def list_checklists(self, boat_id: str) -> Dict[str, List[Dict[str, Any]]]:
        with self._connect() as db:
            templates = [dict(r) for r in db.execute("SELECT * FROM checklist_templates WHERE boat_id = ? ORDER BY name COLLATE NOCASE", (boat_id,)).fetchall()]
            for template in templates:
                template["items"] = [r["text"] for r in db.execute("SELECT text FROM checklist_template_items WHERE template_id = ? ORDER BY position",
                                                                    (template["id"],)).fetchall()]
            runs = [dict(r) for r in db.execute("SELECT r.*, b.title AS booking_title FROM checklist_runs r LEFT JOIN bookings b ON b.id = r.booking_id "
                                                "WHERE r.boat_id = ? ORDER BY r.created_at DESC LIMIT 50", (boat_id,)).fetchall()]
            for run in runs:
                run["items"] = [dict(r) for r in db.execute("SELECT i.position, i.text, i.checked_at, u.name AS checked_by_name FROM checklist_run_items i "
                                                            "LEFT JOIN users u ON u.id = i.checked_by WHERE i.run_id = ? ORDER BY i.position", (run["id"],)).fetchall()]
        return {"templates": templates, "runs": runs}

    def create_checklist_template(self, boat_id: str, user_id: str, name: str, items: List[str]) -> str:
        name, lines = _clean_checklist(name, items)
        template_id = uuid.uuid4().hex
        with self._connect() as db:
            _require_boat(db, boat_id)
            db.execute("INSERT INTO checklist_templates (id, boat_id, name, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
                       (template_id, boat_id, name, user_id, time.time()))
            db.executemany("INSERT INTO checklist_template_items (template_id, position, text) VALUES (?, ?, ?)",
                           [(template_id, i, text) for i, text in enumerate(lines)])
        return template_id

    def delete_checklist_template(self, template_id: str, boat_id: str) -> None:
        with self._connect() as db:
            cur = db.execute("DELETE FROM checklist_templates WHERE id = ? AND boat_id = ?", (template_id, boat_id))
            if cur.rowcount == 0:
                raise StoreError("that template is not on this boat")

    def create_checklist_run(self, boat_id: str, user_id: str, name: str, items: List[str], template_id: Optional[str], booking_id: Optional[str]) -> str:
        """A run is a copy: a template's items are copied in, so later changes to the template do not touch a run already in use."""
        with self._connect() as db:
            _require_boat(db, boat_id)
            if template_id:
                row = db.execute("SELECT name FROM checklist_templates WHERE id = ? AND boat_id = ?", (template_id, boat_id)).fetchone()
                if not row:
                    raise StoreError("that template is not on this boat")
                items = [r["text"] for r in db.execute("SELECT text FROM checklist_template_items WHERE template_id = ? ORDER BY position", (template_id,)).fetchall()]
                name = name.strip() or row["name"]
            if booking_id and not db.execute("SELECT 1 FROM bookings WHERE id = ? AND boat_id = ?", (booking_id, boat_id)).fetchone():
                raise StoreError("that booking is not on this boat")
            name, lines = _clean_checklist(name, items)
            run_id = uuid.uuid4().hex
            db.execute("INSERT INTO checklist_runs (id, boat_id, name, booking_id, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                       (run_id, boat_id, name, booking_id, user_id, time.time()))
            db.executemany("INSERT INTO checklist_run_items (run_id, position, text) VALUES (?, ?, ?)", [(run_id, i, text) for i, text in enumerate(lines)])
        return run_id

    def set_checklist_item(self, run_id: str, boat_id: str, position: int, checked: bool, user_id: str) -> None:
        with self._connect() as db:
            if not db.execute("SELECT 1 FROM checklist_runs WHERE id = ? AND boat_id = ?", (run_id, boat_id)).fetchone():
                raise StoreError("that checklist is not on this boat")
            now = time.time() if checked else None
            cur = db.execute("UPDATE checklist_run_items SET checked_by = ?, checked_at = ? WHERE run_id = ? AND position = ?",
                             (user_id if checked else None, now, run_id, position))
            if cur.rowcount == 0:
                raise StoreError("that item is not on this checklist")

    def delete_checklist_run(self, run_id: str, boat_id: str) -> None:
        with self._connect() as db:
            cur = db.execute("DELETE FROM checklist_runs WHERE id = ? AND boat_id = ?", (run_id, boat_id))
            if cur.rowcount == 0:
                raise StoreError("that checklist is not on this boat")

    def maintenance(self, boat_id: str) -> Dict[str, Any]:
        """The raw records for the maintenance page: the readings, the entries (newest first) and the schedules."""
        with self._connect() as db:
            readings = [dict(r) for r in db.execute("SELECT id, date, hours, created_at FROM engine_hour_readings WHERE boat_id = ? ORDER BY date DESC, created_at DESC", (boat_id,)).fetchall()]
            entries = [dict(r) for r in db.execute("SELECT e.*, u.name AS created_by_name FROM maintenance_entries e JOIN users u ON u.id = e.created_by "
                                                   "WHERE e.boat_id = ? ORDER BY e.date DESC, e.created_at DESC", (boat_id,)).fetchall()]
            schedules = [dict(r) for r in db.execute("SELECT * FROM maintenance_schedules WHERE boat_id = ? ORDER BY description COLLATE NOCASE", (boat_id,)).fetchall()]
        return {"readings": readings, "entries": entries, "schedules": schedules}

    def add_hours_reading(self, boat_id: str, user_id: str, date_iso: str, hours: float) -> None:
        _check_date(date_iso)
        _check_hours(hours)
        with self._connect() as db:
            _require_boat(db, boat_id)
            db.execute("INSERT INTO engine_hour_readings (id, boat_id, date, hours, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                       (uuid.uuid4().hex, boat_id, date_iso, hours, user_id, time.time()))

    def add_maintenance_entry(self, boat_id: str, user_id: str, date_iso: str, description: str, engine_hours: Optional[float],
                              cost_cents: Optional[int], schedule_id: Optional[str] = None) -> str:
        _check_date(date_iso)
        description = _required_text(description, "a maintenance entry needs a description", 500)
        if engine_hours is not None:
            _check_hours(engine_hours)
        _check_cents(cost_cents)
        entry_id = uuid.uuid4().hex
        with self._connect() as db:
            _require_boat(db, boat_id)
            if schedule_id and not db.execute("SELECT 1 FROM maintenance_schedules WHERE id = ? AND boat_id = ?", (schedule_id, boat_id)).fetchone():
                raise StoreError("that schedule is not on this boat")
            db.execute("INSERT INTO maintenance_entries (id, boat_id, date, engine_hours, description, cost_cents, schedule_id, created_by, created_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (entry_id, boat_id, date_iso, engine_hours, description, cost_cents, schedule_id, user_id, time.time()))
        return entry_id

    def create_schedule(self, boat_id: str, user_id: str, description: str, every_days: Optional[int], every_hours: Optional[float],
                        today_iso: str, current_hours: Optional[float]) -> str:
        description = _required_text(description, "a schedule needs a description", 200)
        if every_days is None and every_hours is None:
            raise StoreError("a schedule repeats every so many days, every so many engine hours, or both")
        if every_days is not None and every_days < 1:
            raise StoreError("a schedule's days must be at least 1")
        if every_hours is not None and every_hours <= 0:
            raise StoreError("a schedule's engine hours must be more than 0")
        _check_date(today_iso)
        schedule_id = uuid.uuid4().hex
        with self._connect() as db:
            _require_boat(db, boat_id)
            db.execute("INSERT INTO maintenance_schedules (id, boat_id, description, every_days, every_hours, base_date, base_hours, created_by, created_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (schedule_id, boat_id, description, every_days, every_hours, today_iso,
                                                             float(current_hours or 0.0), user_id, time.time()))
        return schedule_id

    def delete_schedule(self, schedule_id: str, boat_id: str) -> None:
        with self._connect() as db:
            cur = db.execute("DELETE FROM maintenance_schedules WHERE id = ? AND boat_id = ?", (schedule_id, boat_id))
            if cur.rowcount == 0:
                raise StoreError("that schedule is not on this boat")

    def complete_schedule(self, schedule_id: str, boat_id: str, user_id: str, date_iso: str, engine_hours: Optional[float], cost_cents: Optional[int]) -> str:
        """Record that a schedule was done: a maintenance entry, and the schedule's next due point moves from that date and those hours."""
        _check_date(date_iso)
        if engine_hours is not None:
            _check_hours(engine_hours)
        _check_cents(cost_cents)
        with self._connect() as db:
            row = db.execute("SELECT description, every_hours FROM maintenance_schedules WHERE id = ? AND boat_id = ?", (schedule_id, boat_id)).fetchone()
            if not row:
                raise StoreError("that schedule is not on this boat")
            if row["every_hours"] is not None and engine_hours is None:
                raise StoreError("record the engine hours when it is done: this schedule repeats by engine hours")
            entry_id = uuid.uuid4().hex
            db.execute("INSERT INTO maintenance_entries (id, boat_id, date, engine_hours, description, cost_cents, schedule_id, created_by, created_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (entry_id, boat_id, date_iso, engine_hours, row["description"], cost_cents, schedule_id, user_id, time.time()))
            db.execute("UPDATE maintenance_schedules SET last_done_date = ?, last_done_hours = ? WHERE id = ?", (date_iso, engine_hours, schedule_id))
        return entry_id

    def list_gallery(self, boat_id: str) -> List[Dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT id, caption, created_at FROM boat_gallery WHERE boat_id = ? ORDER BY created_at, id", (boat_id,)).fetchall()
        return [dict(r) for r in rows]

    def gallery_image(self, boat_id: str, photo_id: str) -> Optional[bytes]:
        with self._connect() as db:
            row = db.execute("SELECT data FROM boat_gallery WHERE id = ? AND boat_id = ?", (photo_id, boat_id)).fetchone()
        return bytes(row["data"]) if row else None

    def add_gallery_photo(self, boat_id: str, user_id: str, data: bytes, caption: str) -> str:
        """`data` must already be checked and re-encoded by photos.process_photo."""
        caption = _optional_text(caption, 300)
        photo_id = uuid.uuid4().hex
        with self._connect() as db:
            _require_boat(db, boat_id)
            if db.execute("SELECT COUNT(*) FROM boat_gallery WHERE boat_id = ?", (boat_id,)).fetchone()[0] >= MAX_GALLERY_PHOTOS:
                raise StoreError(f"a boat's gallery holds at most {MAX_GALLERY_PHOTOS} photos; remove one first")
            db.execute("INSERT INTO boat_gallery (id, boat_id, data, caption, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                       (photo_id, boat_id, data, caption, user_id, time.time()))
        return photo_id

    def update_gallery_caption(self, photo_id: str, boat_id: str, caption: str) -> None:
        caption = _optional_text(caption, 300)
        with self._connect() as db:
            cur = db.execute("UPDATE boat_gallery SET caption = ? WHERE id = ? AND boat_id = ?", (caption, photo_id, boat_id))
            if cur.rowcount == 0:
                raise StoreError("that photo is not in this boat's gallery")

    def delete_gallery_photo(self, photo_id: str, boat_id: str) -> None:
        with self._connect() as db:
            cur = db.execute("DELETE FROM boat_gallery WHERE id = ? AND boat_id = ?", (photo_id, boat_id))
            if cur.rowcount == 0:
                raise StoreError("that photo is not in this boat's gallery")

    def list_costs(self, boat_id: str) -> List[Dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT c.*, CASE WHEN c.paid_by_company = 1 THEN 'Company account' ELSE u.name END AS paid_by_name "
                              "FROM cost_entries c LEFT JOIN users u ON u.id = c.paid_by "
                              "WHERE c.boat_id = ? ORDER BY c.date DESC, c.created_at DESC", (boat_id,)).fetchall()
        return [dict(r) for r in rows]

    def add_cost(self, boat_id: str, user_id: str, date_iso: str, description: str, category: str, amount_cents: int,
                 paid_by: Optional[str], paid_by_company: bool = False) -> str:
        _check_date(date_iso)
        description = _required_text(description, "a cost needs a description", 200)
        category = _optional_text(category, 60)
        if not isinstance(amount_cents, int) or amount_cents <= 0:
            raise StoreError("a cost must be more than zero")
        cost_id = uuid.uuid4().hex
        with self._connect() as db:
            _require_boat(db, boat_id)
            if paid_by_company:
                if not db.execute("SELECT 1 FROM company_accounts WHERE boat_id = ?", (boat_id,)).fetchone():
                    raise StoreError("set up the company bank account before recording a cost it pays")
                db.execute("INSERT INTO cost_entries (id, boat_id, date, description, category, amount_cents, paid_by, paid_by_company, created_by, created_at) "
                           "VALUES (?, ?, ?, ?, ?, ?, NULL, 1, ?, ?)", (cost_id, boat_id, date_iso, description, category, amount_cents, user_id, time.time()))
                owners = _owners_by_boat(db).get(boat_id, [])
                if not owners:
                    raise StoreError("a boat needs an owner before its costs can be shared")
                _post_ledger(db, boat_id, cost_id, "cost", date_iso, description, ledger.company_cost_entries(amount_cents, category, owners), user_id)
                return cost_id
            owners = _owners_by_boat(db).get(boat_id, [])
            if not any(uid == paid_by for uid, _ in owners):
                raise StoreError("the person who paid must be an owner of this boat; crew do not share costs")
            db.execute("INSERT INTO cost_entries (id, boat_id, date, description, category, amount_cents, paid_by, paid_by_company, created_by, created_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)", (cost_id, boat_id, date_iso, description, category, amount_cents, paid_by, user_id, time.time()))
            _post_ledger(db, boat_id, cost_id, "cost", date_iso, description, ledger.cost_entries(amount_cents, category, paid_by, owners), user_id)
        return cost_id

    def set_company_account(self, boat_id: str, user_id: str, label: str) -> None:
        label = _required_text(label, "the company account needs a name", 120)
        if re.search(r"\d{5,}", label):
            raise StoreError("enter the account name and only its last four digits, never the full account number")
        with self._connect() as db:
            _require_boat(db, boat_id)
            db.execute("INSERT INTO company_accounts (boat_id, label, updated_by, updated_at) VALUES (?, ?, ?, ?) "
                       "ON CONFLICT(boat_id) DO UPDATE SET label = excluded.label, updated_by = excluded.updated_by, updated_at = excluded.updated_at",
                       (boat_id, label, user_id, time.time()))

    def company_account(self, boat_id: str) -> Optional[str]:
        with self._connect() as db:
            row = db.execute("SELECT label FROM company_accounts WHERE boat_id = ?", (boat_id,)).fetchone()
        return row["label"] if row else None

    def add_boat_value(self, boat_id: str, user_id: str, date_iso: str, memo: str, amount_cents: int, member: str) -> str:
        _check_date(date_iso)
        memo = _optional_text(memo, 200)
        if not isinstance(amount_cents, int) or amount_cents <= 0:
            raise StoreError("the boat's value must be more than zero")
        value_id = uuid.uuid4().hex
        with self._connect() as db:
            _require_boat(db, boat_id)
            if not any(uid == member for uid, _ in _owners_by_boat(db).get(boat_id, [])):
                raise StoreError("the boat is contributed by an owner of this boat")
            _post_ledger(db, boat_id, value_id, "contribution", date_iso, memo or "Boat contributed to the company",
                         [ledger.boat_entry(amount_cents, member)], user_id)
        return value_id

    def add_contribution(self, boat_id: str, user_id: str, date_iso: str, memo: str, amount_cents: int, member: str) -> str:
        _check_date(date_iso)
        memo = _optional_text(memo, 200)
        if not isinstance(amount_cents, int) or amount_cents <= 0:
            raise StoreError("a payment into the company must be more than zero")
        contribution_id = uuid.uuid4().hex
        with self._connect() as db:
            _require_boat(db, boat_id)
            if not db.execute("SELECT 1 FROM company_accounts WHERE boat_id = ?", (boat_id,)).fetchone():
                raise StoreError("set up the company bank account before recording a payment into it")
            if not any(uid == member for uid, _ in _owners_by_boat(db).get(boat_id, [])):
                raise StoreError("a payment into the company is by an owner of this boat")
            _post_ledger(db, boat_id, contribution_id, "contribution", date_iso, memo or "Paid into company account",
                         [ledger.contribution_entry(amount_cents, member)], user_id)
        return contribution_id

    def delete_cost(self, cost_id: str, boat_id: str, user_id: str) -> None:
        """Remove a cost from the lists. Its journal entries are reversed, not erased: the reversal says who removed it and when."""
        with self._connect() as db:
            cur = db.execute("DELETE FROM cost_entries WHERE id = ? AND boat_id = ?", (cost_id, boat_id))
            if cur.rowcount == 0:
                raise StoreError("that cost is not on this boat")
            _reverse(db, boat_id, cost_id, user_id, "Cost removed from the lists")

    def reverse_entry(self, boat_id: str, user_id: str, source_id: str, reason: str) -> str:
        """Adjust a journal entry: post the opposite lines, flagged with who did it, when, and why. The original stays in the journal."""
        reason = _required_text(reason, "say why the entry is being reversed", 200)
        with self._connect() as db:
            _require_boat(db, boat_id)
            return _reverse(db, boat_id, source_id, user_id, reason)

    def add_settlement(self, boat_id: str, user_id: str, date_iso: str, memo: str, amount_cents: int, from_user: str, to_user: str) -> str:
        _check_date(date_iso)
        memo = _optional_text(memo, 200)
        if not isinstance(amount_cents, int) or amount_cents <= 0:
            raise StoreError("a settlement must be more than zero")
        if from_user == to_user:
            raise StoreError("a settlement needs two different owners")
        settlement_id = uuid.uuid4().hex
        with self._connect() as db:
            _require_boat(db, boat_id)
            owners = {uid for uid, _ in _owners_by_boat(db).get(boat_id, [])}
            if from_user not in owners or to_user not in owners:
                raise StoreError("a settlement is only between owners of this boat")
            _post_ledger(db, boat_id, settlement_id, "settlement", date_iso, memo or "Settlement",
                         [ledger.settlement_entry(amount_cents, from_user, to_user)], user_id)
        return settlement_id

    def ledger_lines(self, boat_id: str) -> List[Dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT l.*, u.name AS created_by_name FROM ledger_lines l LEFT JOIN users u ON u.id = l.created_by "
                              "WHERE l.boat_id = ? ORDER BY l.date, l.source_id, l.entry_no, l.id", (boat_id,)).fetchall()
        return [dict(r) for r in rows]


_BOAT_SELECT = """SELECT b.id, b.name, b.home_port, b.description, b.timezone, b.legal_owner, b.status, b.created_by, b.created_at,
  (SELECT COUNT(*) FROM memberships m WHERE m.boat_id = b.id AND m.role = 'owner') AS owner_count,
  (SELECT COUNT(*) FROM memberships m WHERE m.boat_id = b.id AND m.role = 'crew') AS crew_count,
  (SELECT COALESCE(SUM(share_percent), 0) FROM memberships m WHERE m.boat_id = b.id AND m.role = 'owner') AS owner_share_total,
  (SELECT updated_at FROM boat_photos p WHERE p.boat_id = b.id) AS photo_updated
  FROM boats b"""

_REQUEST_SELECT = """SELECT r.id, r.boat_id, b.name AS boat_name, r.user_id, u.name AS user_name, r.role, r.share_percent, r.message, r.status, r.created_at
  FROM join_requests r JOIN boats b ON b.id = r.boat_id JOIN users u ON u.id = r.user_id"""



MAX_GALLERY_PHOTOS = 200
MAX_LINKS_PER_ITEM = 20


def _clean_url(value: Any) -> str:
    """Only http and https addresses, at most 500 characters, with no spaces."""
    url = str(value or "").strip()
    if not url or len(url) > 500 or any(ch.isspace() for ch in url):
        raise StoreError("a link must be a web address (http or https) of at most 500 characters, with no spaces")
    if not (url.startswith("https://") or url.startswith("http://")) or len(url.split("://", 1)[1]) == 0:
        raise StoreError("a link must start with https:// or http://")
    return url


def _reverse(db: sqlite3.Connection, boat_id: str, source_id: str, user_id: str, reason: str) -> str:
    rows = db.execute("SELECT entry_no, date, kind, memo, account, debit_cents, credit_cents, adjusts FROM ledger_lines "
                      "WHERE source_id = ? AND boat_id = ? ORDER BY entry_no, id", (source_id, boat_id)).fetchall()
    if not rows:
        raise StoreError("that entry is not in this boat's ledger")
    if rows[0]["adjusts"] is not None:
        raise StoreError("an adjustment cannot itself be reversed; enter the correction as a new entry")
    if db.execute("SELECT 1 FROM ledger_lines WHERE adjusts = ? AND boat_id = ? LIMIT 1", (source_id, boat_id)).fetchone():
        raise StoreError("that entry has already been reversed")
    reversal_id = uuid.uuid4().hex
    entries: Dict[int, Dict] = {}
    for r in rows:
        entry = entries.setdefault(r["entry_no"], {"memo": f"Reversal: {reason}", "lines": []})
        entry["lines"].append({"account": r["account"], "debit_cents": r["credit_cents"], "credit_cents": r["debit_cents"]})
    _post_ledger(db, boat_id, reversal_id, rows[0]["kind"], time.strftime("%Y-%m-%d"), f"Reversal: {reason}",
                 [entries[k] for k in sorted(entries)], user_id, adjusts=source_id, reason=reason)
    return reversal_id


def _owners_by_boat(db: sqlite3.Connection) -> Dict[str, List[Tuple[str, float]]]:
    out: Dict[str, List[Tuple[str, float]]] = {}
    for row in db.execute("SELECT boat_id, user_id, share_percent FROM memberships WHERE role = 'owner' ORDER BY boat_id, user_id"):
        out.setdefault(row["boat_id"], []).append((row["user_id"], float(row["share_percent"])))
    return out


def _post_ledger(db: sqlite3.Connection, boat_id: str, source_id: str, kind: str, date_iso: str, memo: str, entries: List[Dict],
                 user_id: Optional[str], adjusts: Optional[str] = None, reason: str = "") -> None:
    """Record journal lines. Every line says who posted it and when; an adjustment also names the entry it adjusts."""
    now = time.time()
    for entry_no, entry in enumerate(entries, start=1):
        for line in entry["lines"]:
            db.execute("INSERT INTO ledger_lines (boat_id, source_id, kind, entry_no, date, memo, account, debit_cents, credit_cents, "
                       "created_by, created_at, adjusts, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (boat_id, source_id, kind, entry_no, date_iso, memo or entry["memo"], line["account"],
                        line["debit_cents"], line["credit_cents"], user_id, now, adjusts, reason))


def _backfill_ledger(db: sqlite3.Connection) -> None:
    """Post every existing cost that is not yet in the ledger. A cost is split among the boat's owners as they stand now,
    which is how the balances were always worked out. A cost paid by someone who is no longer an owner is not posted."""
    owners = _owners_by_boat(db)
    posted = {r[0] for r in db.execute("SELECT DISTINCT source_id FROM ledger_lines WHERE kind = 'cost'")}
    for row in db.execute("SELECT id, boat_id, date, description, category, amount_cents, paid_by FROM cost_entries").fetchall():
        boat_owners = owners.get(row["boat_id"], [])
        if row["id"] in posted or not any(uid == row["paid_by"] for uid, _ in boat_owners):
            continue
        entries = ledger.cost_entries(row["amount_cents"], row["category"], row["paid_by"], boat_owners)
        _post_ledger(db, row["boat_id"], row["id"], "cost", row["date"], row["description"], entries, None)


def _require_boat(db: sqlite3.Connection, boat_id: str) -> None:
    if not db.execute("SELECT 1 FROM boats WHERE id = ?", (boat_id,)).fetchone():
        raise StoreError("no such boat")


def _required_text(value: Any, message: str, limit: int) -> str:
    text = str(value or "").strip()
    if not text:
        raise StoreError(message)
    if len(text) > limit:
        raise StoreError(f"that is too long (at most {limit} characters)")
    return text


def _optional_text(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) > limit:
        raise StoreError(f"that is too long (at most {limit} characters)")
    return text


def _check_date(value: str) -> None:
    try:
        date.fromisoformat(value)
    except (TypeError, ValueError):
        raise StoreError("the date must be a real date")


def _check_hours(hours: float) -> None:
    if not isinstance(hours, (int, float)) or hours < 0 or hours > 1_000_000:
        raise StoreError("engine hours must be a number from 0 to 1,000,000")


def _check_cents(cents: Optional[int]) -> None:
    if cents is not None and (not isinstance(cents, int) or cents < 0):
        raise StoreError("a cost must be zero or more")


def _clean_inventory(fields: Dict[str, Any]) -> Dict[str, Any]:
    quantity = fields.get("quantity", 1)
    if not isinstance(quantity, int) or quantity < 0:
        raise StoreError("quantity must be a whole number, zero or more")
    value = fields.get("value_cents")
    _check_cents(value)
    return {
        "name": _required_text(fields.get("name"), "an item needs a name", 200),
        "category": _optional_text(fields.get("category"), 60),
        "location": _optional_text(fields.get("location"), 120),
        "quantity": quantity,
        "condition": _optional_text(fields.get("condition"), 60),
        "serial": _optional_text(fields.get("serial"), 120),
        "value_cents": value,
        "notes": _optional_text(fields.get("notes"), 1000),
    }


def _clean_checklist(name: str, items: List[str]) -> Tuple[str, List[str]]:
    name = _required_text(name, "a checklist needs a name", 120)
    lines = [str(item).strip() for item in items if str(item).strip()]
    if not lines:
        raise StoreError("a checklist needs at least one item")
    if len(lines) > 200 or any(len(line) > 200 for line in lines):
        raise StoreError("a checklist holds at most 200 items of 200 characters each")
    return name, lines


def _log_share(db: sqlite3.Connection, boat_id: str, user_id: str, old: Optional[float], new: Optional[float], when: float) -> None:
    db.execute("INSERT INTO share_history (boat_id, user_id, old_share, new_share, created_at) VALUES (?, ?, ?, ?, ?)", (boat_id, user_id, old, new, when))


def _check_share(share: Optional[float]) -> None:
    if share is None or not (0 < share <= 100):
        raise StoreError("an owner's share must be more than 0% and at most 100%")


def _check_times(start: float, end: float) -> None:
    if end - start < MIN_BOOKING_SECONDS:
        raise StoreError("a booking must last at least 15 minutes and end after it starts")
    if end - start > MAX_BOOKING_SECONDS:
        raise StoreError("a booking may last at most 30 days")


def _check_capacity(capacity: Optional[int], aboard: int) -> None:
    if capacity is not None and capacity < max(1, aboard):
        raise StoreError(f"the limit cannot be below the {max(1, aboard)} already aboard")


def _check_no_overlap(db: sqlite3.Connection, boat_id: str, start: float, end: float, ignore_id: Optional[str]) -> None:
    clash = db.execute("SELECT b.title, u.name FROM bookings b JOIN users u ON u.id = b.created_by WHERE b.boat_id = ? AND b.start_utc < ? AND b.end_utc > ? AND b.id IS NOT ? "
                       "ORDER BY b.start_utc LIMIT 1", (boat_id, end, start, ignore_id)).fetchone()
    if clash:
        raise StoreError(f"the boat is already booked then: {clash['title']} ({clash['name']})")
