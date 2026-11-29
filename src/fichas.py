"""Local credits for new addresses assigned by opencodebypass from shared connections."""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

from ouc_common import DEST_DIR, L, append_log

WALLET_FILE = DEST_DIR / "fichas.db"
SHARED_MODES = frozenset({"warp", "clean", "tor"})
HOLD_SECONDS = 15 * 60  # recover reservations left by interrupted IP changes


@dataclass(frozen=True)
class Policy:
    capacity: int
    refill_seconds: int
    bad_day_bonus: int
    bad_day_after: int

    @property
    def active(self) -> bool:
        return self.capacity > 0 and self.refill_seconds > 0


# Fill in these values after reviewing the usage figures. A zero capacity leaves measurement on.
POLICY = Policy(capacity=0, refill_seconds=0, bad_day_bonus=0, bad_day_after=0)


@dataclass
class AddressChange:
    retry_at: int = 0
    used: bool = False


@contextmanager
def _transaction():
    WALLET_FILE.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(WALLET_FILE, timeout=3)
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS balance (id INTEGER PRIMARY KEY, amount INTEGER, refill INTEGER, bonus_day TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS holds (id INTEGER PRIMARY KEY AUTOINCREMENT, expires INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS history (at INTEGER, kind TEXT, amount INTEGER)")
            yield db
    finally:
        db.close()


def _event(db: sqlite3.Connection, now: int, kind: str, amount: int) -> None:
    db.execute("INSERT INTO history VALUES (?, ?, ?)", (now, kind, amount))
    db.execute("DELETE FROM history WHERE at < ?", (now - 30 * 86400,))


def _balance(db: sqlite3.Connection, now: int) -> tuple[int, int, str]:
    row = db.execute("SELECT amount, refill, bonus_day FROM balance WHERE id=1").fetchone()
    amount, anchor, bonus_day = row if row else (POLICY.capacity, now, "")
    amount = min(amount, POLICY.capacity)
    anchor = min(anchor, now)
    gained = min(POLICY.capacity - amount, (now - anchor) // POLICY.refill_seconds)
    if gained:
        amount += gained
        anchor += gained * POLICY.refill_seconds
        _event(db, anchor, "refill", gained)
    if amount == POLICY.capacity:
        anchor = now
    db.execute("INSERT OR REPLACE INTO balance VALUES (1, ?, ?, ?)", (amount, anchor, bonus_day))
    return amount, anchor, bonus_day


def _holds(db: sqlite3.Connection, now: int) -> tuple[int, int | None]:
    db.execute("DELETE FROM holds WHERE expires <= ?", (now,))
    return db.execute("SELECT COUNT(*), MIN(expires) FROM holds").fetchone()


def _reserve(now: int) -> tuple[int | None, int]:
    with _transaction() as db:
        amount, anchor, _ = _balance(db, now)
        held, expires = _holds(db, now)
        if amount > held:
            token = db.execute("INSERT INTO holds (expires) VALUES (?)", (now + HOLD_SECONDS,)).lastrowid
            return token, 0
        refill = anchor + POLICY.refill_seconds if amount < POLICY.capacity else None
        return None, min(t for t in (refill, expires) if t is not None)


def _record(now: int, token: int | None, used: bool) -> None:
    with _transaction() as db:
        if token is not None:
            if not db.execute("DELETE FROM holds WHERE id=?", (token,)).rowcount:
                return
            if used:
                amount, _, _ = _balance(db, now)
                db.execute("UPDATE balance SET amount=? WHERE id=1", (max(0, amount - 1),))
                _event(db, now, "spent", 1)
        elif used:
            _event(db, now, "ip", 1)


def _log_error(exc: Exception) -> None:
    try:
        append_log(DEST_DIR / "logs" / "fichas.log", f"could not read or update credits: {exc}")
    except OSError:
        pass


@contextmanager
def address_change(mode: str):
    """Reserve one credit before changing a shared address. The caller marks a new IP with `used`."""
    change = AddressChange()
    if mode not in SHARED_MODES:
        yield change
        return

    token = None
    if POLICY.active:
        try:
            token, change.retry_at = _reserve(int(time.time()))
        except (OSError, sqlite3.Error) as exc:
            _log_error(exc)
            change.retry_at = int(time.time()) + 60
    try:
        yield change
    finally:
        if not change.retry_at and (token is not None or change.used):
            try:
                _record(int(time.time()), token, change.used)
            except (OSError, sqlite3.Error) as exc:
                _log_error(exc)


def grant_bad_day_bonus(spent_in_a_row: int, now: int | None = None) -> None:
    if not POLICY.active or POLICY.bad_day_bonus <= 0 or not 0 < POLICY.bad_day_after <= spent_in_a_row:
        return
    now = int(time.time()) if now is None else now
    day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
    try:
        with _transaction() as db:
            amount, _, last_day = _balance(db, now)
            bonus = min(POLICY.bad_day_bonus, POLICY.capacity - amount)
            if bonus and day > last_day:
                db.execute("UPDATE balance SET amount=?, bonus_day=? WHERE id=1", (amount + bonus, day))
                _event(db, now, "bonus", bonus)
    except (OSError, sqlite3.Error) as exc:
        _log_error(exc)


def snapshot(now: int | None = None) -> dict:
    now = int(time.time()) if now is None else now
    result = {"active": POLICY.active, "used_today": 0, "history": []}
    if not POLICY.active and not WALLET_FILE.exists():
        return result
    midnight = int(datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    with _transaction() as db:
        if POLICY.active:
            amount, anchor, _ = _balance(db, now)
            held, _ = _holds(db, now)
            result.update(balance=max(0, amount - held), capacity=POLICY.capacity,
                          next_refill=anchor + POLICY.refill_seconds if amount < POLICY.capacity else 0)
        result["used_today"] = db.execute(
            "SELECT COUNT(*) FROM history WHERE at >= ? AND kind IN ('ip', 'spent')", (midnight,)
        ).fetchone()[0]
        result["history"] = [
            {"at": at, "kind": kind, "amount": amount}
            for at, kind, amount in db.execute("SELECT at, kind, amount FROM history ORDER BY at DESC, rowid DESC LIMIT 16")
        ]
    return result


def waiting_message() -> str:
    return L("No credits available right now. See the next refill under Credits.",
             "Ahora mismo no hay fichas disponibles. Consulta la próxima recarga en Fichas.")
