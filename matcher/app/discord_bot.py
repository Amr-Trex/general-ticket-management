"""Discord admin bot with guild slash commands and persistent DynamicItem buttons."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from app.config import Settings
from app.database import BankEmailRecord, ConflictError, Database, OrderRecord
from app.pretix_client import PretixAPIError

if TYPE_CHECKING:
    from app.matching import MatchingEngine

logger = logging.getLogger(__name__)


def is_authorized(interaction: discord.Interaction, settings: Settings) -> bool:
    """Return True if the user holds the admin role or is in DISCORD_ADMIN_USER_IDS."""
    if interaction.user.id in settings.admin_user_ids_set:
        return True
    if settings.DISCORD_ADMIN_ROLE_ID and isinstance(interaction.user, discord.Member):
        return any(
            role.id == settings.DISCORD_ADMIN_ROLE_ID
            for role in interaction.user.roles
        )
    return False


async def _ensure_authorized(
    interaction: discord.Interaction,
    settings: Settings,
) -> bool:
    if is_authorized(interaction, settings):
        return True
    await interaction.response.send_message("Unauthorized", ephemeral=True)
    return False


def _format_pkr(amount: float) -> str:
    return f"PKR {amount:,.2f}"


def _safe_text(value: str | None, fallback: str = "N/A", max_len: int = 200) -> str:
    cleaned = (value or "").strip().replace("`", "'")
    if not cleaned:
        return fallback
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def build_pending_order_embed(order: OrderRecord) -> discord.Embed:
    """Build the amber Discord embed for an unmatched pending order."""
    embed = discord.Embed(
        title=f"⏳ Pending Payment Verification — {order.order_code}",
        color=discord.Color.from_rgb(245, 158, 11),
    )
    embed.add_field(
        name="Student",
        value=f"{_safe_text(order.student_name)}\n`{_safe_text(order.student_email)}`",
        inline=True,
    )
    embed.add_field(
        name="Expected Amount",
        value=_format_pkr(order.expected_amount),
        inline=True,
    )
    embed.add_field(
        name="Submitted TID / Ref",
        value=f"`{_safe_text(order.submitted_ref_id, 'None')}`",
        inline=True,
    )
    embed.add_field(
        name="Submitted Sender Name",
        value=f"`{_safe_text(order.submitted_sender_name, 'None')}`",
        inline=True,
    )
    embed.add_field(
        name="Created (UTC)",
        value=f"`{order.created_at}`",
        inline=True,
    )
    embed.set_footer(text=f"Order Code: {order.order_code}")
    return embed


def build_resolved_order_embed(
    order: OrderRecord,
    *,
    approved: bool,
    actor_label: str,
) -> discord.Embed:
    """Build a green (approved) or red (canceled) order embed."""
    if approved:
        embed = discord.Embed(
            title=f"✅ Order {order.order_code} Approved",
            color=discord.Color.green(),
        )
        status_text = f"Approved by {actor_label}"
    else:
        embed = discord.Embed(
            title=f"❌ Order {order.order_code} Canceled",
            color=discord.Color.red(),
        )
        status_text = f"Canceled by {actor_label}"

    embed.add_field(
        name="Student",
        value=f"{_safe_text(order.student_name)}\n`{_safe_text(order.student_email)}`",
        inline=True,
    )
    embed.add_field(
        name="Amount",
        value=_format_pkr(order.expected_amount),
        inline=True,
    )
    embed.add_field(
        name="Submitted TID / Sender",
        value=(
            f"`{_safe_text(order.submitted_ref_id, 'None')}` / "
            f"`{_safe_text(order.submitted_sender_name, 'None')}`"
        ),
        inline=False,
    )
    embed.add_field(name="Resolution", value=status_text, inline=False)
    embed.set_footer(text=f"Order Code: {order.order_code} • {order.status}")
    return embed


def build_auto_verified_embed(
    order: OrderRecord,
    email: BankEmailRecord,
    match_reason: str,
) -> discord.Embed:
    """Build the green Discord embed posted to #auto-verified."""
    embed = discord.Embed(
        title=f"✅ Auto-Verified Order — {order.order_code}",
        color=discord.Color.green(),
    )
    embed.add_field(
        name="Student",
        value=f"{_safe_text(order.student_name)}\n`{_safe_text(order.student_email)}`",
        inline=True,
    )
    embed.add_field(
        name="Amount",
        value=_format_pkr(order.expected_amount),
        inline=True,
    )
    embed.add_field(
        name="Match Method",
        value=f"`{match_reason}`",
        inline=True,
    )
    embed.add_field(
        name="Bank Email",
        value=(
            f"Email `#{email.id}` • Amount `{_format_pkr(email.amount)}`\n"
            f"Ref: `{_safe_text(email.ref_id, 'None')}`\n"
            f"Sender: `{_safe_text(email.sender_name, 'Unknown')}`"
        ),
        inline=False,
    )
    embed.set_footer(text=f"Order Code: {order.order_code}")
    return embed


def build_bank_email_embed(email: BankEmailRecord) -> discord.Embed:
    """Build the blue Discord embed posted to #bank-emails."""
    embed = discord.Embed(
        title=f"🏦 Unmatched Bank Credit — Email #{email.id}",
        color=discord.Color.blue(),
    )
    embed.add_field(
        name="Amount",
        value=_format_pkr(email.amount),
        inline=True,
    )
    embed.add_field(
        name="Sender Name",
        value=f"`{_safe_text(email.sender_name, 'Unknown')}`",
        inline=True,
    )
    embed.add_field(
        name="Ref ID / TID",
        value=f"`{_safe_text(email.ref_id, 'None')}`",
        inline=True,
    )
    embed.add_field(
        name="From Address",
        value=f"`{_safe_text(email.sender_address)}`",
        inline=True,
    )
    embed.add_field(
        name="Received (UTC)",
        value=f"`{email.received_at}`",
        inline=True,
    )
    if email.raw_snippet:
        safe_snippet = email.raw_snippet[:350].replace("```", "'''")
        embed.add_field(
            name="Snippet",
            value=f"```{safe_snippet}```",
            inline=False,
        )
    embed.set_footer(text=f"Email ID: #{email.id}")
    return embed


class ApproveOrderButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"order:approve:(?P<order_code>[A-Za-z0-9_-]+)",
):
    """Persistent Approve button on pending order embeds."""

    def __init__(self, order_code: str) -> None:
        super().__init__(
            discord.ui.Button(
                label="✅ Approve & Send QR",
                style=discord.ButtonStyle.success,
                custom_id=f"order:approve:{order_code}",
            )
        )
        self.order_code = order_code

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> ApproveOrderButton:
        return cls(match.group("order_code"))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: TicketBot = interaction.client  # type: ignore[assignment]
        if not await _ensure_authorized(interaction, bot.settings):
            return

        await interaction.response.defer(ephemeral=True)
        try:
            updated_order, _ = await bot.matcher.manual_approve_order(
                order_code=self.order_code,
                admin_username=interaction.user.name,
            )
        except ConflictError as exc:
            existing = bot.db.get_order(self.order_code)
            if existing and existing.status != "PENDING" and interaction.message:
                is_paid = existing.status in {"AUTO_PAID", "MANUAL_PAID"}
                resolved_embed = build_resolved_order_embed(
                    existing,
                    approved=is_paid,
                    actor_label=existing.resolved_by or "system",
                )
                await interaction.message.edit(
                    embed=resolved_embed,
                    view=PendingOrderView(self.order_code, disabled=True),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        except (LookupError, PretixAPIError) as exc:
            await interaction.followup.send(
                f"Failed to approve `{self.order_code}`: {exc}",
                ephemeral=True,
            )
            return

        if interaction.message:
            resolved_embed = build_resolved_order_embed(
                updated_order,
                approved=True,
                actor_label=f"@{interaction.user.name}",
            )
            await interaction.message.edit(
                embed=resolved_embed,
                view=PendingOrderView(self.order_code, disabled=True),
                allowed_mentions=discord.AllowedMentions.none(),
            )

        await interaction.followup.send(
            f"✅ Order `{self.order_code}` approved in Pretix and QR ticket email sent.",
            ephemeral=True,
        )


class CancelOrderButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"order:cancel:(?P<order_code>[A-Za-z0-9_-]+)",
):
    """Persistent Cancel button that prompts for ephemeral confirmation."""

    def __init__(self, order_code: str) -> None:
        super().__init__(
            discord.ui.Button(
                label="❌ Cancel Order",
                style=discord.ButtonStyle.danger,
                custom_id=f"order:cancel:{order_code}",
            )
        )
        self.order_code = order_code

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> CancelOrderButton:
        return cls(match.group("order_code"))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: TicketBot = interaction.client  # type: ignore[assignment]
        if not await _ensure_authorized(interaction, bot.settings):
            return

        existing = bot.db.get_order(self.order_code)
        if existing is None:
            await interaction.response.send_message(
                f"Order `{self.order_code}` was not found.",
                ephemeral=True,
            )
            return
        if existing.status != "PENDING":
            if interaction.message:
                is_paid = existing.status in {"AUTO_PAID", "MANUAL_PAID"}
                await interaction.message.edit(
                    embed=build_resolved_order_embed(
                        existing,
                        approved=is_paid,
                        actor_label=existing.resolved_by or "system",
                    ),
                    view=PendingOrderView(self.order_code, disabled=True),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            await interaction.response.send_message(
                f"Order `{self.order_code}` is already `{existing.status}`.",
                ephemeral=True,
            )
            return

        if interaction.message and interaction.channel_id:
            bot.pending_cancel_targets[self.order_code] = (
                interaction.channel_id,
                interaction.message.id,
            )

        await interaction.response.send_message(
            f"⚠️ Are you sure you want to cancel order `{self.order_code}` "
            f"({existing.student_name} — {_format_pkr(existing.expected_amount)})?",
            view=ConfirmCancelView(self.order_code),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class ConfirmCancelButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"order:confirm_cancel:(?P<order_code>[A-Za-z0-9_-]+)",
):
    """Ephemeral Confirm Cancel button preventing accidental order cancellation."""

    def __init__(self, order_code: str) -> None:
        super().__init__(
            discord.ui.Button(
                label="Confirm Cancel",
                style=discord.ButtonStyle.danger,
                custom_id=f"order:confirm_cancel:{order_code}",
            )
        )
        self.order_code = order_code

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> ConfirmCancelButton:
        return cls(match.group("order_code"))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: TicketBot = interaction.client  # type: ignore[assignment]
        if not await _ensure_authorized(interaction, bot.settings):
            return

        await interaction.response.defer(ephemeral=True)
        try:
            canceled_order = await bot.matcher.manual_cancel_order(
                order_code=self.order_code,
                admin_username=interaction.user.name,
            )
        except (ConflictError, LookupError, PretixAPIError) as exc:
            await interaction.edit_original_response(
                content=f"Unable to cancel `{self.order_code}`: {exc}",
                view=None,
            )
            return

        resolved_embed = build_resolved_order_embed(
            canceled_order,
            approved=False,
            actor_label=f"@{interaction.user.name}",
        )
        await bot.update_pending_order_message(
            self.order_code,
            embed=resolved_embed,
            disabled=True,
        )
        await interaction.edit_original_response(
            content=f"❌ Order `{self.order_code}` has been canceled in Pretix.",
            view=None,
        )


class PendingOrderView(discord.ui.View):
    """Persistent action row attached to pending order embeds."""

    def __init__(self, order_code: str, *, disabled: bool = False) -> None:
        super().__init__(timeout=None)
        approve_btn = ApproveOrderButton(order_code)
        cancel_btn = CancelOrderButton(order_code)
        approve_btn.item.disabled = disabled
        cancel_btn.item.disabled = disabled
        self.add_item(approve_btn)
        self.add_item(cancel_btn)


class ConfirmCancelView(discord.ui.View):
    """Ephemeral confirmation view holding the Confirm Cancel button."""

    def __init__(self, order_code: str) -> None:
        super().__init__(timeout=180)
        self.add_item(ConfirmCancelButton(order_code))


class TicketBot(commands.Bot):
    """Discord bot providing mobile admin controls and notifications."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
    ) -> None:
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.settings = settings
        self.db = db
        self.matcher: MatchingEngine
        self.pending_cancel_targets: dict[str, tuple[int, int]] = {}
        self._register_commands()

    def attach_matcher(self, matcher: MatchingEngine) -> None:
        self.matcher = matcher

    async def setup_hook(self) -> None:
        self.add_dynamic_items(
            ApproveOrderButton,
            CancelOrderButton,
            ConfirmCancelButton,
        )
        guild = discord.Object(id=self.settings.DISCORD_GUILD_ID)
        self.tree.copy_global_to(guild=guild)
        synced = await self.tree.sync(guild=guild)
        logger.info(
            "Synced %d guild slash commands to guild_id=%s",
            len(synced),
            self.settings.DISCORD_GUILD_ID,
        )

    async def on_ready(self) -> None:
        logger.info("Discord bot logged in as %s (%s)", self.user, getattr(self.user, "id", "?"))

    async def _resolve_channel(self, channel_id: int) -> discord.abc.Messageable | None:
        if channel_id <= 0:
            return None
        if not self.is_ready():
            try:
                await asyncio.wait_for(self.wait_until_ready(), timeout=15.0)
            except asyncio.TimeoutError:
                logger.warning("Discord bot not ready after 15s when resolving channel %s", channel_id)
                return None

        channel = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except discord.DiscordException as exc:
                logger.warning("Failed to fetch Discord channel %s: %s", channel_id, exc)
                return None

        if isinstance(channel, discord.abc.Messageable):
            return channel
        logger.warning("Channel %s is not messageable", channel_id)
        return None

    async def notify_auto_verified(
        self,
        order: OrderRecord,
        email: BankEmailRecord,
        match_reason: str,
    ) -> None:
        if order.order_code in self.pending_cancel_targets:
            resolved_embed = build_resolved_order_embed(
                order,
                approved=True,
                actor_label=match_reason,
            )
            await self.update_pending_order_message(
                order.order_code,
                embed=resolved_embed,
                disabled=True,
            )

        channel = await self._resolve_channel(self.settings.verified_channel_id)
        if channel is None:
            return
        await channel.send(
            embed=build_auto_verified_embed(order, email, match_reason),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def notify_pending_order(self, order: OrderRecord) -> None:
        channel = await self._resolve_channel(self.settings.DISCORD_PENDING_CHANNEL_ID)
        if channel is None:
            return
        msg = await channel.send(
            embed=build_pending_order_embed(order),
            view=PendingOrderView(order.order_code),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.pending_cancel_targets[order.order_code] = (msg.channel.id, msg.id)

    async def notify_unmatched_bank_email(self, email: BankEmailRecord) -> None:
        channel = await self._resolve_channel(self.settings.bank_emails_channel_id)
        if channel is None:
            return
        await channel.send(
            embed=build_bank_email_embed(email),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def update_pending_order_message(
        self,
        order_code: str,
        *,
        embed: discord.Embed,
        disabled: bool = True,
    ) -> None:
        """Find and update the original #pending-orders card for an order."""
        target = self.pending_cancel_targets.pop(order_code, None)
        if target is not None:
            channel_id, message_id = target
            channel = await self._resolve_channel(channel_id)
            if channel is not None:
                try:
                    msg = await channel.fetch_message(message_id)
                    await msg.edit(
                        embed=embed,
                        view=PendingOrderView(order_code, disabled=disabled),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return
                except discord.DiscordException as exc:
                    logger.warning("Could not edit cached message %s: %s", message_id, exc)

        # Fallback scan of recent pending channel messages (e.g., after bot restart)
        pending_channel = await self._resolve_channel(self.settings.DISCORD_PENDING_CHANNEL_ID)
        if pending_channel is None:
            return
        expected_ids = {f"order:approve:{order_code}", f"order:cancel:{order_code}"}
        try:
            async for msg in pending_channel.history(limit=40):
                if self.user and msg.author.id != self.user.id:
                    continue
                for row in msg.components:
                    for child in getattr(row, "children", []):
                        if getattr(child, "custom_id", None) in expected_ids:
                            await msg.edit(
                                embed=embed,
                                view=PendingOrderView(order_code, disabled=disabled),
                                allowed_mentions=discord.AllowedMentions.none(),
                            )
                            return
        except discord.DiscordException as exc:
            logger.warning("Fallback scan for order %s failed: %s", order_code, exc)

    def _register_commands(self) -> None:
        @self.tree.command(
            name="stats",
            description="Show ticketing payment verification counts and PKR totals",
        )
        async def stats_cmd(interaction: discord.Interaction) -> None:
            if not await _ensure_authorized(interaction, self.settings):
                return
            summary = self.db.get_stats()
            embed = discord.Embed(
                title="📊 Ticketing & Payment Verification Stats",
                color=discord.Color.blurple(),
            )
            embed.add_field(name="Auto-Paid", value=str(summary.auto_paid), inline=True)
            embed.add_field(name="Manual-Paid", value=str(summary.manual_paid), inline=True)
            embed.add_field(name="Pending", value=str(summary.pending), inline=True)
            embed.add_field(name="Canceled", value=str(summary.canceled), inline=True)
            embed.add_field(
                name="Unclaimed Bank Emails",
                value=str(summary.unclaimed_emails),
                inline=True,
            )
            embed.add_field(
                name="Total Collected",
                value=_format_pkr(summary.total_pkr_collected),
                inline=True,
            )
            await interaction.response.send_message(
                embed=embed,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        @self.tree.command(
            name="pending",
            description="List up to 10 pending orders awaiting verification",
        )
        async def pending_cmd(interaction: discord.Interaction) -> None:
            if not await _ensure_authorized(interaction, self.settings):
                return
            orders = self.db.list_pending_orders(limit=10)
            if not orders:
                await interaction.response.send_message(
                    "🎉 No pending orders right now.",
                    ephemeral=True,
                )
                return

            lines = [
                (
                    f"• `{o.order_code}` | {_safe_text(o.student_name)} | "
                    f"**{_format_pkr(o.expected_amount)}** | "
                    f"TID: `{_safe_text(o.submitted_ref_id, 'None')}` | "
                    f"Sender: `{_safe_text(o.submitted_sender_name, 'None')}`"
                )
                for o in orders
            ]
            embed = discord.Embed(
                title=f"⏳ Pending Orders (showing {len(orders)})",
                description="\n".join(lines)[:4000],
                color=discord.Color.from_rgb(245, 158, 11),
            )
            await interaction.response.send_message(
                embed=embed,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        @self.tree.command(
            name="unclaimed",
            description="List up to 10 unclaimed incoming bank credit emails",
        )
        async def unclaimed_cmd(interaction: discord.Interaction) -> None:
            if not await _ensure_authorized(interaction, self.settings):
                return
            emails = self.db.list_unclaimed_emails(limit=10)
            if not emails:
                await interaction.response.send_message(
                    "All recorded bank credit emails are currently claimed.",
                    ephemeral=True,
                )
                return

            lines = [
                (
                    f"• `#{e.id}` | **{_format_pkr(e.amount)}** | "
                    f"Sender: `{_safe_text(e.sender_name, 'Unknown')}` | "
                    f"Ref: `{_safe_text(e.ref_id, 'None')}` | "
                    f"`{e.received_at}`"
                )
                for e in emails
            ]
            embed = discord.Embed(
                title=f"🏦 Unclaimed Bank Emails (showing {len(emails)})",
                description="\n".join(lines)[:4000],
                color=discord.Color.blue(),
            )
            await interaction.response.send_message(
                embed=embed,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        @self.tree.command(
            name="lookup",
            description="Search orders by order code, email, student name, or TID",
        )
        @app_commands.describe(query="Order code, email, student name, or TID")
        async def lookup_cmd(interaction: discord.Interaction, query: str) -> None:
            if not await _ensure_authorized(interaction, self.settings):
                return
            results = self.db.lookup_orders(query, limit=10)
            if not results:
                await interaction.response.send_message(
                    f"No orders matched `{query}`.",
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            lines = [
                (
                    f"• `{o.order_code}` [**{o.status}**] | {_safe_text(o.student_name)} "
                    f"(`{_safe_text(o.student_email)}`) | {_format_pkr(o.expected_amount)} | "
                    f"TID: `{_safe_text(o.submitted_ref_id, 'None')}` | "
                    f"By: `{_safe_text(o.resolved_by, '-')}`"
                )
                for o in results
            ]
            embed = discord.Embed(
                title=f"🔍 Lookup Results for '{query[:40]}'",
                description="\n".join(lines)[:4000],
                color=discord.Color.blurple(),
            )
            await interaction.response.send_message(
                embed=embed,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        @self.tree.command(
            name="approve",
            description="Manually approve a pending order and optionally claim a bank email ID",
        )
        @app_commands.describe(
            order_code="Pretix order code (e.g. ABCDE)",
            email_id="Optional unclaimed bank email ID (#id) to link and claim",
        )
        async def approve_cmd(
            interaction: discord.Interaction,
            order_code: str,
            email_id: Optional[int] = None,
        ) -> None:
            if not await _ensure_authorized(interaction, self.settings):
                return

            normalized_code = order_code.strip().upper()
            await interaction.response.defer(ephemeral=True)
            try:
                updated_order, claimed_email = await self.matcher.manual_approve_order(
                    order_code=normalized_code,
                    admin_username=interaction.user.name,
                    email_id=email_id,
                )
            except (ConflictError, LookupError, PretixAPIError) as exc:
                await interaction.followup.send(
                    f"Unable to approve `{normalized_code}`: {exc}",
                    ephemeral=True,
                )
                return

            resolved_embed = build_resolved_order_embed(
                updated_order,
                approved=True,
                actor_label=f"@{interaction.user.name}",
            )
            await self.update_pending_order_message(
                normalized_code,
                embed=resolved_embed,
                disabled=True,
            )

            email_note = f" and linked bank email `#{claimed_email.id}`" if claimed_email else ""
            await interaction.followup.send(
                f"✅ Approved order `{normalized_code}` in Pretix{email_note}.",
                ephemeral=True,
            )
