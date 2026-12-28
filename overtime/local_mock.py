"""Synthetic host integrations. No system login, browser access, or external model routes."""

import os
import secrets
import sqlite3
from contextlib import closing
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .client import RequestError


def cents(value):
    try:
        usd = Decimal(str(value))
        if usd.is_finite() and 0 <= usd <= 500 and usd.as_tuple().exponent >= -2:
            return int(usd * 100)
    except InvalidOperation:
        pass
    raise RequestError("QUOTA_ERROR")


def money(amount):
    return f"{amount // 100}.{amount % 100:02d}"


class MockDPS:
    """Opaque, memory-only synthetic grant. Never pass this object to the runner."""

    def __init__(self):
        self.clear()

    def clear(self):
        self._credential = None
        self.expires = 0

    def check_identity(self, subject, options):
        if options.get("auth", "ok") != "ok":
            self.clear()
            raise RequestError("AUTH_REQUIRED")
        if options.get("auth_subject", subject) != subject:
            self.clear()
            raise RequestError("SUBJECT_MISMATCH")

    def authorize(self, subject, now, options):
        self.check_identity(subject, options)
        if now + 5 >= self.expires:
            self.clear()
            ttl = options.get("auth_seconds", 3600)
            if type(ttl) is not int or not 5 < ttl <= 86400:
                raise RequestError("AUTH_REQUIRED")
            self._credential = secrets.token_bytes(32)
            self.expires = now + ttl

    def valid(self, now):
        return self._credential is not None and now < self.expires


class MockLedger:
    """One durable ledger for the local Quota CLI and Gateway emulators.

    Each account/period has an initial balance. A UNIQUE call id and SQLite
    write transaction prevent double debits, including across local devices.
    """

    def __init__(self, path):
        self.path = Path(path)

    def _open(self):
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
        db = sqlite3.connect(self.path)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS accounts (
                subject TEXT, period TEXT, balance INTEGER CHECK(balance BETWEEN 0 AND 50000),
                created INTEGER, PRIMARY KEY(subject, period));
            CREATE TABLE IF NOT EXISTS payments (
                id TEXT PRIMARY KEY, subject TEXT, period TEXT, cost INTEGER, created INTEGER);
            CREATE TABLE IF NOT EXISTS pending_debits (
                id TEXT PRIMARY KEY, subject TEXT, period TEXT, charged INTEGER NOT NULL);
        """)
        return db

    def read(self, subject, period, now, options):
        if (options.get("quota", "ok") != "ok" or options.get("quota_subject", subject) != subject
                or options.get("quota_period", period) != period):
            raise RequestError("QUOTA_ERROR")
        initial = cents(options.get("remaining_usd", "500.00"))
        with closing(self._open()) as db, db:
            cutoff = now - 180 * 86400
            db.execute("""DELETE FROM payments WHERE created < ?
                          AND id NOT IN (SELECT id FROM pending_debits)""", (cutoff,))
            db.execute("DELETE FROM accounts WHERE created < ? AND period != ?", (cutoff, period))
            db.execute("INSERT OR IGNORE INTO accounts VALUES (?,?,?,?)",
                       (subject, period, initial, now))
            return db.execute("SELECT balance FROM accounts WHERE subject=? AND period=?",
                              (subject, period)).fetchone()[0]

    def prepare(self, subject, period, call_id):
        """A missing payment is evidence only with the original durable marker."""
        with closing(self._open()) as db, db:
            db.execute("INSERT INTO pending_debits VALUES (?,?,?,0)", (call_id, subject, period))

    def confirm(self, call_id):
        if self.path.is_file():
            with closing(self._open()) as db, db:
                db.execute("DELETE FROM pending_debits WHERE id=?", (call_id,))

    def debit(self, subject, period, call_id, cost, now):
        if not 0 < cost <= 50000:
            raise RequestError("QUOTA_ERROR")
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM payments WHERE id=?", (call_id,)).fetchone():
                raise RequestError("DUPLICATE_CALL")
            changed = db.execute("""UPDATE accounts SET balance=balance-?
                                    WHERE subject=? AND period=? AND balance>=?""",
                                 (cost, subject, period, cost)).rowcount
            if not changed:
                raise RequestError("NO_BALANCE")
            db.execute("INSERT INTO payments VALUES (?,?,?,?,?)", (call_id, subject, period, cost, now))
            db.execute("UPDATE pending_debits SET charged=1 WHERE id=?", (call_id,))

    def receipt(self, subject, period, call_id):
        if not self.path.is_file():
            return None
        with closing(self._open()) as db:
            db.execute("BEGIN")
            row = db.execute("SELECT cost FROM payments WHERE subject=? AND period=? AND id=?",
                             (subject, period, call_id)).fetchone()
            if row:
                return dict(state="ended", receipt_ref="mock-" + call_id, amount_usd=money(row[0]))
            if db.execute("""SELECT 1 FROM pending_debits
                             WHERE subject=? AND period=? AND id=? AND charged=0""",
                          (subject, period, call_id)).fetchone():
                return dict(state="unsent", receipt_ref=None, amount_usd=None)


class MockGateway:
    """Only synthetic inference from a centrally authorized, single-use call."""

    def __init__(self, ledger):
        self.ledger = ledger

    def send(self, auth, subject, period, call_id, cost, now, options):
        auth.check_identity(subject, options)
        if not auth.valid(now):
            raise RequestError("AUTH_REQUIRED")
        mode = options.get("gateway", "ok")
        if mode not in ("ok", "timeout"):
            raise RequestError("GATEWAY_DISABLED")
        self.ledger.debit(subject, period, call_id, cost, now)
        if mode == "timeout":
            return {"state": "unknown", "receipt_ref": None, "amount_usd": None}
        return {"state": "ended", "receipt_ref": "mock-" + call_id, "amount_usd": money(cost)}
