"""Durable aggregate store. One short admission transaction at a time per department."""
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":"))


class Table:
    """Keys are stable aggregate IDs. Only changed records are written on commit."""

    def __init__(self, transaction, name):
        self.tx, self.name = transaction, name
        self.rows, self.before = {}, {}
        self.loaded = False

    def _remember(self, key, body):
        self.before[key] = body
        self.rows[key] = json.loads(body) if body is not None else None

    def get(self, key, default=None):
        if key not in self.rows and not self.loaded and key is not None:
            row = self.tx.sql("SELECT body FROM records WHERE bucket=? AND id=?",
                              (self.name, key)).fetchone()
            self._remember(key, row[0] if row else None)
        value = self.rows.get(key)
        return value if value is not None else default

    def __getitem__(self, key):
        value = self.get(key)
        if value is None:
            raise KeyError(key)
        return value

    def __setitem__(self, key, value):
        if not isinstance(key, str) or not key:
            raise ValueError("invalid storage key")
        self.rows[key] = value

    def items(self):
        if not self.loaded:
            for key, body in self.tx.sql("SELECT id,body FROM records WHERE bucket=? ORDER BY id",
                                         (self.name,)):
                if key not in self.rows:
                    self._remember(key, body)
            self.loaded = True
        return [(k, v) for k, v in self.rows.items() if v is not None]

    def values(self):
        return [v for _, v in self.items()]

    def flush(self):
        for key, value in self.rows.items():
            if value is None:
                if self.before.get(key, False) is not None:
                    self.tx.sql("DELETE FROM records WHERE bucket=? AND id=?", (self.name, key))
                continue
            body = encode(value)
            if self.before.get(key) != body:
                self.tx.sql("INSERT INTO records(bucket,id,body) VALUES(?,?,?) "
                            "ON CONFLICT(bucket,id) DO UPDATE SET body=excluded.body",
                            (self.name, key, body))


class Transaction:
    def __init__(self, conn, pg):
        self.conn, self.pg, self.tables = conn, pg, {}

    def sql(self, statement, args=()):
        return self.conn.execute(statement.replace("?", "%s") if self.pg else statement, args)

    def __getitem__(self, name):
        if name not in self.tables:
            self.tables[name] = Table(self, name)
        return self.tables[name]

    def flush(self):
        for table in self.tables.values():
            table.flush()


class Store:
    def __init__(self, root, dsn=None):
        self.root = Path(root).resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.root / "central.sqlite"
        self.dsn = dsn
        with self.transaction(initialize=True) as tx:
            tx.sql("CREATE TABLE IF NOT EXISTS records (bucket TEXT NOT NULL, id TEXT NOT NULL, "
                   "body TEXT NOT NULL, PRIMARY KEY(bucket,id))")

    @contextmanager
    def transaction(self, initialize=False):
        if self.dsn:
            import psycopg
            conn = psycopg.connect(self.dsn, connect_timeout=5)
        else:
            conn = sqlite3.connect(self.path, timeout=20, isolation_level=None)
            os.chmod(self.path, 0o600)
        try:
            if self.dsn:
                # Shared by all API/scheduler instances in this installation, released on rollback.
                conn.execute("SELECT pg_advisory_xact_lock(18255,1)")
            else:
                if initialize:
                    conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("BEGIN IMMEDIATE")
            transaction = Transaction(conn, bool(self.dsn))
            yield transaction
            transaction.flush()
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
