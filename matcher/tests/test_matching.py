"""Unit tests for the bidirectional 2-pass matching engine, SQLite locking, and Pretix client."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from fastapi.testclient import TestClient
import httpx
import pytest

from app.config import Settings
from app.database import BankEmailRecord, ConflictError, Database, OrderRecord
from app.discord_bot import (
    ConfirmCancelView,
    PendingOrderView,
    TicketBot,
    build_auto_verified_embed,
    build_bank_email_embed,
    build_pending_order_embed,
    build_resolved_order_embed,
    is_authorized,
)
from app.gmail_worker import _extract_credit_from_bodies
from app.main import create_app
from app.matching import MatchingEngine
from app.pretix_client import PretixAPIError, PretixClient, PretixOrderDetails


class FakePretixClient:
    """In-memory Pretix client stub recording paid/canceled calls."""

    def __init__(self, *, fail_mark_paid: bool = False) -> None:
        self.fail_mark_paid = fail_mark_paid
        self.paid_orders: list[str] = []
        self.canceled_orders: list[str] = []

    async def mark_order_paid(self, order_code: str) -> None:
        if self.fail_mark_paid:
            raise PretixAPIError("Simulated Pretix 500 error", status_code=500)
        self.paid_orders.append(order_code)

    async def mark_order_canceled(self, order_code: str) -> None:
        self.canceled_orders.append(order_code)


class FakeNotifier:
    """In-memory notifier stub capturing Discord channel notifications."""

    def __init__(self) -> None:
        self.auto_verified: list[tuple[str, int, str]] = []
        self.pending: list[str] = []
        self.unmatched_emails: list[int] = []

    async def notify_auto_verified(
        self,
        order: OrderRecord,
        email: BankEmailRecord,
        match_reason: str,
    ) -> None:
        self.auto_verified.append((order.order_code, email.id, match_reason))

    async def notify_pending_order(self, order: OrderRecord) -> None:
        self.pending.append(order.order_code)

    async def notify_unmatched_bank_email(self, email: BankEmailRecord) -> None:
        self.unmatched_emails.append(email.id)


def _make_settings(db_path: str) -> Settings:
    return Settings(
        _env_file=None,
        PRETIX_BASE_URL="https://tickets.example.edu.pk",
        PRETIX_ORGANIZER_SLUG="uni-society",
        PRETIX_EVENT_SLUG="techfest",
        PRETIX_API_TOKEN="test-token",
        PRETIX_WEBHOOK_SECRET="test-secret",
        DATABASE_PATH=db_path,
        MATCH_TIME_WINDOW_MINUTES=30,
        FUZZY_NAME_THRESHOLD=0.80,
    )


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def test_pass1_exact_ref_match_order_arrives_after_email(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(str(tmp_path / "matcher.db"))
        pretix = FakePretixClient()
        notifier = FakeNotifier()
        engine = MatchingEngine(_make_settings(db.db_path), db, pretix, notifier)  # type: ignore[arg-type]

        now = datetime.now(timezone.utc)
        email = db.insert_bank_email(
            message_id="<msg-1@bank.pk>",
            sender_address="alerts@meezanbank.com",
            subject="Credit Alert",
            ref_id="987654321",
            amount=1500.0,
            sender_name="ALI RAZA",
            raw_snippet="Credited PKR 1,500.00",
            received_at=_iso(now),
        )
        assert email is not None

        db.insert_order_if_new(
            order_code="ORD01",
            student_name="Ali Raza",
            student_email="ali@uni.edu.pk",
            submitted_ref_id="987654321",
            submitted_sender_name="ALI RAZA",
            expected_amount=1500.0,
            created_at=_iso(now + timedelta(minutes=5)),
        )

        outcome = await engine.process_new_order("ORD01")
        assert outcome.matched is True
        assert outcome.match_reason == "AUTO_TID"
        assert pretix.paid_orders == ["ORD01"]
        assert notifier.auto_verified == [("ORD01", email.id, "AUTO_TID")]

        stored_order = db.get_order("ORD01")
        stored_email = db.get_bank_email(email.id)
        assert stored_order is not None and stored_order.status == "AUTO_PAID"
        assert stored_order.resolved_by == "AUTO_TID"
        assert stored_order.matched_email_id == email.id
        assert stored_email is not None and stored_email.is_claimed == 1
        assert stored_email.claimed_by_order == "ORD01"
        db.close()

    asyncio.run(_run())


def test_pass1_bidirectional_email_arrives_after_pending_order(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(str(tmp_path / "matcher.db"))
        pretix = FakePretixClient()
        notifier = FakeNotifier()
        engine = MatchingEngine(_make_settings(db.db_path), db, pretix, notifier)  # type: ignore[arg-type]

        now = datetime.now(timezone.utc)
        db.insert_order_if_new(
            order_code="ORD02",
            student_name="Fatima Zahra",
            student_email="fatima@uni.edu.pk",
            submitted_ref_id="SP-445566",
            submitted_sender_name="FATIMA ZAHRA",
            expected_amount=2000.0,
            created_at=_iso(now),
        )

        first_outcome = await engine.process_new_order("ORD02")
        assert first_outcome.matched is False
        assert notifier.pending == ["ORD02"]

        email = db.insert_bank_email(
            message_id="<msg-2@sadapay.pk>",
            sender_address="no-reply@sadapay.pk",
            subject="Money received",
            ref_id="sp-445566",
            amount=2050.0,  # >= expected_amount
            sender_name="FATIMA ZAHRA",
            raw_snippet="Received Rs 2050",
            received_at=_iso(now + timedelta(minutes=3)),
        )
        assert email is not None

        second_outcome = await engine.process_new_bank_email(email.id)
        assert second_outcome.matched is True
        assert second_outcome.match_reason == "AUTO_TID"
        assert pretix.paid_orders == ["ORD02"]
        assert notifier.auto_verified == [("ORD02", email.id, "AUTO_TID")]
        db.close()

    asyncio.run(_run())


def test_pass1_rejects_underpayment(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(str(tmp_path / "matcher.db"))
        pretix = FakePretixClient()
        notifier = FakeNotifier()
        engine = MatchingEngine(_make_settings(db.db_path), db, pretix, notifier)  # type: ignore[arg-type]

        now = datetime.now(timezone.utc)
        db.insert_bank_email(
            message_id="<msg-under@bank.pk>",
            sender_address="alerts@hbl.com",
            subject="HBL Credit",
            ref_id="HBL12345",
            amount=1400.0,
            sender_name="USMAN ALI",
            raw_snippet="Credited Rs 1400",
            received_at=_iso(now),
        )
        db.insert_order_if_new(
            order_code="ORD03",
            student_name="Usman Ali",
            student_email="usman@uni.edu.pk",
            submitted_ref_id="HBL12345",
            submitted_sender_name="USMAN ALI",
            expected_amount=1500.0,
            created_at=_iso(now),
        )

        outcome = await engine.process_new_order("ORD03")
        assert outcome.matched is False
        assert pretix.paid_orders == []
        assert notifier.pending == ["ORD03"]
        db.close()

    asyncio.run(_run())


def test_pass2_fuzzy_fallback_and_time_window(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(str(tmp_path / "matcher.db"))
        pretix = FakePretixClient()
        notifier = FakeNotifier()
        engine = MatchingEngine(_make_settings(db.db_path), db, pretix, notifier)  # type: ignore[arg-type]

        now = datetime.now(timezone.utc)
        # Email outside 30-min window should NOT match
        old_email = db.insert_bank_email(
            message_id="<msg-old@bank.pk>",
            sender_address="alerts@meezanbank.com",
            subject="Credit",
            ref_id=None,
            amount=1500.0,
            sender_name="MUHAMMAD AHMAD",
            raw_snippet="Received Rs 1500",
            received_at=_iso(now - timedelta(minutes=45)),
        )
        assert old_email is not None

        db.insert_order_if_new(
            order_code="ORD04",
            student_name="Muhammad Ahmed",
            student_email="ahmed@uni.edu.pk",
            submitted_ref_id="99999999",
            submitted_sender_name="MUHAMMAD AHMED",
            expected_amount=1500.0,
            created_at=_iso(now),
        )

        outcome_old = await engine.process_new_order("ORD04")
        assert outcome_old.matched is False
        assert pretix.paid_orders == []

        # Email inside 30-min window with fuzzy name match should auto-verify
        fresh_email = db.insert_bank_email(
            message_id="<msg-fresh@bank.pk>",
            sender_address="alerts@meezanbank.com",
            subject="Credit",
            ref_id=None,
            amount=1500.0,
            sender_name="MUHAMMAD AHMAD",
            raw_snippet="Received Rs 1500",
            received_at=_iso(now + timedelta(minutes=10)),
        )
        assert fresh_email is not None

        outcome_fresh = await engine.process_new_bank_email(fresh_email.id)
        assert outcome_fresh.matched is True
        assert outcome_fresh.match_reason == "AUTO_FUZZY"
        assert pretix.paid_orders == ["ORD04"]
        assert db.get_bank_email(old_email.id).is_claimed == 0  # type: ignore[union-attr]
        assert db.get_bank_email(fresh_email.id).is_claimed == 1  # type: ignore[union-attr]
        db.close()

    asyncio.run(_run())


def test_pass2_allows_overpayment_and_rejects_underpayment(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(str(tmp_path / "matcher.db"))
        pretix = FakePretixClient()
        notifier = FakeNotifier()
        engine = MatchingEngine(_make_settings(db.db_path), db, pretix, notifier)  # type: ignore[arg-type]

        now = datetime.now(timezone.utc)
        under_email = db.insert_bank_email(
            message_id="<msg-p2-under@bank.pk>",
            sender_address="alerts@abl.com",
            subject="ABL Credit",
            ref_id=None,
            amount=1450.0,
            sender_name="ZAINAB BATOOL",
            raw_snippet="PKR 1450.00 received",
            received_at=_iso(now + timedelta(minutes=2)),
        )
        assert under_email is not None

        db.insert_order_if_new(
            order_code="ORD_P2",
            student_name="Zainab Batool",
            student_email="zainab@uni.edu.pk",
            submitted_ref_id="",
            submitted_sender_name="ZAINAB BATOOL",
            expected_amount=1500.0,
            created_at=_iso(now),
        )

        outcome_under = await engine.process_new_order("ORD_P2")
        assert outcome_under.matched is False
        assert pretix.paid_orders == []

        over_email = db.insert_bank_email(
            message_id="<msg-p2-over@bank.pk>",
            sender_address="alerts@abl.com",
            subject="ABL Credit",
            ref_id=None,
            amount=1550.0,
            sender_name="ZAINAB BATOOL",
            raw_snippet="PKR 1550.00 received",
            received_at=_iso(now + timedelta(minutes=4)),
        )
        assert over_email is not None

        outcome_over = await engine.process_new_bank_email(over_email.id)
        assert outcome_over.matched is True
        assert outcome_over.match_reason == "AUTO_FUZZY"
        assert pretix.paid_orders == ["ORD_P2"]
        assert db.get_bank_email(under_email.id).is_claimed == 0  # type: ignore[union-attr]
        assert db.get_bank_email(over_email.id).is_claimed == 1  # type: ignore[union-attr]
        db.close()

    asyncio.run(_run())


def test_pass2_ambiguity_leaves_order_pending(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(str(tmp_path / "matcher.db"))
        pretix = FakePretixClient()
        notifier = FakeNotifier()
        engine = MatchingEngine(_make_settings(db.db_path), db, pretix, notifier)  # type: ignore[arg-type]

        now = datetime.now(timezone.utc)
        for idx in (1, 2):
            db.insert_bank_email(
                message_id=f"<dup-{idx}@bank.pk>",
                sender_address="alerts@meezanbank.com",
                subject="Credit",
                ref_id=None,
                amount=1500.0,
                sender_name="BILAL KHAN",
                raw_snippet="Credited 1500",
                received_at=_iso(now + timedelta(minutes=idx)),
            )

        db.insert_order_if_new(
            order_code="ORD05",
            student_name="Bilal Khan",
            student_email="bilal@uni.edu.pk",
            submitted_ref_id="",
            submitted_sender_name="BILAL KHAN",
            expected_amount=1500.0,
            created_at=_iso(now),
        )

        outcome = await engine.process_new_order("ORD05")
        assert outcome.matched is False
        assert pretix.paid_orders == []
        assert notifier.pending == ["ORD05"]
        assert db.get_order("ORD05").status == "PENDING"  # type: ignore[union-attr]
        db.close()

    asyncio.run(_run())


def test_pretix_failure_does_not_claim_email_or_mark_paid(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(str(tmp_path / "matcher.db"))
        pretix = FakePretixClient(fail_mark_paid=True)
        notifier = FakeNotifier()
        engine = MatchingEngine(_make_settings(db.db_path), db, pretix, notifier)  # type: ignore[arg-type]

        now = datetime.now(timezone.utc)
        email = db.insert_bank_email(
            message_id="<fail-1@bank.pk>",
            sender_address="alerts@hbl.com",
            subject="Credit",
            ref_id="TID77777",
            amount=1500.0,
            sender_name="ZARA KHAN",
            raw_snippet="Credited 1500",
            received_at=_iso(now),
        )
        assert email is not None

        db.insert_order_if_new(
            order_code="ORD06",
            student_name="Zara Khan",
            student_email="zara@uni.edu.pk",
            submitted_ref_id="TID77777",
            submitted_sender_name="ZARA KHAN",
            expected_amount=1500.0,
            created_at=_iso(now),
        )

        outcome = await engine.process_new_order("ORD06")
        assert outcome.matched is False
        assert db.get_order("ORD06").status == "PENDING"  # type: ignore[union-attr]
        assert db.get_bank_email(email.id).is_claimed == 0  # type: ignore[union-attr]
        assert notifier.pending == ["ORD06"]
        db.close()

    asyncio.run(_run())


def test_concurrent_manual_approval_prevents_double_pretix_call(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(str(tmp_path / "matcher.db"))
        pretix = FakePretixClient()
        engine = MatchingEngine(_make_settings(db.db_path), db, pretix, None)  # type: ignore[arg-type]

        now = datetime.now(timezone.utc)
        email = db.insert_bank_email(
            message_id="<manual-1@bank.pk>",
            sender_address="alerts@alfalah.com",
            subject="Credit",
            ref_id="RRN554433",
            amount=1800.0,
            sender_name="HAMZA ALI",
            raw_snippet="Credited 1800",
            received_at=_iso(now),
        )
        assert email is not None

        db.insert_order_if_new(
            order_code="ORD07",
            student_name="Hamza Ali",
            student_email="hamza@uni.edu.pk",
            submitted_ref_id="WRONG_TID",
            submitted_sender_name="DIFFERENT NAME",
            expected_amount=1800.0,
            created_at=_iso(now),
        )

        results = await asyncio.gather(
            engine.manual_approve_order(
                order_code="ORD07",
                admin_username="admin1",
                email_id=email.id,
            ),
            engine.manual_approve_order(
                order_code="ORD07",
                admin_username="admin2",
                email_id=email.id,
            ),
            return_exceptions=True,
        )

        successes = [r for r in results if not isinstance(r, BaseException)]
        conflicts = [r for r in results if isinstance(r, ConflictError)]
        assert len(successes) == 1
        assert len(conflicts) == 1
        assert pretix.paid_orders == ["ORD07"]

        stats = db.get_stats()
        assert stats.manual_paid == 1
        assert stats.unclaimed_emails == 0
        assert stats.total_pkr_collected == 1800.0
        db.close()

    asyncio.run(_run())


def test_pretix_client_parses_order_and_calls_endpoints(tmp_path: Path) -> None:
    async def _run() -> None:
        seen_requests: list[tuple[str, str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append(
                (request.method, request.url.path, request.headers.get("Authorization", ""))
            )
            if request.method == "GET" and request.url.path.endswith("/orders/ABC12/"):
                return httpx.Response(
                    200,
                    json={
                        "code": "ABC12",
                        "status": "n",
                        "email": "student@uni.edu.pk",
                        "total": "1500.00",
                        "datetime": "2026-11-28T12:00:00Z",
                        "positions": [
                            {
                                "attendee_name": "Sara Khan",
                                "answers": [
                                    {
                                        "question_identifier": "PAYMENT_TID",
                                        "answer": "tid-889900",
                                    },
                                    {
                                        "question_identifier": "SENDER_NAME",
                                        "answer": "Mr. Sara Khan",
                                    },
                                ],
                            }
                        ],
                    },
                )
            if request.method == "POST" and request.url.path.endswith("/mark_paid/"):
                payload = json.loads(request.content.decode("utf-8"))
                assert payload == {"send_mail": True}
                return httpx.Response(200, json={"status": "p"})
            if request.method == "POST" and request.url.path.endswith("/mark_canceled/"):
                payload = json.loads(request.content.decode("utf-8"))
                assert payload == {"send_mail": True, "cancellation_fee": "0.00"}
                return httpx.Response(200, json={"status": "c"})
            return httpx.Response(404)

        client = PretixClient(
            _make_settings(str(tmp_path / "unused.db")),
            transport=httpx.MockTransport(handler),
        )
        details = await client.get_order("ABC12")
        assert details.order_code == "ABC12"
        assert details.student_name == "Sara Khan"
        assert details.expected_amount == 1500.0
        assert details.submitted_ref_id == "TID-889900"
        assert details.submitted_sender_name == "SARA KHAN"

        await client.mark_order_paid("ABC12")
        await client.mark_order_canceled("ABC12")
        await client.close()

        assert len(seen_requests) == 3
        assert all(auth == "Token test-token" for _, _, auth in seen_requests)

    asyncio.run(_run())


def test_sqlite_wal_and_lookup_queries(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "wal_check.db"))
    mode = db._conn.execute("PRAGMA journal_mode;").fetchone()[0]
    fk = db._conn.execute("PRAGMA foreign_keys;").fetchone()[0]
    assert str(mode).lower() == "wal"
    assert int(fk) == 1

    db.insert_order_if_new(
        order_code="LOOK1",
        student_name="Amina Bibi",
        student_email="amina@uni.edu.pk",
        submitted_ref_id="TID100_SPECIAL",
        submitted_sender_name="AMINA BIBI",
        expected_amount=1200.0,
    )
    # Wildcard '%' in query must be escaped and match nothing here
    assert db.lookup_orders("%") == []
    assert len(db.lookup_orders("amina@uni")) == 1
    assert len(db.lookup_orders("TID100_SPECIAL")) == 1
    db.close()


def test_webhook_auth_and_order_sync_endpoints(tmp_path: Path) -> None:
    settings = _make_settings(str(tmp_path / "webhook.db"))
    app = create_app(settings)
    db = Database(settings.DATABASE_PATH)

    class StubPretix:
        async def get_order(self, order_code: str) -> PretixOrderDetails:
            return PretixOrderDetails(
                order_code=order_code,
                status="n",
                student_name="Ali Raza",
                student_email="ali@uni.edu.pk",
                expected_amount=1500.0,
                submitted_ref_id="TID998877",
                submitted_sender_name="ALI RAZA",
                created_at=_iso(datetime.now(timezone.utc)),
            )

        async def mark_order_paid(self, order_code: str) -> None:
            return None

        async def mark_order_canceled(self, order_code: str) -> None:
            return None

    pretix_stub = StubPretix()
    matcher = MatchingEngine(settings, db, pretix_stub, None)  # type: ignore[arg-type]
    app.state.settings = settings
    app.state.db = db
    app.state.pretix_client = pretix_stub
    app.state.matcher = matcher

    client = TestClient(app)

    # Reject missing or wrong secret
    unauth_resp = client.post(
        "/internal/webhook/pretix",
        json={"organizer": "uni-society", "event": "techfest", "code": "WH001", "action": "pretix.event.order.placed"},
    )
    assert unauth_resp.status_code == 401

    # Accept X-Webhook-Secret header
    placed_resp = client.post(
        "/internal/webhook/pretix",
        headers={"X-Webhook-Secret": "test-secret"},
        json={"organizer": "uni-society", "event": "techfest", "code": "WH001", "action": "pretix.event.order.placed"},
    )
    assert placed_resp.status_code == 200
    assert placed_resp.json() == {"status": "pending", "order_code": "WH001"}

    # Sync manual paid action from Pretix /control/ via ?secret= query param
    paid_resp = client.post(
        "/internal/webhook/pretix?secret=test-secret",
        json={"organizer": "uni-society", "event": "techfest", "code": "WH001", "action": "pretix.event.order.paid"},
    )
    assert paid_resp.status_code == 200
    assert paid_resp.json() == {"status": "synced", "order_code": "WH001"}
    order = db.get_order("WH001")
    assert order is not None and order.status == "MANUAL_PAID"
    assert order.resolved_by == "PRETIX_CONTROL"
    db.close()


def test_discord_admin_authorization_and_ui_builders(tmp_path: Path) -> None:
    import discord

    settings = Settings(
        _env_file=None,
        DISCORD_GUILD_ID=123456,
        DISCORD_PENDING_CHANNEL_ID=789012,
        DISCORD_ADMIN_ROLE_ID=999,
        DISCORD_ADMIN_USER_IDS="111, 222",
        DATABASE_PATH=str(tmp_path / "bot_ui.db"),
    )

    class DummyUser:
        def __init__(self, user_id: int) -> None:
            self.id = user_id

    class DummyRole:
        def __init__(self, role_id: int) -> None:
            self.id = role_id

    class DummyMember(discord.Member):  # type: ignore[misc]
        def __init__(self, user_id: int, role_ids: list[int]) -> None:
            self._id = user_id
            self._roles_list = [DummyRole(rid) for rid in role_ids]

        @property
        def id(self) -> int:  # type: ignore[override]
            return self._id

        @property
        def roles(self):  # type: ignore[override]
            return self._roles_list

    class DummyInteraction:
        def __init__(self, user) -> None:
            self.user = user

    assert is_authorized(DummyInteraction(DummyUser(111)), settings) is True  # type: ignore[arg-type]
    assert is_authorized(DummyInteraction(DummyUser(333)), settings) is False  # type: ignore[arg-type]
    assert is_authorized(DummyInteraction(DummyMember(444, [999])), settings) is True  # type: ignore[arg-type]
    assert is_authorized(DummyInteraction(DummyMember(444, [888])), settings) is False  # type: ignore[arg-type]

    async def _check_ui() -> None:
        db = Database(settings.DATABASE_PATH)
        bot = TicketBot(settings, db)
        assert len(bot.tree.get_commands()) == 5

        order = OrderRecord(
            order_code="UI001",
            student_name="Zainab Batool",
            student_email="zainab@uni.edu.pk",
            submitted_ref_id="TID12345",
            submitted_sender_name="ZAINAB BATOOL",
            expected_amount=1500.0,
            status="PENDING",
            matched_email_id=None,
            resolved_by=None,
            created_at="2026-11-28T12:00:00+00:00",
            resolved_at=None,
        )
        email = BankEmailRecord(
            id=1,
            message_id="<ui-1@bank.pk>",
            sender_address="alerts@meezanbank.com",
            subject="Credit Alert",
            ref_id="TID12345",
            amount=1500.0,
            sender_name="ZAINAB BATOOL",
            raw_snippet="Credited PKR 1,500.00",
            is_claimed=0,
            claimed_by_order=None,
            received_at="2026-11-28T12:01:00+00:00",
        )

        assert build_pending_order_embed(order).title is not None
        assert build_resolved_order_embed(order, approved=True, actor_label="@admin").color == discord.Color.green()
        assert build_resolved_order_embed(order, approved=False, actor_label="@admin").color == discord.Color.red()
        assert build_auto_verified_embed(order, email, "AUTO_TID").color == discord.Color.green()
        assert build_bank_email_embed(email).color == discord.Color.blue()

        pending_view = PendingOrderView("UI001")
        confirm_view = ConfirmCancelView("UI001")
        assert len(pending_view.children) == 2
        assert len(confirm_view.children) == 1

        # Verify long/backtick-containing student inputs stay safely under Discord field limits
        long_order = OrderRecord(
            order_code="UI002",
            student_name="A" * 500 + "`@everyone`",
            student_email="long@uni.edu.pk",
            submitted_ref_id="TID" + "9" * 500,
            submitted_sender_name="SENDER " * 100,
            expected_amount=1500.0,
            status="PENDING",
            matched_email_id=None,
            resolved_by=None,
            created_at="2026-11-28T12:00:00+00:00",
            resolved_at=None,
        )
        long_embed = build_pending_order_embed(long_order)
        assert all(len(field.value or "") <= 1024 for field in long_embed.fields)
        db.close()

    asyncio.run(_check_ui())


def test_multipart_email_prefers_richer_html_parse() -> None:
    parsed = _extract_credit_from_bodies(
        "Transaction Alert - Allied Bank Limited",
        "PKR 500.00 has been received in your Account No: ***00XX.",
        (
            "<table>"
            "<tr><td>Amount</td><td>PKR 500.00</td></tr>"
            "<tr><td>Sender Name :</td><td>Ahmed Ali</td></tr>"
            "<tr><td>Transaction Reference :</td><td>777777</td></tr>"
            "</table>"
        ),
    )
    assert parsed is not None
    assert parsed.amount == 500.00
    assert parsed.sender_name == "AHMED ALI"
    assert parsed.ref_id == "777777"

