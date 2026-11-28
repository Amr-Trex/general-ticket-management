"""Async Pretix REST API client."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

from app.config import Settings
from app.parsers import normalize_name, normalize_ref_id


class PretixAPIError(Exception):
    """Raised when a Pretix REST API call fails."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class PretixOrderDetails:
    """Normalized order details fetched from Pretix."""

    order_code: str
    status: str
    student_name: str
    student_email: str
    expected_amount: float
    submitted_ref_id: str
    submitted_sender_name: str
    created_at: str


def _parse_pretix_datetime(raw_dt: str | None) -> str:
    if not raw_dt:
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    normalized = raw_dt.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _extract_attendee_name(data: dict[str, Any]) -> str:
    positions = data.get("positions") or []
    for pos in positions:
        attendee_name = (pos.get("attendee_name") or "").strip()
        if attendee_name:
            return attendee_name
        parts = pos.get("attendee_name_parts")
        if isinstance(parts, dict):
            joined = " ".join(
                str(val).strip()
                for key, val in parts.items()
                if key != "_scheme" and val
            ).strip()
            if joined:
                return joined

    invoice_addr = data.get("invoice_address") or {}
    if isinstance(invoice_addr, dict):
        inv_name = (invoice_addr.get("name") or "").strip()
        if inv_name:
            return inv_name
    return ""


class PretixClient:
    """Async wrapper around the Pretix Organizer/Event Orders API."""

    def __init__(
        self,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self._client = httpx.AsyncClient(
            base_url=settings.PRETIX_BASE_URL or "https://localhost",
            headers={
                "Authorization": f"Token {settings.PRETIX_API_TOKEN}",
                "Accept": "application/json",
            },
            timeout=httpx.Timeout(15.0, connect=5.0),
            transport=transport,
        )

    def _order_url(self, order_code: str, action: str = "") -> str:
        org = self.settings.PRETIX_ORGANIZER_SLUG
        event = self.settings.PRETIX_EVENT_SLUG
        suffix = f"/{action.strip('/')}/" if action else "/"
        return f"/api/v1/organizers/{org}/events/{event}/orders/{order_code}{suffix}"

    async def get_order(self, order_code: str) -> PretixOrderDetails:
        """Fetch full order details and payment question answers from Pretix."""
        url = self._order_url(order_code)
        try:
            resp = await self._client.get(url)
        except httpx.HTTPError as exc:
            raise PretixAPIError(f"Network error fetching order {order_code}: {exc}") from exc

        if resp.status_code >= 400:
            raise PretixAPIError(
                f"Pretix GET order {order_code} failed ({resp.status_code}): {resp.text[:300]}",
                status_code=resp.status_code,
            )

        data = resp.json()
        tid_key = self.settings.TID_QUESTION_IDENTIFIER.strip().upper()
        sender_key = self.settings.SENDER_NAME_QUESTION_IDENTIFIER.strip().upper()

        raw_tid = ""
        raw_sender = ""
        fallback_email = ""

        for pos in data.get("positions") or []:
            if not fallback_email and pos.get("attendee_email"):
                fallback_email = str(pos["attendee_email"]).strip()
            for ans in pos.get("answers") or []:
                q_id = str(ans.get("question_identifier") or "").strip().upper()
                ans_text = str(ans.get("answer") or "").strip()
                if not ans_text:
                    continue
                if q_id == tid_key and not raw_tid:
                    raw_tid = ans_text
                elif q_id == sender_key and not raw_sender:
                    raw_sender = ans_text

        student_email = (data.get("email") or fallback_email or "").strip()
        student_name = _extract_attendee_name(data) or raw_sender or student_email
        normalized_tid = normalize_ref_id(raw_tid) or raw_tid.strip().upper()
        normalized_sender = normalize_name(raw_sender)

        try:
            expected_amount = round(float(data.get("total", 0.0)), 2)
        except (TypeError, ValueError) as exc:
            raise PretixAPIError(f"Invalid order total in Pretix response for {order_code}") from exc

        return PretixOrderDetails(
            order_code=str(data.get("code") or order_code),
            status=str(data.get("status") or "n"),
            student_name=student_name,
            student_email=student_email,
            expected_amount=expected_amount,
            submitted_ref_id=normalized_tid,
            submitted_sender_name=normalized_sender,
            created_at=_parse_pretix_datetime(data.get("datetime")),
        )

    async def mark_order_paid(self, order_code: str) -> None:
        """Mark an order paid in Pretix and trigger QR ticket email delivery."""
        url = self._order_url(order_code, "mark_paid")
        try:
            resp = await self._client.post(url, json={"send_mail": True})
        except httpx.HTTPError as exc:
            raise PretixAPIError(
                f"Network error marking order {order_code} paid: {exc}"
            ) from exc

        if resp.status_code >= 400:
            raise PretixAPIError(
                f"Pretix mark_paid {order_code} failed ({resp.status_code}): {resp.text[:300]}",
                status_code=resp.status_code,
            )

    async def mark_order_canceled(self, order_code: str) -> None:
        """Cancel an unpaid order in Pretix and notify the customer."""
        url = self._order_url(order_code, "mark_canceled")
        try:
            resp = await self._client.post(
                url,
                json={"send_mail": True, "cancellation_fee": "0.00"},
            )
        except httpx.HTTPError as exc:
            raise PretixAPIError(
                f"Network error canceling order {order_code}: {exc}"
            ) from exc

        if resp.status_code >= 400:
            raise PretixAPIError(
                f"Pretix mark_canceled {order_code} failed ({resp.status_code}): {resp.text[:300]}",
                status_code=resp.status_code,
            )

    async def close(self) -> None:
        await self._client.aclose()
