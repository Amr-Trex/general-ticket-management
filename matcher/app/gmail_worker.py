"""Async Gmail IMAP polling worker with reconnect and exponential backoff."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import email
from email.header import decode_header
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
import hashlib
import imaplib
import logging
import re

from app.config import Settings
from app.database import Database
from app.matching import MatchingEngine
from app.parsers import ParsedCredit, parse_bank_credit_email

logger = logging.getLogger(__name__)

_UID_RE = re.compile(rb"\bUID\s+(\d+)\b")
_MAX_SEEN_NON_CREDIT = 5000


@dataclass(frozen=True, slots=True)
class FetchedEmail:
    """Raw decoded email payload retrieved from Gmail IMAP."""

    message_id: str
    sender_address: str
    subject: str
    plain_body: str
    html_body: str
    received_at: str


def _decode_mime_header(raw_value: str | None) -> str:
    if not raw_value:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(raw_value):
        if isinstance(chunk, bytes):
            enc = charset or "utf-8"
            try:
                parts.append(chunk.decode(enc, errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def _decode_part_bytes(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        raw = part.get_payload()
        return str(raw) if isinstance(raw, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _extract_bodies(msg: Message) -> tuple[str, str]:
    plain_chunks: list[str] = []
    html_chunks: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            disp = (part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            ctype = part.get_content_type().lower()
            if ctype == "text/plain":
                plain_chunks.append(_decode_part_bytes(part))
            elif ctype == "text/html":
                html_chunks.append(_decode_part_bytes(part))
    else:
        ctype = msg.get_content_type().lower()
        body = _decode_part_bytes(msg)
        if ctype == "text/html":
            html_chunks.append(body)
        else:
            plain_chunks.append(body)

    return "\n".join(plain_chunks).strip(), "\n".join(html_chunks).strip()


def _parse_email_date(raw_date: str | None) -> datetime:
    if not raw_date:
        return datetime.now(timezone.utc)
    try:
        dt = parsedate_to_datetime(raw_date)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _sender_is_allowed(sender_addr: str, allowed_senders: set[str]) -> bool:
    if not allowed_senders or not sender_addr:
        return False
    addr = sender_addr.strip().lower()
    if addr in allowed_senders:
        return True
    return any(entry.startswith("@") and addr.endswith(entry) for entry in allowed_senders)


def _synthesize_message_id(sender_addr: str, raw_date: str, subject: str) -> str:
    normalized_date = re.sub(r"\s+", " ", raw_date).strip()
    digest = hashlib.sha256(
        f"{sender_addr}|{normalized_date}|{subject}".encode("utf-8")
    ).hexdigest()
    return f"<synthetic-{digest[:32]}@matcher.local>"


def _extract_credit_from_bodies(
    subject: str,
    plain_body: str,
    html_body: str,
) -> ParsedCredit | None:
    candidates: list[ParsedCredit] = []
    for body in (plain_body, html_body):
        if body:
            parsed = parse_bank_credit_email(subject, body)
            if parsed is not None:
                candidates.append(parsed)
    if plain_body and html_body:
        parsed_combined = parse_bank_credit_email(subject, f"{plain_body}\n{html_body}")
        if parsed_combined is not None:
            candidates.append(parsed_combined)
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda c: (int(c.ref_id is not None), int(bool(c.sender_name))),
    )


class GmailWorker:
    """Polls Gmail IMAP in a worker thread and triggers 2-pass matching."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        matcher: MatchingEngine,
    ) -> None:
        self.settings = settings
        self.db = db
        self.matcher = matcher
        self._stop_event = asyncio.Event()
        self._seen_non_credit_ids: set[str] = set()

    def stop(self) -> None:
        self._stop_event.set()

    def _remember_non_credit(self, message_id: str) -> None:
        if len(self._seen_non_credit_ids) >= _MAX_SEEN_NON_CREDIT:
            self._seen_non_credit_ids.clear()
        self._seen_non_credit_ids.add(message_id)

    def _fetch_recent_bank_emails_sync(
        self,
        skip_message_ids: set[str],
    ) -> list[FetchedEmail]:
        """Connect to imap.gmail.com:993, inspect last 24h headers, fetch unseen matches."""
        allowed_senders = self.settings.allowed_bank_senders_set
        if not allowed_senders:
            return []

        now_utc = datetime.now(timezone.utc)
        cutoff_utc = now_utc - timedelta(hours=24)
        since_str = (now_utc - timedelta(days=1)).strftime("%d-%b-%Y")

        client = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=30)
        try:
            client.login(self.settings.GMAIL_USER, self.settings.GMAIL_APP_PASSWORD)
            typ, _ = client.select(self.settings.GMAIL_MAILBOX, readonly=True)
            if typ != "OK":
                raise RuntimeError(f"Failed to select mailbox {self.settings.GMAIL_MAILBOX}")

            typ, data = client.uid("SEARCH", None, "SINCE", since_str)
            if typ != "OK" or not data or not data[0]:
                return []

            uids = data[0].split()
            if not uids:
                return []

            candidate_uids: list[bytes] = []
            for start in range(0, len(uids), 100):
                uid_batch = b",".join(uids[start : start + 100])
                typ, header_rows = client.uid(
                    "FETCH",
                    uid_batch,
                    "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT DATE)])",
                )
                if typ != "OK" or not header_rows:
                    continue

                for idx, item in enumerate(header_rows):
                    if not isinstance(item, tuple) or len(item) < 2:
                        continue
                    meta_bytes, raw_headers = item[0], item[1]
                    uid_match = _UID_RE.search(meta_bytes)
                    if not uid_match and idx + 1 < len(header_rows):
                        next_item = header_rows[idx + 1]
                        if isinstance(next_item, bytes):
                            uid_match = _UID_RE.search(next_item)
                    if not uid_match:
                        continue
                    uid = uid_match.group(1)

                    hdr_msg = email.message_from_bytes(raw_headers)
                    _, sender_addr = parseaddr(hdr_msg.get("From", ""))
                    sender_addr = sender_addr.strip().lower()
                    if not _sender_is_allowed(sender_addr, allowed_senders):
                        continue

                    raw_date = hdr_msg.get("Date", "")
                    msg_dt = _parse_email_date(raw_date)
                    if msg_dt < cutoff_utc:
                        continue

                    subject = _decode_mime_header(hdr_msg.get("Subject"))
                    msg_id = (hdr_msg.get("Message-ID") or "").strip()
                    if not msg_id:
                        msg_id = _synthesize_message_id(sender_addr, raw_date, subject)

                    if msg_id in skip_message_ids:
                        continue

                    candidate_uids.append(uid)

            fetched: list[FetchedEmail] = []
            for uid in candidate_uids:
                typ, msg_rows = client.uid("FETCH", uid, "(BODY.PEEK[])")
                if typ != "OK" or not msg_rows:
                    continue
                raw_rfc822: bytes | None = None
                for item in msg_rows:
                    if isinstance(item, tuple) and len(item) >= 2:
                        raw_rfc822 = item[1]
                        break
                if not raw_rfc822:
                    continue

                full_msg = email.message_from_bytes(raw_rfc822)
                _, sender_addr = parseaddr(full_msg.get("From", ""))
                sender_addr = sender_addr.strip().lower()
                raw_date = full_msg.get("Date", "")
                msg_dt = _parse_email_date(raw_date)
                subject = _decode_mime_header(full_msg.get("Subject"))
                msg_id = (full_msg.get("Message-ID") or "").strip()
                if not msg_id:
                    msg_id = _synthesize_message_id(sender_addr, raw_date, subject)

                if msg_id in skip_message_ids:
                    continue

                plain_body, html_body = _extract_bodies(full_msg)
                fetched.append(
                    FetchedEmail(
                        message_id=msg_id,
                        sender_address=sender_addr,
                        subject=subject,
                        plain_body=plain_body,
                        html_body=html_body,
                        received_at=msg_dt.replace(microsecond=0).isoformat(),
                    )
                )

            return fetched
        finally:
            try:
                client.close()
            except Exception:
                pass
            try:
                client.logout()
            except Exception:
                pass

    async def poll_once(self) -> int:
        """Run one IMAP poll cycle, store new credit emails, and trigger matching."""
        skip_ids = set(self._seen_non_credit_ids)
        # Snapshot existing Message-IDs on the event-loop thread
        skip_ids.update(self.db.list_recent_message_ids(limit=2000))

        fetched = await asyncio.to_thread(self._fetch_recent_bank_emails_sync, skip_ids)
        new_credits = 0

        for item in fetched:
            if self.db.has_bank_email(item.message_id):
                continue

            parsed = _extract_credit_from_bodies(
                item.subject,
                item.plain_body,
                item.html_body,
            )
            if parsed is None:
                self._remember_non_credit(item.message_id)
                logger.debug(
                    "Ignored non-credit email message_id=%s from=%s",
                    item.message_id,
                    item.sender_address,
                )
                continue

            inserted = self.db.insert_bank_email(
                message_id=item.message_id,
                sender_address=item.sender_address,
                subject=item.subject,
                ref_id=parsed.ref_id,
                amount=parsed.amount,
                sender_name=parsed.sender_name,
                raw_snippet=parsed.raw_snippet,
                received_at=item.received_at,
            )
            if inserted is None:
                continue

            new_credits += 1
            logger.info(
                "Stored bank credit #%s amount=%.2f ref=%s sender=%s template=%s",
                inserted.id,
                inserted.amount,
                inserted.ref_id,
                inserted.sender_name,
                parsed.bank_template,
            )
            await self.matcher.process_new_bank_email(inserted.id)

        return new_credits

    async def run_forever(self) -> None:
        """Continuously poll Gmail IMAP with reconnect & exponential error backoff."""
        backoff = 5
        max_backoff = 120
        poll_interval = max(5, self.settings.GMAIL_POLL_INTERVAL_SECONDS)

        logger.info(
            "Starting Gmail IMAP worker (mailbox=%s interval=%ss)",
            self.settings.GMAIL_MAILBOX,
            poll_interval,
        )

        while not self._stop_event.is_set():
            try:
                await self.poll_once()
                backoff = 5
                wait_seconds = poll_interval
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Gmail IMAP poll failed (%s); retrying in %ss",
                    exc,
                    backoff,
                )
                wait_seconds = backoff
                backoff = min(backoff * 2, max_backoff)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_seconds)
            except asyncio.TimeoutError:
                continue
