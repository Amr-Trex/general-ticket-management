"""FastAPI entrypoint and lifespan orchestrating Gmail IMAP and Discord bot tasks."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import hmac
import logging

from fastapi import FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel

from app.config import Settings, get_settings
from app.database import Database, utc_now_iso
from app.discord_bot import TicketBot, build_resolved_order_embed
from app.gmail_worker import GmailWorker
from app.matching import MatchingEngine
from app.pretix_client import PretixAPIError, PretixClient

logger = logging.getLogger(__name__)


class PretixWebhookPayload(BaseModel):
    """JSON body sent by Pretix event webhooks."""

    notification_id: int | None = None
    organizer: str | None = None
    event: str | None = None
    code: str | None = None
    action: str


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


def _verify_webhook_secret(
    expected_secret: str,
    header_secret: str | None,
    query_secret: str | None,
) -> bool:
    candidate = header_secret if header_secret is not None else query_secret
    if not expected_secret or candidate is None:
        return False
    return hmac.compare_digest(candidate, expected_secret)


def _log_background_task_result(task: asyncio.Task[object]) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "Background task %s crashed: %s",
            task.get_name(),
            exc,
            exc_info=(type(exc), exc, exc.__traceback__),
        )


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    """Create the FastAPI application with managed worker lifecycles."""

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        settings = custom_settings or get_settings()
        _configure_logging(settings.LOG_LEVEL)
        settings.validate_runtime()

        db = Database(settings.DATABASE_PATH)
        pretix_client = PretixClient(settings)
        bot = TicketBot(settings, db)
        matcher = MatchingEngine(settings, db, pretix_client, notifier=bot)
        bot.attach_matcher(matcher)
        gmail_worker = GmailWorker(settings, db, matcher)

        application.state.settings = settings
        application.state.db = db
        application.state.pretix_client = pretix_client
        application.state.bot = bot
        application.state.matcher = matcher
        application.state.gmail_worker = gmail_worker

        bot_task = asyncio.create_task(
            bot.start(settings.DISCORD_BOT_TOKEN),
            name="discord-bot",
        )
        bot_task.add_done_callback(_log_background_task_result)
        gmail_task = asyncio.create_task(
            gmail_worker.run_forever(),
            name="gmail-imap-worker",
        )
        gmail_task.add_done_callback(_log_background_task_result)

        logger.info("Matcher service started cleanly")
        try:
            yield
        finally:
            logger.info("Shutting down matcher service...")
            gmail_worker.stop()
            gmail_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await gmail_task

            with suppress(Exception):
                await bot.close()
            bot_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await bot_task

            await pretix_client.close()
            db.close()
            logger.info("Matcher service shutdown complete")

    application = FastAPI(
        title="University Event Payment Matcher",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @application.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.post("/internal/webhook/pretix")
    async def pretix_webhook(
        request: Request,
        payload: PretixWebhookPayload,
        x_webhook_secret: str | None = Header(default=None, alias="X-Webhook-Secret"),
        secret: str | None = Query(default=None),
    ) -> dict[str, str]:
        settings: Settings = request.app.state.settings
        db: Database = request.app.state.db
        pretix_client: PretixClient = request.app.state.pretix_client
        matcher: MatchingEngine = request.app.state.matcher

        if not _verify_webhook_secret(
            settings.PRETIX_WEBHOOK_SECRET,
            x_webhook_secret,
            secret,
        ):
            raise HTTPException(status_code=401, detail="Invalid webhook secret")

        if payload.organizer and payload.organizer != settings.PRETIX_ORGANIZER_SLUG:
            return {"status": "ignored", "reason": "organizer_mismatch"}
        if payload.event and payload.event != settings.PRETIX_EVENT_SLUG:
            return {"status": "ignored", "reason": "event_mismatch"}

        if payload.action == "pretix.event.order.placed":
            if not payload.code:
                raise HTTPException(status_code=400, detail="Missing order code")

            try:
                details = await pretix_client.get_order(payload.code)
            except PretixAPIError as exc:
                logger.error("Failed to fetch Pretix order %s: %s", payload.code, exc)
                raise HTTPException(status_code=502, detail="Pretix API error") from exc

            async with db.lock:
                if details.expected_amount <= 0:
                    db.insert_order_if_new(
                        order_code=details.order_code,
                        student_name=details.student_name,
                        student_email=details.student_email,
                        submitted_ref_id=details.submitted_ref_id,
                        submitted_sender_name=details.submitted_sender_name,
                        expected_amount=details.expected_amount,
                        created_at=details.created_at,
                        status="AUTO_PAID",
                        resolved_by="PRETIX_FREE",
                        resolved_at=utc_now_iso(),
                    )
                    return {"status": "recorded_free", "order_code": details.order_code}

                if details.status == "p":
                    db.insert_order_if_new(
                        order_code=details.order_code,
                        student_name=details.student_name,
                        student_email=details.student_email,
                        submitted_ref_id=details.submitted_ref_id,
                        submitted_sender_name=details.submitted_sender_name,
                        expected_amount=details.expected_amount,
                        created_at=details.created_at,
                        status="MANUAL_PAID",
                        resolved_by="PRETIX_CONTROL",
                        resolved_at=utc_now_iso(),
                    )
                    return {"status": "recorded_paid", "order_code": details.order_code}

                if details.status in {"c", "e"}:
                    db.insert_order_if_new(
                        order_code=details.order_code,
                        student_name=details.student_name,
                        student_email=details.student_email,
                        submitted_ref_id=details.submitted_ref_id,
                        submitted_sender_name=details.submitted_sender_name,
                        expected_amount=details.expected_amount,
                        created_at=details.created_at,
                        status="CANCELED",
                        resolved_by="PRETIX_CONTROL",
                        resolved_at=utc_now_iso(),
                    )
                    return {"status": "recorded_canceled", "order_code": details.order_code}

                order, created = db.insert_order_if_new(
                    order_code=details.order_code,
                    student_name=details.student_name,
                    student_email=details.student_email,
                    submitted_ref_id=details.submitted_ref_id,
                    submitted_sender_name=details.submitted_sender_name,
                    expected_amount=details.expected_amount,
                    created_at=details.created_at,
                )
            if not created:
                return {"status": "duplicate", "order_code": order.order_code}

            outcome = await matcher.process_new_order(order.order_code)
            return {
                "status": "matched" if outcome.matched else "pending",
                "order_code": order.order_code,
            }

        if payload.action == "pretix.event.order.paid":
            if not payload.code:
                raise HTTPException(status_code=400, detail="Missing order code")
            async with db.lock:
                updated = db.sync_order_status_from_pretix(
                    order_code=payload.code,
                    new_status="MANUAL_PAID",
                    resolved_by="PRETIX_CONTROL",
                )
                synced_order = db.get_order(payload.code) if updated else None
            bot = getattr(request.app.state, "bot", None)
            if synced_order is not None and bot is not None:
                try:
                    await bot.update_pending_order_message(
                        synced_order.order_code,
                        embed=build_resolved_order_embed(
                            synced_order,
                            approved=True,
                            actor_label="PRETIX_CONTROL",
                        ),
                        disabled=True,
                    )
                except Exception:
                    logger.exception("Failed updating Discord card for %s", payload.code)
            return {
                "status": "synced" if updated else "unchanged",
                "order_code": payload.code,
            }

        if payload.action == "pretix.event.order.canceled":
            if not payload.code:
                raise HTTPException(status_code=400, detail="Missing order code")
            async with db.lock:
                updated = db.sync_order_status_from_pretix(
                    order_code=payload.code,
                    new_status="CANCELED",
                    resolved_by="PRETIX_CONTROL",
                )
                synced_order = db.get_order(payload.code) if updated else None
            bot = getattr(request.app.state, "bot", None)
            if synced_order is not None and bot is not None:
                try:
                    await bot.update_pending_order_message(
                        synced_order.order_code,
                        embed=build_resolved_order_embed(
                            synced_order,
                            approved=False,
                            actor_label="PRETIX_CONTROL",
                        ),
                        disabled=True,
                    )
                except Exception:
                    logger.exception("Failed updating Discord card for %s", payload.code)
            return {
                "status": "synced" if updated else "unchanged",
                "order_code": payload.code,
            }

        return {"status": "ignored", "action": payload.action}

    return application


app = create_app()
