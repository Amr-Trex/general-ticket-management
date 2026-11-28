"""Bidirectional 2-pass payment auto-matching and manual resolution engine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Protocol

from app.config import Settings
from app.database import BankEmailRecord, ConflictError, Database, OrderRecord
from app.parsers import names_are_similar, normalize_ref_id
from app.pretix_client import PretixClient

logger = logging.getLogger(__name__)


class MatcherNotifier(Protocol):
    """Notification interface implemented by the Discord bot."""

    async def notify_auto_verified(
        self, order: OrderRecord, email: BankEmailRecord, match_reason: str
    ) -> None: ...

    async def notify_pending_order(self, order: OrderRecord) -> None: ...

    async def notify_unmatched_bank_email(self, email: BankEmailRecord) -> None: ...


@dataclass(frozen=True, slots=True)
class MatchOutcome:
    """Result returned after attempting to match an order or bank email."""

    matched: bool
    match_reason: str | None = None
    order: OrderRecord | None = None
    email: BankEmailRecord | None = None


def _parse_utc(iso_str: str) -> datetime:
    cleaned = iso_str.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class MatchingEngine:
    """Executes bidirectional 2-pass matching and locked manual resolutions."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        pretix: PretixClient,
        notifier: MatcherNotifier | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.pretix = pretix
        self.notifier = notifier

    def _within_window(self, ts_a: str, ts_b: str) -> bool:
        delta_seconds = abs((_parse_utc(ts_a) - _parse_utc(ts_b)).total_seconds())
        return delta_seconds <= self.settings.MATCH_TIME_WINDOW_MINUTES * 60

    @staticmethod
    def _pass1_matches(order: OrderRecord, email: BankEmailRecord) -> bool:
        order_ref = normalize_ref_id(order.submitted_ref_id)
        email_ref = normalize_ref_id(email.ref_id)
        if not order_ref or not email_ref:
            return False
        if order_ref != email_ref:
            return False
        return round(email.amount, 2) >= round(order.expected_amount, 2)

    def _pass2_matches(self, order: OrderRecord, email: BankEmailRecord) -> bool:
        if round(email.amount, 2) != round(order.expected_amount, 2):
            return False
        if not self._within_window(order.created_at, email.received_at):
            return False
        return names_are_similar(
            email.sender_name,
            order.submitted_sender_name,
            threshold=self.settings.FUZZY_NAME_THRESHOLD,
        )

    async def _finalize_auto_match(
        self,
        order: OrderRecord,
        email: BankEmailRecord,
        match_reason: str,
    ) -> tuple[OrderRecord, BankEmailRecord] | None:
        """Mark paid in Pretix first; only then commit SQLite claim + AUTO_PAID."""
        try:
            await self.pretix.mark_order_paid(order.order_code)
        except Exception:
            logger.exception(
                "Pretix mark_paid failed for auto-matched order=%s email=#%s (%s)",
                order.order_code,
                email.id,
                match_reason,
            )
            return None

        updated_order, updated_email = self.db.complete_auto_match(
            order_code=order.order_code,
            email_id=email.id,
            resolved_by=match_reason,
        )
        logger.info(
            "Auto-verified order=%s with bank_email=#%s via %s",
            updated_order.order_code,
            updated_email.id,
            match_reason,
        )
        return updated_order, updated_email

    async def process_new_order(self, order_code: str) -> MatchOutcome:
        """Run Pass 1 and Pass 2 matching for a newly placed Pretix order."""
        matched_pair: tuple[OrderRecord, BankEmailRecord, str] | None = None
        pending_order: OrderRecord | None = None

        async with self.db.lock:
            order = self.db.get_order(order_code)
            if order is None or order.status != "PENDING":
                return MatchOutcome(matched=False, order=order)

            unclaimed = self.db.find_unclaimed_emails_for_matching()
            pending_orders = self.db.find_pending_orders_for_matching()

            candidate_email: BankEmailRecord | None = None
            match_reason: str | None = None

            p1_emails = [e for e in unclaimed if self._pass1_matches(order, e)]
            if len(p1_emails) == 1:
                p1_reverse = [
                    o for o in pending_orders if self._pass1_matches(o, p1_emails[0])
                ]
                if len(p1_reverse) == 1:
                    candidate_email = p1_emails[0]
                    match_reason = "AUTO_TID"
            elif len(p1_emails) == 0:
                p2_emails = [e for e in unclaimed if self._pass2_matches(order, e)]
                if len(p2_emails) == 1:
                    p2_reverse = [
                        o for o in pending_orders if self._pass2_matches(o, p2_emails[0])
                    ]
                    if len(p2_reverse) == 1:
                        candidate_email = p2_emails[0]
                        match_reason = "AUTO_FUZZY"

            if candidate_email is not None and match_reason is not None:
                finalized = await self._finalize_auto_match(
                    order, candidate_email, match_reason
                )
                if finalized is not None:
                    matched_pair = (finalized[0], finalized[1], match_reason)
                else:
                    pending_order = self.db.get_order(order_code)
            else:
                pending_order = order

        if matched_pair is not None:
            upd_order, upd_email, reason = matched_pair
            if self.notifier is not None:
                try:
                    await self.notifier.notify_auto_verified(upd_order, upd_email, reason)
                except Exception:
                    logger.exception(
                        "Failed to post Discord auto-verified notification for %s",
                        upd_order.order_code,
                    )
            return MatchOutcome(
                matched=True,
                match_reason=reason,
                order=upd_order,
                email=upd_email,
            )

        if pending_order is not None and self.notifier is not None:
            try:
                await self.notifier.notify_pending_order(pending_order)
            except Exception:
                logger.exception(
                    "Failed to post Discord pending notification for %s",
                    pending_order.order_code,
                )
        return MatchOutcome(matched=False, order=pending_order)

    async def process_new_bank_email(self, email_id: int) -> MatchOutcome:
        """Run Pass 1 and Pass 2 matching for a newly parsed bank credit email."""
        matched_pair: tuple[OrderRecord, BankEmailRecord, str] | None = None
        unmatched_email: BankEmailRecord | None = None

        async with self.db.lock:
            email = self.db.get_bank_email(email_id)
            if email is None or email.is_claimed != 0:
                return MatchOutcome(matched=False, email=email)

            pending_orders = self.db.find_pending_orders_for_matching()
            unclaimed = self.db.find_unclaimed_emails_for_matching()

            candidate_order: OrderRecord | None = None
            match_reason: str | None = None

            p1_orders = [o for o in pending_orders if self._pass1_matches(o, email)]
            if len(p1_orders) == 1:
                p1_forward = [
                    e for e in unclaimed if self._pass1_matches(p1_orders[0], e)
                ]
                if len(p1_forward) == 1:
                    candidate_order = p1_orders[0]
                    match_reason = "AUTO_TID"
            elif len(p1_orders) == 0:
                p2_orders = [o for o in pending_orders if self._pass2_matches(o, email)]
                if len(p2_orders) == 1:
                    p2_forward = [
                        e for e in unclaimed if self._pass2_matches(p2_orders[0], e)
                    ]
                    if len(p2_forward) == 1:
                        candidate_order = p2_orders[0]
                        match_reason = "AUTO_FUZZY"

            if candidate_order is not None and match_reason is not None:
                finalized = await self._finalize_auto_match(
                    candidate_order, email, match_reason
                )
                if finalized is not None:
                    matched_pair = (finalized[0], finalized[1], match_reason)
                else:
                    unmatched_email = self.db.get_bank_email(email_id)
            else:
                unmatched_email = email

        if matched_pair is not None:
            upd_order, upd_email, reason = matched_pair
            if self.notifier is not None:
                try:
                    await self.notifier.notify_auto_verified(upd_order, upd_email, reason)
                except Exception:
                    logger.exception(
                        "Failed to post Discord auto-verified notification for %s",
                        upd_order.order_code,
                    )
            return MatchOutcome(
                matched=True,
                match_reason=reason,
                order=upd_order,
                email=upd_email,
            )

        if unmatched_email is not None and self.notifier is not None:
            try:
                await self.notifier.notify_unmatched_bank_email(unmatched_email)
            except Exception:
                logger.exception(
                    "Failed to post Discord bank-email notification for #%s",
                    unmatched_email.id,
                )
        return MatchOutcome(matched=False, email=unmatched_email)

    async def manual_approve_order(
        self,
        *,
        order_code: str,
        admin_username: str,
        email_id: int | None = None,
    ) -> tuple[OrderRecord, BankEmailRecord | None]:
        """Atomically verify preconditions, mark paid in Pretix, and update SQLite."""
        async with self.db.lock:
            order = self.db.get_order(order_code)
            if order is None:
                raise LookupError(f"Order `{order_code}` was not found.")
            if order.status != "PENDING":
                raise ConflictError(
                    f"Order `{order_code}` is already `{order.status}` "
                    f"(resolved by {order.resolved_by or 'system'})."
                )

            if email_id is not None:
                email = self.db.get_bank_email(email_id)
                if email is None:
                    raise LookupError(f"Bank email `#{email_id}` was not found.")
                if email.is_claimed != 0:
                    raise ConflictError(
                        f"Bank email `#{email_id}` is already claimed by `{email.claimed_by_order}`."
                    )

            await self.pretix.mark_order_paid(order_code)
            return self.db.complete_manual_approval(
                order_code=order_code,
                resolved_by=admin_username,
                email_id=email_id,
            )

    async def manual_cancel_order(
        self,
        *,
        order_code: str,
        admin_username: str,
    ) -> OrderRecord:
        """Atomically verify PENDING state, cancel in Pretix, and update SQLite."""
        async with self.db.lock:
            order = self.db.get_order(order_code)
            if order is None:
                raise LookupError(f"Order `{order_code}` was not found.")
            if order.status != "PENDING":
                raise ConflictError(
                    f"Order `{order_code}` is already `{order.status}` "
                    f"(resolved by {order.resolved_by or 'system'})."
                )

            await self.pretix.mark_order_canceled(order_code)
            return self.db.mark_order_canceled(
                order_code=order_code,
                resolved_by=admin_username,
            )
