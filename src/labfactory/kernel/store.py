import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from cryptography.fernet import Fernet


SCHEMA = """
CREATE TABLE IF NOT EXISTS provider (
    name TEXT PRIMARY KEY, kind TEXT NOT NULL, env BLOB NOT NULL, doc TEXT NOT NULL,
    price_table TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS lab (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, state TEXT NOT NULL,
    pi_agent_id TEXT NOT NULL REFERENCES agent(id) DEFERRABLE INITIALLY DEFERRED,
    workspace_path TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS "grant" (
    id TEXT PRIMARY KEY, lab_id TEXT NOT NULL REFERENCES lab(id), envelope TEXT NOT NULL,
    amount_usd REAL NOT NULL, starts_at REAL NOT NULL, rate_usd_per_day REAL,
    request_id TEXT REFERENCES request(id)
);
CREATE TABLE IF NOT EXISTS agent (
    id TEXT PRIMARY KEY, lab_id TEXT NOT NULL REFERENCES lab(id), kind TEXT NOT NULL,
    parent_id TEXT REFERENCES agent(id), name TEXT NOT NULL, harness TEXT NOT NULL,
    state TEXT NOT NULL, harness_session_id TEXT
);
CREATE TABLE IF NOT EXISTS message (
    id TEXT PRIMARY KEY, to_agent_id TEXT NOT NULL REFERENCES agent(id),
    "from" TEXT NOT NULL, body TEXT NOT NULL, deliver_at REAL NOT NULL,
    turn_id TEXT REFERENCES turn(id)
);
CREATE TABLE IF NOT EXISTS turn (
    id TEXT PRIMARY KEY, agent_id TEXT NOT NULL REFERENCES agent(id),
    started_at REAL NOT NULL, ended_at REAL, status TEXT NOT NULL, usage TEXT, cost_usd REAL
);
CREATE TABLE IF NOT EXISTS usage (
    id TEXT PRIMARY KEY, lab_id TEXT NOT NULL REFERENCES lab(id),
    agent_id TEXT REFERENCES agent(id), envelope TEXT NOT NULL, amount_usd REAL NOT NULL,
    at REAL NOT NULL, turn_id TEXT REFERENCES turn(id), provider TEXT REFERENCES provider(name),
    CHECK ((turn_id IS NULL) <> (provider IS NULL))
);
CREATE TABLE IF NOT EXISTS request (
    id TEXT PRIMARY KEY, lab_id TEXT NOT NULL REFERENCES lab(id),
    agent_id TEXT NOT NULL REFERENCES agent(id), kind TEXT NOT NULL, amount REAL NOT NULL,
    reason TEXT NOT NULL, status TEXT NOT NULL, note TEXT
);
CREATE TABLE IF NOT EXISTS preview (
    lab_id TEXT NOT NULL REFERENCES lab(id), name TEXT NOT NULL, port INTEGER NOT NULL,
    keep_prefix INTEGER NOT NULL DEFAULT 0, agent_id TEXT REFERENCES agent(id),
    created_at REAL NOT NULL, PRIMARY KEY (lab_id, name)
);
CREATE INDEX IF NOT EXISTS message_inbox ON message(to_agent_id, turn_id, deliver_at);
CREATE INDEX IF NOT EXISTS agent_by_lab ON agent(lab_id);
CREATE INDEX IF NOT EXISTS grant_by_lab ON "grant"(lab_id);
CREATE INDEX IF NOT EXISTS usage_by_lab ON usage(lab_id);
"""

TABLES = frozenset({"provider", "lab", "grant", "agent", "message", "turn", "usage", "request", "preview"})


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        key_file = self.data_dir / "provider.key"
        try:
            with os.fdopen(
                os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
            ) as file:
                file.write(Fernet.generate_key())
        except FileExistsError:
            pass
        self._cipher = Fernet(key_file.read_bytes())
        self.connection = sqlite3.connect(self.data_dir / "factory.sqlite3")
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.executescript(SCHEMA)

    @contextmanager
    def transaction(self):
        with self.connection:
            yield

    def close(self):
        self.connection.close()

    def execute(self, sql, params=()):
        return self.connection.execute(sql, params)

    def rows(self, sql, params=()):
        return [dict(row) for row in self.execute(sql, params)]

    def _columns(self, table, fields):
        if table not in TABLES:
            raise ValueError(f"Unknown table: {table}")
        columns = {row[1] for row in self.execute(f'PRAGMA table_info("{table}")')}
        if not fields.keys() <= columns:
            raise ValueError(f"Unknown columns for {table}")

    def insert(self, table, **values):
        self._columns(table, values)
        columns = ", ".join(f'"{key}"' for key in values)
        placeholders = ", ".join("?" for _ in values)
        self.execute(f'INSERT INTO "{table}" ({columns}) VALUES ({placeholders})', tuple(values.values()))

    def update(self, table, row_id, **values):
        self._columns(table, values)
        assignments = ", ".join(f'"{key}" = ?' for key in values)
        self.execute(f'UPDATE "{table}" SET {assignments} WHERE id = ?', (*values.values(), row_id))

    def get(self, table, row_id):
        if table not in TABLES - {"provider", "preview"}:
            raise ValueError(f"No id lookup for {table}")
        row = self.execute(f'SELECT * FROM "{table}" WHERE id = ?', (row_id,)).fetchone()
        return dict(row) if row else None

    def put_provider(self, name, kind, env, doc, price_table=None):
        sealed = self._cipher.encrypt(json.dumps(env).encode())
        self.execute(
            """INSERT INTO provider(name, kind, env, doc, price_table) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(name) DO UPDATE SET kind=excluded.kind, env=excluded.env,
               doc=excluded.doc, price_table=excluded.price_table""",
            (name, kind, sealed, doc, json.dumps(price_table or {})),
        )

    def providers(self):
        return self.rows("SELECT name, kind, doc FROM provider ORDER BY name")

    def provider_environments(self):
        return {
            row["name"]: json.loads(self._cipher.decrypt(row["env"]))
            for row in self.execute("SELECT name, env FROM provider ORDER BY name")
        }

    def price_tables(self):
        return [
            json.loads(row["price_table"])
            for row in self.execute("SELECT price_table FROM provider WHERE kind = 'model' ORDER BY name")
        ]

    def put_preview(self, lab_id, name, port, *, keep_prefix, agent_id, at):
        self.execute(
            """INSERT INTO preview(lab_id, name, port, keep_prefix, agent_id, created_at) VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(lab_id, name) DO UPDATE SET port=excluded.port, keep_prefix=excluded.keep_prefix,
               agent_id=excluded.agent_id, created_at=excluded.created_at""",
            (lab_id, name, port, int(keep_prefix), agent_id, at),
        )

    def preview(self, lab_id, name):
        rows = self.rows("SELECT * FROM preview WHERE lab_id = ? AND name = ?", (lab_id, name))
        return rows[0] if rows else None

    def previews(self, lab_id):
        return self.rows("SELECT * FROM preview WHERE lab_id = ? ORDER BY name", (lab_id,))

    def remove_preview(self, lab_id, name):
        return self.execute("DELETE FROM preview WHERE lab_id = ? AND name = ?", (lab_id, name)).rowcount > 0
