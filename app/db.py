"""Persistent database layer for Dellivery NDR Rescue.

Uses PostgreSQL when DATABASE_URL points to PostgreSQL; otherwise SQLite.
TMS API keys are encrypted at rest with Fernet.

The adapter intentionally exposes small synchronous methods so FastAPI's
synchronous endpoints can use it without introducing an async database layer.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

try:
    import psycopg
except ImportError:  # pragma: no cover - SQLite works without psycopg.
    psycopg = None

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:  # pragma: no cover
    Fernet = None
    InvalidToken = Exception


_UNSET = object()


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class DuplicateAWBError(ValueError):
    """Raised when a new conversation tries to claim an AWB already in use."""


class Database:
    """SQLite/PostgreSQL database adapter with transactional write helpers."""

    def __init__(
        self,
        database_url: str | None = None,
        *,
        sqlite_path: str | None = None,
        encryption_key: str | bytes | None | object = _UNSET,
    ) -> None:
        configured_url = (
            database_url if database_url is not None else os.getenv("DATABASE_URL", "")
        )
        self.database_url = (configured_url or "").strip()
        self.is_postgres = self.database_url.startswith(("postgres://", "postgresql://"))

        if self.is_postgres:
            self.sqlite_path = None
        elif sqlite_path is not None:
            self.sqlite_path = sqlite_path
        elif self.database_url == ":memory:":
            self.sqlite_path = ":memory:"
        else:
            self.sqlite_path = os.getenv("SQLITE_PATH", "ndr_local.db")

        # Omitted parameter loads the environment. Explicit None disables it.
        key = (
            os.getenv("TMS_API_KEY_ENCRYPTION_KEY")
            if encryption_key is _UNSET
            else encryption_key
        )
        self._fernet = None
        if key:
            if Fernet is None:
                raise RuntimeError(
                    "cryptography is required to encrypt stored TMS API keys"
                )
            if isinstance(key, str):
                try:
                    key = key.encode("ascii")
                except UnicodeEncodeError as exc:
                    raise ValueError("Fernet key must be ASCII") from exc
            try:
                self._fernet = Fernet(key)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "TMS_API_KEY_ENCRYPTION_KEY is not a valid Fernet key"
                ) from exc

        self._lock = threading.RLock()
        self._memory_connection: sqlite3.Connection | None = None
        if not self.is_postgres and self.sqlite_path == ":memory:":
            self._memory_connection = sqlite3.connect(
                ":memory:", check_same_thread=False, timeout=30
            )
            self._memory_connection.row_factory = sqlite3.Row
            self._memory_connection.execute("PRAGMA foreign_keys = ON")
            self._memory_connection.execute("PRAGMA busy_timeout = 30000")

        self.init_schema()

    # ------------------------------------------------------------------
    # Connection and SQL helpers
    # ------------------------------------------------------------------
    @contextmanager
    def _connection(self) -> Iterator[Any]:
        """Open a connection and commit or roll back one database operation."""
        with self._lock:
            persistent_memory = self._memory_connection is not None

            if self.is_postgres:
                if psycopg is None:
                    raise RuntimeError(
                        "psycopg is required when DATABASE_URL points to PostgreSQL"
                    )
                conn = psycopg.connect(self.database_url)
            elif persistent_memory:
                conn = self._memory_connection
            else:
                conn = sqlite3.connect(
                    self.sqlite_path, check_same_thread=False, timeout=30
                )
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA busy_timeout = 30000")

            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                if not persistent_memory:
                    conn.close()

    def _sql(self, statement: str) -> str:
        """Translate qmark placeholders to psycopg placeholders."""
        return statement.replace("?", "%s") if self.is_postgres else statement

    @staticmethod
    def _row_dict(cursor: Any, row: Any) -> dict[str, Any] | None:
        if row is None:
            return None
        if isinstance(row, sqlite3.Row):
            return dict(row)
        names = [
            column.name if hasattr(column, "name") else column[0]
            for column in cursor.description
        ]
        return dict(zip(names, row))

    def _execute(self, statement: str, params: tuple = ()) -> int:
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute(self._sql(statement), params)
            return cursor.rowcount

    def _fetchone(
        self, statement: str, params: tuple = ()
    ) -> dict[str, Any] | None:
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute(self._sql(statement), params)
            return self._row_dict(cursor, cursor.fetchone())

    def _fetchall(self, statement: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute(self._sql(statement), params)
            return [self._row_dict(cursor, row) for row in cursor.fetchall()]

    # ------------------------------------------------------------------
    # Encryption
    # ------------------------------------------------------------------
    def _encrypt_api_key(self, api_key: str | None) -> str | None:
        if not api_key:
            return None
        if self._fernet is None:
            raise RuntimeError(
                "TMS_API_KEY_ENCRYPTION_KEY must be configured before storing a TMS API key"
            )
        return self._fernet.encrypt(api_key.encode("utf-8")).decode("ascii")

    def _decrypt_api_key(self, encrypted: str | None) -> str | None:
        if not encrypted:
            return None
        if self._fernet is None:
            raise RuntimeError(
                "TMS_API_KEY_ENCRYPTION_KEY is required to read this conversation"
            )
        try:
            return self._fernet.decrypt(encrypted.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeError, ValueError) as exc:
            raise RuntimeError(
                "Could not decrypt the stored TMS API key; check TMS_API_KEY_ENCRYPTION_KEY"
            ) from exc

    # ------------------------------------------------------------------
    # Schema and migrations
    # ------------------------------------------------------------------
    def _table_columns(self, table: str) -> set[str]:
        # Callers pass only the fixed table names defined in this module.
        if self.is_postgres:
            rows = self._fetchall(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = ?",
                (table,),
            )
            return {row["column_name"] for row in rows}
        rows = self._fetchall(f"PRAGMA table_info({table})")
        return {row["name"] for row in rows}

    def _ensure_column(self, table: str, column: str, definition: str) -> None:
        if column in self._table_columns(table):
            return
        if self.is_postgres:
            self._execute(
                f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {definition}"
            )
        else:
            self._execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def init_schema(self) -> None:
        statements = [
            """CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                awb TEXT NOT NULL,
                brand TEXT,
                reason_code TEXT,
                language TEXT,
                status TEXT NOT NULL,
                state_json TEXT NOT NULL,
                tms_api_key_enc TEXT,
                phone_hash TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS conversation_awb_claims (
                awb TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL UNIQUE
                    REFERENCES conversations(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                role TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS writes (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                awb TEXT NOT NULL,
                action TEXT NOT NULL,
                body_json TEXT NOT NULL,
                op_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                awb TEXT NOT NULL,
                event_type TEXT NOT NULL,
                detail TEXT,
                reason TEXT,
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS opt_outs (
                phone_hash TEXT PRIMARY KEY,
                created_at TEXT NOT NULL
            )""",
        ]
        for statement in statements:
            self._execute(statement)

        # Small migrations from the earlier schema.
        self._ensure_column("conversations", "tms_api_key_enc", "TEXT")
        self._ensure_column("events", "reason", "TEXT")

        indexes = [
            "CREATE INDEX IF NOT EXISTS idx_messages_conv_created "
            "ON messages(conversation_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_writes_status_created "
            "ON writes(status, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_writes_conversation "
            "ON writes(conversation_id)",
            "CREATE INDEX IF NOT EXISTS idx_events_conv_created "
            "ON events(conversation_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_conversations_status "
            "ON conversations(status)",
        ]
        for statement in indexes:
            self._execute(statement)

        # Backfill one deterministic owner for every AWB already in the
        # database. Older databases may contain duplicates; preserve those
        # conversation records and let the oldest record own future claims.
        existing_conversations = self._fetchall(
            "SELECT awb, id, created_at FROM conversations "
            "ORDER BY created_at ASC, id ASC"
        )
        for row in existing_conversations:
            self._execute(
                "INSERT INTO conversation_awb_claims (awb, conversation_id, created_at) "
                "VALUES (?, ?, ?) ON CONFLICT(awb) DO NOTHING",
                (row["awb"], row["id"], row["created_at"]),
            )

        self._migrate_legacy_api_keys()

    def _migrate_legacy_api_keys(self) -> None:
        columns = self._table_columns("conversations")
        if "tms_api_key" not in columns:
            return

        rows = self._fetchall(
            "SELECT id, tms_api_key, tms_api_key_enc FROM conversations "
            "WHERE tms_api_key IS NOT NULL AND tms_api_key <> ''"
        )
        if rows and self._fernet is None:
            raise RuntimeError(
                "Legacy plaintext TMS API keys exist. Configure "
                "TMS_API_KEY_ENCRYPTION_KEY before starting the application."
            )

        for row in rows:
            if row.get("tms_api_key_enc"):
                continue
            encrypted = self._encrypt_api_key(row["tms_api_key"])
            self._execute(
                "UPDATE conversations SET tms_api_key_enc = ?, tms_api_key = NULL WHERE id = ?",
                (encrypted, row["id"]),
            )

    def ping(self) -> bool:
        self._fetchone("SELECT 1 AS ok")
        return True

    # ------------------------------------------------------------------
    # Conversations
    # ------------------------------------------------------------------
    def save_conversation(
        self,
        conv_id: str,
        awb: str,
        brand: str | None,
        reason_code: str | None,
        language: str | None,
        status: str,
        state: dict,
        tms_api_key: str | None = None,
        phone_hash: str | None = None,
        enforce_awb_unique: bool = True,
    ) -> None:
        now = _utcnow()
        encrypted_key = self._encrypt_api_key(tms_api_key)
        state_json = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                self._sql("SELECT awb FROM conversations WHERE id = ?"),
                (conv_id,),
            )
            existing = self._row_dict(cursor, cursor.fetchone())

            is_new_conversation = existing is None and enforce_awb_unique
            if existing is not None and existing["awb"] != awb:
                raise ValueError("A conversation's AWB cannot be changed")

            cursor.execute(
                self._sql(
                    """INSERT INTO conversations (
                        id, awb, brand, reason_code, language, status, state_json,
                        tms_api_key_enc, phone_hash, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        language = excluded.language,
                        status = excluded.status,
                        state_json = excluded.state_json,
                        updated_at = excluded.updated_at,
                        tms_api_key_enc = COALESCE(
                            excluded.tms_api_key_enc, conversations.tms_api_key_enc
                        ),
                        phone_hash = COALESCE(excluded.phone_hash, conversations.phone_hash)"""
                ),
                (
                    conv_id, awb, brand, reason_code, language, status, state_json,
                    encrypted_key, phone_hash, now, now,
                ),
            )
            if is_new_conversation:
                # Insert the conversation first so the AWB claim's foreign
                # key is valid; any claim conflict rolls this insert back.
                self._claim_awb_in_transaction(
                    cursor,
                    awb=awb,
                    conv_id=conv_id,
                    created_at=now,
                )

    def _claim_awb_in_transaction(
        self,
        cursor: Any,
        *,
        awb: str,
        conv_id: str,
        created_at: str,
    ) -> None:
        """Atomically reserve an AWB inside the caller's transaction."""
        cursor.execute(
            self._sql(
                "INSERT INTO conversation_awb_claims (awb, conversation_id, created_at) "
                "VALUES (?, ?, ?) ON CONFLICT(awb) DO NOTHING"
            ),
            (awb, conv_id, created_at),
        )
        cursor.execute(
            self._sql(
                "SELECT conversation_id FROM conversation_awb_claims WHERE awb = ?"
            ),
            (awb,),
        )
        claim = self._row_dict(cursor, cursor.fetchone())
        if claim is None or claim["conversation_id"] != conv_id:
            raise DuplicateAWBError(
                f"A conversation already exists for AWB {awb!r}"
            )

    def get_conversation_by_awb(self, awb: str) -> dict[str, Any] | None:
        """Return the oldest conversation for an AWB, including legacy duplicates."""
        row = self._fetchone(
            "SELECT id FROM conversations WHERE awb = ? "
            "ORDER BY created_at ASC, id ASC LIMIT 1",
            (awb,),
        )
        return self.get_conversation(row["id"]) if row else None

    def get_conversation(self, conv_id: str) -> dict[str, Any] | None:
        row = self._fetchone(
            "SELECT * FROM conversations WHERE id = ?", (conv_id,)
        )
        if row is None:
            return None
        row["state"] = json.loads(row.pop("state_json"))
        encrypted = row.pop("tms_api_key_enc", None)
        # Never expose an old plaintext credential column.
        row.pop("tms_api_key", None)
        row["tms_api_key"] = self._decrypt_api_key(encrypted)
        return row

    # ------------------------------------------------------------------
    # Durable writes
    # ------------------------------------------------------------------
    def save_pending_write(
        self,
        *,
        write_id: str,
        conv_id: str,
        awb: str,
        action: str,
        body: dict,
        op_id: str,
        state: dict,
        language: str | None,
        conversation_status: str,
        opt_out_phone_hash: str | None = None,
    ) -> dict[str, Any]:
        """Atomically persist write, conversation state, and optional opt-out."""
        now = _utcnow()
        body_json = json.dumps(
            body, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        state_json = json.dumps(
            state, ensure_ascii=False, separators=(",", ":")
        )

        with self._connection() as conn:
            cursor = conn.cursor()

            # Raise the documented error before the writes FK constraint fires.
            cursor.execute(
                self._sql("SELECT 1 FROM conversations WHERE id = ?"),
                (conv_id,),
            )
            if cursor.fetchone() is None:
                raise KeyError(f"Conversation {conv_id!r} does not exist")

            cursor.execute(
                self._sql("""INSERT INTO writes (
                    id, conversation_id, awb, action, body_json, op_id,
                    status, attempts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)
                ON CONFLICT(op_id) DO NOTHING"""),
                (write_id, conv_id, awb, action, body_json, op_id, now, now),
            )

            cursor.execute(
                self._sql("""UPDATE conversations
                    SET language = ?, status = ?, state_json = ?, updated_at = ?
                    WHERE id = ?"""),
                (language, conversation_status, state_json, now, conv_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Conversation {conv_id!r} does not exist")

            if opt_out_phone_hash:
                cursor.execute(
                    self._sql("""INSERT INTO opt_outs (phone_hash, created_at)
                        VALUES (?, ?) ON CONFLICT(phone_hash) DO NOTHING"""),
                    (opt_out_phone_hash, now),
                )

            cursor.execute(
                self._sql("SELECT * FROM writes WHERE op_id = ?"),
                (op_id,),
            )
            row = self._row_dict(cursor, cursor.fetchone())
            if row is None:
                raise RuntimeError("Pending write could not be retrieved")

            # Canonical JSON makes the idempotency comparison deterministic.
            if (
                row["conversation_id"] != conv_id
                or row["action"] != action
                or row["body_json"] != body_json
            ):
                raise RuntimeError(
                    "Idempotency operation ID reused with a different action/body"
                )

        row["body"] = json.loads(row.pop("body_json"))
        return row

    def get_write(self, op_id: str) -> dict[str, Any] | None:
        row = self._fetchone("SELECT * FROM writes WHERE op_id = ?", (op_id,))
        if row is not None:
            row["body"] = json.loads(row.pop("body_json"))
        return row

    def get_pending_writes(
        self, conv_id: str | None = None
    ) -> list[dict[str, Any]]:
        if conv_id is None:
            rows = self._fetchall(
                "SELECT * FROM writes WHERE status = 'pending' ORDER BY created_at, id"
            )
        else:
            rows = self._fetchall(
                "SELECT * FROM writes WHERE status = 'pending' "
                "AND conversation_id = ? ORDER BY created_at, id",
                (conv_id,),
            )
        for row in rows:
            row["body"] = json.loads(row.pop("body_json"))
        return rows

    def increment_write_attempt(self, op_id: str) -> int:
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                self._sql("""UPDATE writes
                    SET attempts = attempts + 1, updated_at = ?
                    WHERE op_id = ? AND status = 'pending'"""),
                (_utcnow(), op_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(f"Write {op_id!r} is not pending")
            cursor.execute(
                self._sql("SELECT attempts FROM writes WHERE op_id = ?"),
                (op_id,),
            )
            row = self._row_dict(cursor, cursor.fetchone())
            if row is None:
                raise KeyError(f"Write {op_id!r} does not exist")
            return int(row["attempts"])

    def update_write_status(
        self,
        op_id: str,
        status: str,
        attempts: int | None = None,
        last_error: str | None = None,
    ) -> None:
        if attempts is None:
            self._execute(
                "UPDATE writes SET status = ?, last_error = ?, updated_at = ? WHERE op_id = ?",
                (status, last_error, _utcnow(), op_id),
            )
        else:
            self._execute(
                "UPDATE writes SET status = ?, attempts = ?, last_error = ?, "
                "updated_at = ? WHERE op_id = ?",
                (status, attempts, last_error, _utcnow(), op_id),
            )

    def finish_write(
        self,
        *,
        op_id: str,
        conv_id: str,
        write_status: str,
        state: dict,
        language: str | None,
        conversation_status: str,
        attempts: int,
        last_error: str | None = None,
    ) -> None:
        """Atomically update the write record and its conversation state."""
        now = _utcnow()
        state_json = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                self._sql("""UPDATE writes
                    SET status = ?, attempts = ?, last_error = ?, updated_at = ?
                    WHERE op_id = ? AND conversation_id = ?"""),
                (write_status, attempts, last_error, now, op_id, conv_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Write {op_id!r} not found for conversation {conv_id!r}")

            cursor.execute(
                self._sql("""UPDATE conversations
                    SET language = ?, status = ?, state_json = ?, updated_at = ?
                    WHERE id = ?"""),
                (language, conversation_status, state_json, now, conv_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Conversation {conv_id!r} does not exist")

    # ------------------------------------------------------------------
    # Messages and events
    # ------------------------------------------------------------------
    def add_message(self, msg_id: str, conv_id: str, role: str, text: str) -> None:
        self._execute(
            """INSERT INTO messages (id, conversation_id, role, text, created_at)
               VALUES (?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING""",
            (msg_id, conv_id, role, text, _utcnow()),
        )

    def get_messages(self, conv_id: str) -> list[dict[str, Any]]:
        return self._fetchall(
            "SELECT id, role, text, created_at FROM messages "
            "WHERE conversation_id = ? ORDER BY created_at, id",
            (conv_id,),
        )

    def add_event(
        self,
        event_id: str,
        conv_id: str,
        awb: str,
        event_type: str,
        detail: str = "",
        reason: str = "",
    ) -> None:
        self._execute(
            """INSERT INTO events
               (id, conversation_id, awb, event_type, detail, reason, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (event_id, conv_id, awb, event_type, detail, reason, _utcnow()),
        )

    def get_events(self, conv_id: str) -> list[dict[str, Any]]:
        return self._fetchall(
            "SELECT event_type, detail, reason, created_at FROM events "
            "WHERE conversation_id = ? ORDER BY created_at, id",
            (conv_id,),
        )

    # ------------------------------------------------------------------
    # Opt-outs
    # ------------------------------------------------------------------
    def mark_opt_out(self, phone_hash: str | None) -> None:
        if not phone_hash:
            return
        self._execute(
            "INSERT INTO opt_outs (phone_hash, created_at) VALUES (?, ?) "
            "ON CONFLICT(phone_hash) DO NOTHING",
            (phone_hash, _utcnow()),
        )

    def is_opted_out(self, phone_hash: str | None) -> bool:
        if not phone_hash:
            return False
        return self._fetchone(
            "SELECT phone_hash FROM opt_outs WHERE phone_hash = ?",
            (phone_hash,),
        ) is not None

    def consume_opt_out_confirmation(
        self,
        conv_id: str,
        message_id: str,
        reply: str,
    ) -> bool:
        """Atomically clear the queued flag and insert the confirmation once."""
        now = _utcnow()
        with self._connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                self._sql("SELECT state_json FROM conversations WHERE id = ?"),
                (conv_id,),
            )
            row = self._row_dict(cursor, cursor.fetchone())
            if row is None:
                return False

            old_json = row["state_json"]
            state = json.loads(old_json)
            if not state.get("opt_out_confirmation_pending", False):
                return False

            state["opt_out_confirmation_pending"] = False
            new_json = json.dumps(
                state, ensure_ascii=False, separators=(",", ":")
            )
            cursor.execute(
                self._sql("""UPDATE conversations
                    SET state_json = ?, updated_at = ?
                    WHERE id = ? AND state_json = ?"""),
                (new_json, now, conv_id, old_json),
            )
            if cursor.rowcount != 1:
                return False

            cursor.execute(
                self._sql("""INSERT INTO messages
                    (id, conversation_id, role, text, created_at)
                    VALUES (?, ?, 'agent', ?, ?)"""),
                (message_id, conv_id, reply, now),
            )
            return True

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def close(self) -> None:
        """Close the persistent in-memory SQLite connection, if present."""
        with self._lock:
            if self._memory_connection is not None:
                self._memory_connection.close()
                self._memory_connection = None
