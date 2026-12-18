import asyncio
import logging
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from cogs.tasks.bounty_alerts import SUBSCRIPTION_JOB as BOUNTY_SUBSCRIPTION_JOB
from cogs.tasks.bounty_alerts import SUBSCRIPTION_TARGET as BOUNTY_SUBSCRIPTION_TARGET
from cogs.tasks.bounty_alerts import THREAD_KEY as BOUNTY_THREAD_KEY
from cogs.tasks.bounty_alerts import bounty_units
from cogs.tasks.loot_alerts import SUBSCRIPTION_JOB as LOOT_SUBSCRIPTION_JOB
from cogs.tasks.loot_alerts import SUBSCRIPTION_TARGET as LOOT_SUBSCRIPTION_TARGET
from cogs.tasks.loot_deals import DEAL_LIMITS, format_limit
from cogs.tasks.loot_deals import SUBSCRIPTION_JOB as DEALS_SUBSCRIPTION_JOB
from cogs.tasks.loot_deals import SUBSCRIPTION_TARGET as DEALS_SUBSCRIPTION_TARGET
from cogs.tasks.buff_monitor import REGEN_SUBSCRIPTION_JOB, REGEN_SUBSCRIPTION_TARGET, REGEN_WARNING_LEAD_MINUTES
from cogs.tasks.pill_summary_notice import SUBSCRIPTION_JOB as PILL_SUBSCRIPTION_JOB
from cogs.tasks.pill_summary_notice import SUBSCRIPTION_TARGET as PILL_SUBSCRIPTION_TARGET
from cogs.tasks.military_unit_contract_monitor import (
    SUBSCRIPTION_JOB,
    SUBSCRIPTION_TARGET,
    contract_ping_role_id,
    contract_units,
)
from config import config
from utils.api import warera
from utils.common import get_mu_destination
from utils.db import (
    add_job_subscription,
    find_api_id_by_discord_id,
    get_user_job_subscriptions,
    init_db,
    remove_job_subscription,
)
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)


class Subscriptions(commands.Cog):
    """`/subscribe` and `/unsubscribe` for the jobs that ping or DM members: contracts, loot, loot deals, regen, pill summary and bounty."""

    subscribe = app_commands.Group(
        name="subscribe", description="Get pinged by a bot job.", guild_only=True
    )
    unsubscribe = app_commands.Group(
        name="unsubscribe", description="Stop getting pinged by a bot job.", guild_only=True
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # creates the job_subscriptions table
        try:
            init_db()
        except Exception:
            pass

    async def _destination_text(self, guild: discord.Guild, mu_id: str, tr: Translator) -> str:
        unit = contract_units().get(mu_id)
        destination = await get_mu_destination(guild, unit, "contractsId") if unit and guild else None
        return destination.mention if destination else tr("subscriptions.unit_channel")

    async def _remove_subscriptions(self, discord_id: int | str, job: str | None = None) -> list[dict]:
        """Remove a member's job subscriptions (of every job when `job` is None) and return the removed ones.

        Raises:
            Exception: A database error. Subscriptions removed before it stay removed.
        """
        subscriptions = await asyncio.to_thread(get_user_job_subscriptions, discord_id, job)
        for subscription in subscriptions:
            await asyncio.to_thread(remove_job_subscription, subscription["job"], subscription["target_id"], discord_id)
        return subscriptions

    @commands.Cog.listener()
    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent):
        """Drop every job subscription of a member who left the server the pings are posted in."""
        if payload.guild_id != config["guild"]:
            return
        try:
            removed = await self._remove_subscriptions(payload.user.id)
        except Exception:
            logger.exception("Could not drop the job subscriptions of %s, who left the server", payload.user.id)
            return
        if removed:
            logger.info("Dropped %d job subscription(s) of %s, who left the server", len(removed), payload.user.id)

    # ------------------------------------------------------------------ /subscribe contracts

    @subscribe.command(name="contracts", description="Get pinged when your military unit wins a mercenary contract.")
    async def subscribe_contracts(self, interaction: discord.Interaction):
        """Subscribe the caller to the contract pings of whichever configured MU they are in.

        Nothing is saved when the caller's MU tags its role for contracts (``contractsPingRole``);
        the caller is told the role is pinged instead.
        """
        await interaction.response.defer(ephemeral=True)
        tr = await get_translator(interaction.guild_id)

        # only the WarEra player linked to the caller's Discord account (see the unidentified_members job)
        try:
            api_id = await asyncio.to_thread(find_api_id_by_discord_id, interaction.user.id)
        except Exception:
            logger.exception("Could not read the WarEra player linked to %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        if not api_id:
            await interaction.followup.send(tr("subscriptions.not_linked"), ephemeral=True)
            return

        user = await warera.users.get(api_id)
        if not user:
            await interaction.followup.send(tr("subscriptions.player_not_found"), ephemeral=True)
            return

        # only members of an MU that gets contract posts may subscribe; the MU itself is not stored
        mu_id = str(user.get("mu") or "")
        units = contract_units()
        if mu_id not in units:
            await interaction.followup.send(tr("subscriptions.not_in_unit"), ephemeral=True)
            return

        # an MU set to tag its role for contracts (contractsPingRole) needs no subscription, so none is saved
        role_id = contract_ping_role_id(units[mu_id])
        if role_id:
            military_unit = await warera.mus.get(mu_id)
            mu_name = discord.utils.escape_markdown(str((military_unit or {}).get("name") or mu_id))
            channel = await self._destination_text(interaction.guild, mu_id, tr)
            await interaction.followup.send(
                tr("subscriptions.role_pinged", mu=mu_name, role=f"<@&{role_id}>", channel=channel),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        try:
            created = await asyncio.to_thread(
                add_job_subscription,
                SUBSCRIPTION_JOB,
                SUBSCRIPTION_TARGET,
                interaction.user.id,
                str(api_id),
                datetime.now(timezone.utc).isoformat(),
            )
        except Exception:
            logger.exception("Could not save the contract subscription of %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return

        military_unit = await warera.mus.get(mu_id)
        mu_name = discord.utils.escape_markdown(str((military_unit or {}).get("name") or mu_id))
        if not created:
            await interaction.followup.send(tr("subscriptions.already_subscribed", mu=mu_name), ephemeral=True)
            return
        channel = await self._destination_text(interaction.guild, mu_id, tr)
        await interaction.followup.send(tr("subscriptions.subscribed", mu=mu_name, channel=channel), ephemeral=True)

    # ------------------------------------------------------------------ /unsubscribe contracts

    @unsubscribe.command(name="contracts", description="Stop getting pinged when your military unit wins a mercenary contract.")
    async def unsubscribe_contracts(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        tr = await get_translator(interaction.guild_id)

        try:
            removed = await self._remove_subscriptions(interaction.user.id, SUBSCRIPTION_JOB)
        except Exception:
            logger.exception("Could not remove the contract subscription of %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        if not removed:
            await interaction.followup.send(tr("subscriptions.not_subscribed"), ephemeral=True)
            return
        await interaction.followup.send(tr("subscriptions.unsubscribed"), ephemeral=True)

    # ------------------------------------------------------------------ /subscribe loot

    @subscribe.command(name="loot", description="Get a DM about your loot in the last minutes of each round of a battle you hit.")
    async def subscribe_loot(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        tr = await get_translator(interaction.guild_id)

        # only the WarEra player linked to the caller's Discord account (see the unidentified_members job)
        try:
            api_id = await asyncio.to_thread(find_api_id_by_discord_id, interaction.user.id)
        except Exception:
            logger.exception("Could not read the WarEra player linked to %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        if not api_id:
            await interaction.followup.send(tr("subscriptions.not_linked"), ephemeral=True)
            return

        if not await warera.users.get(api_id):
            await interaction.followup.send(tr("subscriptions.player_not_found"), ephemeral=True)
            return

        # any player may subscribe; the build, bars and debuff are checked when a round is ending
        try:
            created = await asyncio.to_thread(
                add_job_subscription,
                LOOT_SUBSCRIPTION_JOB,
                LOOT_SUBSCRIPTION_TARGET,
                interaction.user.id,
                str(api_id),
                datetime.now(timezone.utc).isoformat(),
            )
        except Exception:
            logger.exception("Could not save the loot alert subscription of %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        key = "subscriptions.loot_subscribed" if created else "subscriptions.loot_already_subscribed"
        await interaction.followup.send(tr(key), ephemeral=True)

    # ------------------------------------------------------------------ /unsubscribe loot

    @unsubscribe.command(name="loot", description="Stop getting DMs about your loot when a round is ending.")
    async def unsubscribe_loot(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        tr = await get_translator(interaction.guild_id)

        try:
            removed = await self._remove_subscriptions(interaction.user.id, LOOT_SUBSCRIPTION_JOB)
        except Exception:
            logger.exception("Could not remove the loot alert subscription of %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        key = "subscriptions.loot_unsubscribed" if removed else "subscriptions.loot_not_subscribed"
        await interaction.followup.send(tr(key), ephemeral=True)

    # ------------------------------------------------------------------ /subscribe loot_deals

    @subscribe.command(name="loot_deals", description="Get a DM when a battle's loot pool has a red item under 3M damage or a gold one under 1M.")
    async def subscribe_loot_deals(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        tr = await get_translator(interaction.guild_id)

        # only the WarEra player linked to the caller's Discord account (see the unidentified_members job)
        try:
            api_id = await asyncio.to_thread(find_api_id_by_discord_id, interaction.user.id)
        except Exception:
            logger.exception("Could not read the WarEra player linked to %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        if not api_id:
            await interaction.followup.send(tr("subscriptions.not_linked"), ephemeral=True)
            return

        if not await warera.users.get(api_id):
            await interaction.followup.send(tr("subscriptions.player_not_found"), ephemeral=True)
            return

        # any linked player may subscribe; the build, bars and debuff are checked before each DM
        try:
            created = await asyncio.to_thread(
                add_job_subscription,
                DEALS_SUBSCRIPTION_JOB,
                DEALS_SUBSCRIPTION_TARGET,
                interaction.user.id,
                str(api_id),
                datetime.now(timezone.utc).isoformat(),
            )
        except Exception:
            logger.exception("Could not save the loot deal subscription of %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        if created:
            text = tr(
                "subscriptions.loot_deals_subscribed",
                red=format_limit(DEAL_LIMITS["mythic"]), gold=format_limit(DEAL_LIMITS["legendary"]),
            )
        else:
            text = tr("subscriptions.loot_deals_already_subscribed")
        await interaction.followup.send(text, ephemeral=True)

    # ------------------------------------------------------------------ /unsubscribe loot_deals

    @unsubscribe.command(name="loot_deals", description="Stop getting DMs about cheap red and gold items in battle loot pools.")
    async def unsubscribe_loot_deals(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        tr = await get_translator(interaction.guild_id)

        try:
            removed = await self._remove_subscriptions(interaction.user.id, DEALS_SUBSCRIPTION_JOB)
        except Exception:
            logger.exception("Could not remove the loot deal subscription of %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        key = "subscriptions.loot_deals_unsubscribed" if removed else "subscriptions.loot_deals_not_subscribed"
        await interaction.followup.send(tr(key), ephemeral=True)

    # ------------------------------------------------------------------ /subscribe regen

    @subscribe.command(name="regen", description="Get a DM before the hourly regen when it would push your bars over their max.")
    async def subscribe_regen(self, interaction: discord.Interaction):
        """Subscribe the caller's linked WarEra player to the regen_overflow DMs (cogs/tasks/buff_monitor.py)."""
        await interaction.response.defer(ephemeral=True)
        tr = await get_translator(interaction.guild_id)

        # only the WarEra player linked to the caller's Discord account (see the unidentified_members job)
        try:
            api_id = await asyncio.to_thread(find_api_id_by_discord_id, interaction.user.id)
        except Exception:
            logger.exception("Could not read the WarEra player linked to %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        if not api_id:
            await interaction.followup.send(tr("subscriptions.not_linked"), ephemeral=True)
            return

        if not await warera.users.get(api_id):
            await interaction.followup.send(tr("subscriptions.player_not_found"), ephemeral=True)
            return

        # any linked player may subscribe; the build is checked at each run, and only fight builds get DMs
        try:
            created = await asyncio.to_thread(
                add_job_subscription,
                REGEN_SUBSCRIPTION_JOB,
                REGEN_SUBSCRIPTION_TARGET,
                interaction.user.id,
                str(api_id),
                datetime.now(timezone.utc).isoformat(),
            )
        except Exception:
            logger.exception("Could not save the regen overflow subscription of %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        if created:
            text = tr.plural("subscriptions.regen_subscribed", REGEN_WARNING_LEAD_MINUTES)
        else:
            text = tr("subscriptions.regen_already_subscribed")
        await interaction.followup.send(text, ephemeral=True)

    # ------------------------------------------------------------------ /unsubscribe regen

    @unsubscribe.command(name="regen", description="Stop getting DMs before the hourly regen about your full bars.")
    async def unsubscribe_regen(self, interaction: discord.Interaction):
        """Remove the caller's regen_overflow subscription."""
        await interaction.response.defer(ephemeral=True)
        tr = await get_translator(interaction.guild_id)

        try:
            removed = await self._remove_subscriptions(interaction.user.id, REGEN_SUBSCRIPTION_JOB)
        except Exception:
            logger.exception("Could not remove the regen overflow subscription of %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        key = "subscriptions.regen_unsubscribed" if removed else "subscriptions.regen_not_subscribed"
        await interaction.followup.send(tr(key), ephemeral=True)

    # ------------------------------------------------------------------ /subscribe pill_summary

    @subscribe.command(name="pill_summary", description="Get a DM when your Pill buff ends, reminding you to run /pill_summary.")
    async def subscribe_pill_summary(self, interaction: discord.Interaction):
        """Subscribe the caller's linked WarEra player to the pill_summary_notice DMs (cogs/tasks/pill_summary_notice.py)."""
        await interaction.response.defer(ephemeral=True)
        tr = await get_translator(interaction.guild_id)

        # only the WarEra player linked to the caller's Discord account (see the unidentified_members job)
        try:
            api_id = await asyncio.to_thread(find_api_id_by_discord_id, interaction.user.id)
        except Exception:
            logger.exception("Could not read the WarEra player linked to %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        if not api_id:
            await interaction.followup.send(tr("subscriptions.not_linked"), ephemeral=True)
            return

        if not await warera.users.get(api_id):
            await interaction.followup.send(tr("subscriptions.player_not_found"), ephemeral=True)
            return

        # any linked player may subscribe; the build is checked at each run, and only fight builds get DMs
        try:
            created = await asyncio.to_thread(
                add_job_subscription,
                PILL_SUBSCRIPTION_JOB,
                PILL_SUBSCRIPTION_TARGET,
                interaction.user.id,
                str(api_id),
                datetime.now(timezone.utc).isoformat(),
            )
        except Exception:
            logger.exception("Could not save the pill summary subscription of %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        key = "subscriptions.pill_summary_subscribed" if created else "subscriptions.pill_summary_already_subscribed"
        await interaction.followup.send(tr(key), ephemeral=True)

    # ------------------------------------------------------------------ /unsubscribe pill_summary

    @unsubscribe.command(name="pill_summary", description="Stop getting a DM when your Pill buff ends.")
    async def unsubscribe_pill_summary(self, interaction: discord.Interaction):
        """Remove the caller's pill_summary_notice subscription."""
        await interaction.response.defer(ephemeral=True)
        tr = await get_translator(interaction.guild_id)

        try:
            removed = await self._remove_subscriptions(interaction.user.id, PILL_SUBSCRIPTION_JOB)
        except Exception:
            logger.exception("Could not remove the pill summary subscription of %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        key = "subscriptions.pill_summary_unsubscribed" if removed else "subscriptions.pill_summary_not_subscribed"
        await interaction.followup.send(tr(key), ephemeral=True)

    # ------------------------------------------------------------------ /subscribe bounty

    @subscribe.command(name="bounty", description="Get pinged in your military unit's bounty thread when Romania or its allies post a bounty.")
    async def subscribe_bounty(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        tr = await get_translator(interaction.guild_id)

        # only the WarEra player linked to the caller's Discord account (see the unidentified_members job)
        try:
            api_id = await asyncio.to_thread(find_api_id_by_discord_id, interaction.user.id)
        except Exception:
            logger.exception("Could not read the WarEra player linked to %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        if not api_id:
            await interaction.followup.send(tr("subscriptions.not_linked"), ephemeral=True)
            return

        user = await warera.users.get(api_id)
        if not user:
            await interaction.followup.send(tr("subscriptions.player_not_found"), ephemeral=True)
            return

        # only members of an MU with a bounty thread may subscribe; the MU itself is not stored
        mu_id = str(user.get("mu") or "")
        units = bounty_units()
        if mu_id not in units:
            await interaction.followup.send(tr("subscriptions.bounty_not_in_unit"), ephemeral=True)
            return

        try:
            created = await asyncio.to_thread(
                add_job_subscription,
                BOUNTY_SUBSCRIPTION_JOB,
                BOUNTY_SUBSCRIPTION_TARGET,
                interaction.user.id,
                str(api_id),
                datetime.now(timezone.utc).isoformat(),
            )
        except Exception:
            logger.exception("Could not save the bounty subscription of %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return

        military_unit = await warera.mus.get(mu_id)
        mu_name = discord.utils.escape_markdown(str((military_unit or {}).get("name") or mu_id))
        if not created:
            await interaction.followup.send(tr("subscriptions.bounty_already_subscribed", mu=mu_name), ephemeral=True)
            return
        destination = await get_mu_destination(interaction.guild, units[mu_id], BOUNTY_THREAD_KEY) if interaction.guild else None
        channel = destination.mention if destination else tr("subscriptions.bounty_unit_channel")
        await interaction.followup.send(tr("subscriptions.bounty_subscribed", mu=mu_name, channel=channel), ephemeral=True)

    # ------------------------------------------------------------------ /unsubscribe bounty

    @unsubscribe.command(name="bounty", description="Stop getting pinged for the bounties of Romania and its allies.")
    async def unsubscribe_bounty(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        tr = await get_translator(interaction.guild_id)

        try:
            removed = await self._remove_subscriptions(interaction.user.id, BOUNTY_SUBSCRIPTION_JOB)
        except Exception:
            logger.exception("Could not remove the bounty subscription of %s", interaction.user.id)
            await interaction.followup.send(tr("subscriptions.failed"), ephemeral=True)
            return
        key = "subscriptions.bounty_unsubscribed" if removed else "subscriptions.bounty_not_subscribed"
        await interaction.followup.send(tr(key), ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Subscriptions(bot))
