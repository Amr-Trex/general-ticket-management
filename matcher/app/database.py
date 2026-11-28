"""SQLite persistence layer with WAL mode and atomic transaction locking."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Iterator


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class ConflictError(Exception):
    """Raised when an order or email state transition violates atomicity rules."""


@dataclass(frozen=True, slots=True)
class BankEmailRecord:
    """Row representation of a parsed bank credit email."""

    id: int
    message_id: str
    sender_address: str
    subject: str
    ref_id: str | None
    amount: float
    sender_name: str
    raw_snippet: str
    is_claimed: int
    claimed_by_order: str | None
    received_at: str


@dataclass(frozen=True, slots=True)
class OrderRecord:
    """Row representation of a Pretix ticket order."""

    order_code: str
    student_name: str
    student_email: str
    submitted_ref_id: str
    submitted_sender_name: str
    expected_amount: float
    status: str
    matched_email_id: int | None
    resolved_by: str | None
    created_at: str
    resolved_at: str | None


@dataclass(frozen=True, slots=True)
class StatsSummary:
    """Aggregated order and bank email counts for reporting."""

    auto_paid: int
    manual_paid: int
    pending: int
    canceled: int
    unclaimed_emails: int
    total_pkr_collected: float


class Database:
    """Thread-safe / async-locked SQLite database wrapper for matcher state."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = asyncio.Lock()
        self._conn = sqlite3.connect(
            db_path,
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_pragmas()
        self._init_schema()

    def _configure_pragmas(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA busy_timeout=5000;")

    def _init_schema(self) -> None:
        with self.transaction() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS bank_emails (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id TEXT UNIQUE NOT NULL,
                    sender_address TEXT,
                    subject TEXT,
                    ref_id TEXT,
                    amount REAL NOT NULL,
                    sender_name TEXT,
                    raw_snippet TEXT,
                    is_claimed INTEGER DEFAULT 0,
                    claimed_by_order TEXT,
                    received_at TEXT NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    order_code TEXT PRIMARY KEY,
                    student_name TEXT,
                    student_email TEXT,
                    submitted_ref_id TEXT,
                    submitted_sender_name TEXT,
                    expected_amount REAL NOT NULL,
                    status TEXT DEFAULT 'PENDING',
                    matched_email_id INTEGER,
                    resolved_by TEXT,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT,
                    FOREIGN KEY (matched_email_id) REFERENCES bank_emails(id)
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_bank_emails_unclaimed
                ON bank_emails (is_claimed, received_at)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_bank_emails_ref_id
                ON bank_emails (ref_id)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_orders_status
                ON orders (status, created_at)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_orders_submitted_ref
                ON orders (submitted_ref_id)
                """
            )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Cursor]:
        """Run a SQLite BEGIN IMMEDIATE transaction with automatic commit/rollback."""
        cur = self._conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        try:
            yield cur
        except Exception:
            self._conn.rollback()
            raise
        else:
            self._conn.commit()
        finally:
            cur.close()

    def close(self) -> None:
        self._conn.close()

    @staticmethod
    def _row_to_email(row: sqlite3.Row) -> BankEmailRecord:
        return BankEmailRecord(
            id=int(row["id"]),
            message_id=str(row["message_id"]),
            sender_address=row["sender_address"] or "",
            subject=row["subject"] or "",
            ref_id=row["ref_id"],
            amount=float(row["amount"]),
            sender_name=row["sender_name"] or "",
            raw_snippet=row["raw_snippet"] or "",
            is_claimed=int(row["is_claimed"]),
            claimed_by_order=row["claimed_by_order"],
            received_at=str(row["received_at"]),
        )

    @staticmethod
    def _row_to_order(row: sqlite3.Row) -> OrderRecord:
        return OrderRecord(
            order_code=str(row["order_code"]),
            student_name=row["student_name"] or "",
            student_email=row["student_email"] or "",
            submitted_ref_id=row["submitted_ref_id"] or "",
            submitted_sender_name=row["submitted_sender_name"] or "",
            expected_amount=float(row["expected_amount"]),
            status=str(row["status"]),
            matched_email_id=row["matched_email_id"],
            resolved_by=row["resolved_by"],
            created_at=str(row["created_at"]),
            resolved_at=row["resolved_at"],
        )

    def has_bank_email(self, message_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM bank_emails WHERE message_id = ? LIMIT 1",
            (message_id,),
        ).fetchone()
        return row is not None

    def list_recent_message_ids(self, limit: int = 2000) -> set[str]:
        rows = self._conn.execute(
            "SELECT message_id FROM bank_emails ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return {str(row["message_id"]) for row in rows}

    def insert_bank_email(
        self,
        *,
        message_id: str,
        sender_address: str,
        subject: str,
        ref_id: str | None,
        amount: float,
        sender_name: str,
        raw_snippet: str,
        received_at: str | None = None,
    ) -> BankEmailRecord | None:
        """Insert a bank credit email if its Message-ID is unseen."""
        ts = received_at or utc_now_iso()
        with self.transaction() as cur:
            cur.execute(
                """
                INSERT OR IGNORE INTO bank_emails (
                    message_id, sender_address, subject, ref_id,
                    amount, sender_name, raw_snippet, is_claimed,
                    claimed_by_order, received_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)
                """,
                (
                    message_id,
                    sender_address,
                    subject,
                    ref_id,
                    round(float(amount), 2),
                    sender_name,
                    raw_snippet[:400],
                    ts,
                ),
            )
            if cur.rowcount == 0:
                return None
            inserted_id = cur.lastrowid
            row = cur.execute(
                "SELECT * FROM bank_emails WHERE id = ?",
                (inserted_id,),
            ).fetchone()
            return self._row_to_email(row)

    def get_bank_email(self, email_id: int) -> BankEmailRecord | None:
        row = self._conn.execute(
            "SELECT * FROM bank_emails WHERE id = ?",
            (email_id,),
        ).fetchone()
        return self._row_to_email(row) if row else None

    def list_unclaimed_emails(self, limit: int = 10) -> list[BankEmailRecord]:
        rows = self._conn.execute(
            """
            SELECT * FROM bank_emails
            WHERE is_claimed = 0
            ORDER BY received_at DESC, id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [self._row_to_email(row) for row in rows]

    def find_unclaimed_emails_for_matching(self) -> list[BankEmailRecord]:
        rows = self._conn.execute(
            """
            SELECT * FROM bank_emails
            WHERE is_claimed = 0
            ORDER BY received_at DESC, id DESC
            """
        ).fetchall()
        return [self._row_to_email(row) for row in rows]

    def insert_order_if_new(
        self,
        *,
        order_code: str,
        student_name: str,
        student_email: str,
        submitted_ref_id: str,
        submitted_sender_name: str,
        expected_amount: float,
        created_at: str | None = None,
        status: str = "PENDING",
        resolved_by: str | None = None,
        resolved_at: str | None = None,
    ) -> tuple[OrderRecord, bool]:
        """Insert a Pretix order atomically; return (record, created_flag)."""
        ts = created_at or utc_now_iso()
        with self.transaction() as cur:
            existing = cur.execute(
                "SELECT * FROM orders WHERE order_code = ?",
                (order_code,),
            ).fetchone()
            if existing is not None:
                return self._row_to_order(existing), False

            cur.execute(
                """
                INSERT INTO orders (
                    order_code, student_name, student_email,
                    submitted_ref_id, submitted_sender_name,
                    expected_amount, status, matched_email_id,
                    resolved_by, created_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                """,
                (
                    order_code,
                    student_name,
                    student_email,
                    submitted_ref_id,
                    submitted_sender_name,
                    round(float(expected_amount), 2),
                    status,
                    resolved_by,
                    ts,
                    resolved_at,
                ),
            )
            row = cur.execute(
                "SELECT * FROM orders WHERE order_code = ?",
                (order_code,),
            ).fetchone()
            return self._row_to_order(row), True

    def get_order(self, order_code: str) -> OrderRecord | None:
        row = self._conn.execute(
            "SELECT * FROM orders WHERE order_code = ?",
            (order_code,),
        ).fetchone()
        return self._row_to_order(row) if row else None

    def list_pending_orders(self, limit: int = 10) -> list[OrderRecord]:
        rows = self._conn.execute(
            """
            SELECT * FROM orders
            WHERE status = 'PENDING'
            ORDER BY created_at ASC, order_code ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [self._row_to_order(row) for row in rows]

    def find_pending_orders_for_matching(self) -> list[OrderRecord]:
        rows = self._conn.execute(
            """
            SELECT * FROM orders
            WHERE status = 'PENDING'
            ORDER BY created_at ASC, order_code ASC
            """
        ).fetchall()
        return [self._row_to_order(row) for row in rows]

    def lookup_orders(self, query: str, limit: int = 10) -> list[OrderRecord]:
        escaped = (
            query.strip()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        pattern = f"%{escaped}%"
        rows = self._conn.execute(
            """
            SELECT * FROM orders
            WHERE order_code LIKE ? ESCAPE '\\'
               OR student_email LIKE ? ESCAPE '\\'
               OR student_name LIKE ? ESCAPE '\\'
               OR submitted_ref_id LIKE ? ESCAPE '\\'
               OR submitted_sender_name LIKE ? ESCAPE '\\'
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (pattern, pattern, pattern, pattern, pattern, limit),
        ).fetchall()
        return [self._row_to_order(row) for row in rows]

    def complete_auto_match(
        self,
        *,
        order_code: str,
        email_id: int,
        resolved_by: str,
        resolved_at: str | None = None,
    ) -> tuple[OrderRecord, BankEmailRecord]:
        """Atomically claim bank email and mark order AUTO_PAID."""
        ts = resolved_at or utc_now_iso()
        with self.transaction() as cur:
            cur.execute(
                """
                UPDATE bank_emails
                SET is_claimed = 1, claimed_by_order = ?
                WHERE id = ? AND is_claimed = 0
                """,
                (order_code, email_id),
            )
            if cur.rowcount != 1:
                raise ConflictError(
                    f"Bank email #{email_id} is missing or already claimed."
                )

            cur.execute(
                """
                UPDATE orders
                SET status = 'AUTO_PAID',
                    matched_email_id = ?,
                    resolved_by = ?,
                    resolved_at = ?
                WHERE order_code = ? AND status = 'PENDING'
                """,
                (email_id, resolved_by, ts, order_code),
            )
            if cur.rowcount != 1:
                raise ConflictError(
                    f"Order {order_code} is missing or no longer PENDING."
                )

            order_row = cur.execute(
                "SELECT * FROM orders WHERE order_code = ?",
                (order_code,),
            ).fetchone()
            email_row = cur.execute(
                "SELECT * FROM bank_emails WHERE id = ?",
                (email_id,),
            ).fetchone()
            return self._row_to_order(order_row), self._row_to_email(email_row)

    def complete_manual_approval(
        self,
        *,
        order_code: str,
        resolved_by: str,
        email_id: int | None = None,
        resolved_at: str | None = None,
    ) -> tuple[OrderRecord, BankEmailRecord | None]:
        """Atomically mark an order MANUAL_PAID and optionally claim an email."""
        ts = resolved_at or utc_now_iso()
        with self.transaction() as cur:
            claimed_email: BankEmailRecord | None = None
            if email_id is not None:
                cur.execute(
                    """
                    UPDATE bank_emails
                    SET is_claimed = 1, claimed_by_order = ?
                    WHERE id = ? AND is_claimed = 0
                    """,
                    (order_code, email_id),
                )
                if cur.rowcount != 1:
                    raise ConflictError(
                        f"Bank email #{email_id} does not exist or is already claimed."
                    )

            cur.execute(
                """
                UPDATE orders
                SET status = 'MANUAL_PAID',
                    matched_email_id = COALESCE(?, matched_email_id),
                    resolved_by = ?,
                    resolved_at = ?
                WHERE order_code = ? AND status = 'PENDING'
                """,
                (email_id, resolved_by, ts, order_code),
            )
            if cur.rowcount != 1:
                raise ConflictError(
                    f"Order {order_code} does not exist or is no longer PENDING."
                )

            order_row = cur.execute(
                "SELECT * FROM orders WHERE order_code = ?",
                (order_code,),
            ).fetchone()
            if email_id is not None:
                email_row = cur.execute(
                    "SELECT * FROM bank_emails WHERE id = ?",
                    (email_id,),
                ).fetchone()
                claimed_email = self._row_to_email(email_row)
            return self._row_to_order(order_row), claimed_email

    def mark_order_canceled(
        self,
        *,
        order_code: str,
        resolved_by: str,
        resolved_at: str | None = None,
    ) -> OrderRecord:
        """Atomically transition a PENDING order to CANCELED."""
        ts = resolved_at or utc_now_iso()
        with self.transaction() as cur:
            cur.execute(
                """
                UPDATE orders
                SET status = 'CANCELED',
                    resolved_by = ?,
                    resolved_at = ?
                WHERE order_code = ? AND status = 'PENDING'
                """,
                (resolved_by, ts, order_code),
            )
            if cur.rowcount != 1:
                raise ConflictError(
                    f"Order {order_code} does not exist or is no longer PENDING."
                )
            row = cur.execute(
                "SELECT * FROM orders WHERE order_code = ?",
                (order_code,),
            ).fetchone()
            return self._row_to_order(row)

    def sync_order_status_from_pretix(
        self,
        *,
        order_code: str,
        new_status: str,
        resolved_by: str = "PRETIX_CONTROL",
        resolved_at: str | None = None,
    ) -> bool:
        """Sync manual changes performed in Pretix /control/ into local SQLite."""
        ts = resolved_at or utc_now_iso()
        with self.transaction() as cur:
            cur.execute(
                """
                UPDATE orders
                SET status = ?,
                    resolved_by = ?,
                    resolved_at = ?
                WHERE order_code = ? AND status = 'PENDING'
                """,
                (new_status, resolved_by, ts, order_code),
            )
            return cur.rowcount == 1

    def get_stats(self) -> StatsSummary:
        counts = {
            "AUTO_PAID": 0,
            "MANUAL_PAID": 0,
            "PENDING": 0,
            "CANCELED": 0,
        }
        rows = self._conn.execute(
            """
            SELECT status, COUNT(*) AS cnt, COALESCE(SUM(expected_amount), 0.0) AS total
            FROM orders
            GROUP BY status
            """
        ).fetchall()
        total_collected = 0.0
        for row in rows:
            status = str(row["status"])
            cnt = int(row["cnt"])
            if status in counts:
                counts[status] = cnt
            if status in {"AUTO_PAID", "MANUAL_PAID"}:
                total_collected += float(row["total"] or 0.0)

        unclaimed_row = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM bank_emails WHERE is_claimed = 0"
        ).fetchone()
        unclaimed_count = int(unclaimed_row["cnt"]) if unclaimed_row else 0

        return StatsSummary(
            auto_paid=counts["AUTO_PAID"],
            manual_paid=counts["MANUAL_PAID"],
            pending=counts["PENDING"],
            canceled=counts["CANCELED"],
            unclaimed_emails=unclaimed_count,
            total_pkr_collected=round(total_collected, 2),
        )
