"""pill_summary_notice: DM a subscriber once when their Pill buff ends, pointing them to /pill_summary.

Members subscribe with `/subscribe pill_summary` (cogs/commands/subscriptions.py). Every tick
(config.json task_intervals.pill_summary_notice) the job reads the subscribers' players in one batch and,
for each fight build whose Pill debuff has begun (`pill_state`), sends one short DM per pill: when the buff
ended, the hits and battles of the buff, and a reminder to run /pill_summary in the server before the debuff
ends. The full report is never sent by DM (user decision, 2026-12-17).

No storage: the pills already announced are kept in memory, and each DM carries the pill time as a Discord
timestamp (`<t:EPOCH:f>`). After a restart, a pill not yet in memory is looked up in the last DMs the bot
sent the member, so it is never announced twice. Subscribers who left the server are unsubscribed.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

from cogs.commands.pill_dismantles import buff_window
from cogs.commands.pill_summary import fight_activity
from cogs.tasks.military_unit_daily_report import _pill_settings, pill_state
from config import config, task_interval
from utils.api import warera
from utils.computational import is_economy_build
from utils.db import get_job_subscribers, remove_job_subscription
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

# job name and target in the job_subscriptions table; a subscriber hears about their own pills
SUBSCRIPTION_JOB = "pill_summary"
SUBSCRIPTION_TARGET = "own_pill"
# DMs read back to find an earlier notice after a restart
HISTORY_LIMIT = 20
# announced pills are forgotten once their debuff is long over
FORGET_AFTER = timedelta(days=2)


def notice_marker(pilled_epoch: int) -> str:
    """The pill time as it appears in the notice; finding it in a DM means that pill was announced."""
    return f"<t:{pilled_epoch}:f>"


def notice_text(tr: Translator, server: str, window: tuple[datetime, datetime], debuff_end: datetime,
                activity: tuple[dict, int] | None) -> str:
    """The DM: when the buff ended, its hits and battles (when they could be read), and the /pill_summary reminder."""
    start, end = window
    values = {
        "end": int(end.timestamp()), "debuff_end": int(debuff_end.timestamp()), "server": server,
        "marker": notice_marker(int(start.timestamp())),
    }
    if activity is None:
        return tr("pill_summary.dm.plain", **values)
    totals, _ = activity
    return tr("pill_summary.dm.counts", hits=f"{totals['hits']:,}", battles=totals["battles"], **values)


class PillSummaryNoticeJob(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # (Discord id, pill epoch) -> pill time, for the pills already announced (or found in the DMs)
        self._announced: dict[tuple[str, int], datetime] = {}
        self.pill_summary_notice.start()

    def cog_unload(self):
        """Stop the loop."""
        self.pill_summary_notice.cancel()

    @tasks.loop(**task_interval("pill_summary_notice"))
    async def pill_summary_notice(self):
        """DM each subscriber whose Pill debuff began a notice to run /pill_summary, once per pill.

        A forced run (/run_job) re-raises errors so it isn't reported as finished; a scheduled run logs them,
        because an unhandled error would stop the loop until the next restart.
        """
        try:
            await self._run()
        except Exception:
            if asyncio.current_task() is not self.pill_summary_notice.get_task():
                raise
            logger.exception("The pill summary notice run failed")

    async def _run(self) -> None:
        """One run of the job (see `pill_summary_notice`)."""
        guild = self.bot.get_guild(config["guild"])
        if guild is None:
            return
        try:
            subscriptions = await asyncio.to_thread(get_job_subscribers, SUBSCRIPTION_JOB, SUBSCRIPTION_TARGET)
        except Exception:
            logger.exception("Could not read the pill summary subscribers")
            return
        # without subscribers the job makes no API request
        if not subscriptions:
            return
        subscriptions = await self._drop_departed(subscriptions, guild)
        api_ids = {str(s["discord_id"]): str(s["api_id"]) for s in subscriptions if s.get("api_id")}
        if not api_ids:
            return

        # one batched request (getUserById: lite has no skills since v0.28.1, and the build check needs them)
        users, game_config = await asyncio.gather(
            warera.users.get_full_many(list(set(api_ids.values()))), warera.game.get_config())
        if not game_config:
            return
        settings = _pill_settings(game_config)
        now = datetime.now(timezone.utc)
        self._announced = {key: at for key, at in self._announced.items() if now - at < FORGET_AFTER}
        translator: list[Translator] = []
        for discord_id, api_id in api_ids.items():
            user = users.get(api_id)
            # fight builds only, like every subscription job; a player who failed to load is checked next run
            if not user:
                continue
            # one subscriber's error must not stop the loop for everyone; they are checked again next run
            try:
                await self._check(guild, discord_id, api_id, user, settings, now, translator)
            except Exception:
                logger.exception("Pill summary notice failed for subscriber %s", discord_id)

    async def _check(self, guild: discord.Guild, discord_id: str, api_id: str, user: dict, settings: dict,
                     now: datetime, translator: list[Translator]) -> None:
        """DM one subscriber the notice when their Pill debuff has begun and this pill wasn't announced yet.

        `translator` holds the run's translator once one was needed (read at most once per run).
        """
        if is_economy_build(user) is not False:
            return
        pill = pill_state(user, now, settings)
        window = buff_window(pill, settings)
        if window is None:
            return
        key = (discord_id, int(window[0].timestamp()))
        if key in self._announced:
            return
        member = await self._member(guild, discord_id)
        if member is None:
            return
        if await self._already_sent(member, key[1]):
            self._announced[key] = window[0]
            return
        if not translator:
            translator.append(await get_translator())
        activity = await fight_activity(api_id, window)
        text = notice_text(translator[0], guild.name, window, pill["ready_at"], activity)
        if await self._send(member, text):
            self._announced[key] = window[0]

    @pill_summary_notice.before_loop
    async def before_pill_summary_notice(self):
        """Wait for the bot to be ready before the first run."""
        await self.bot.wait_until_ready()

    async def _drop_departed(self, subscriptions: list[dict], guild: discord.Guild) -> list[dict]:
        """The subscriptions of members still in the guild; the others are removed from the database.

        Membership is only judged once the guild's member list is fully cached (`guild.chunked`),
        so a member missing from a partial cache is neither skipped nor unsubscribed.
        """
        if not guild.chunked:
            return subscriptions
        staying = []
        for subscription in subscriptions:
            discord_id = str(subscription["discord_id"])
            if discord_id.isdigit() and guild.get_member(int(discord_id)) is None:
                try:
                    await asyncio.to_thread(remove_job_subscription, SUBSCRIPTION_JOB, SUBSCRIPTION_TARGET, discord_id)
                    logger.info("Dropped the pill summary subscription of %s, who left the server", discord_id)
                except Exception:
                    logger.exception("Could not drop the pill summary subscription of %s", discord_id)
                continue
            staying.append(subscription)
        return staying

    async def _member(self, guild: discord.Guild, discord_id: str) -> discord.Member | None:
        """The guild member, fetched when not cached; None when they are gone or can't be read now."""
        if not discord_id.isdigit():
            return None
        member = guild.get_member(int(discord_id))
        if member is not None:
            return member
        try:
            return await guild.fetch_member(int(discord_id))
        except discord.HTTPException:
            logger.info("Pill summary subscriber %s could not be fetched", discord_id)
            return None

    async def _already_sent(self, member: discord.Member, pilled_epoch: int) -> bool:
        """Whether one of the bot's last DMs to the member already announced this pill.

        A failed read counts as "not sent", so a notice may then repeat once rather than be lost.
        """
        marker = notice_marker(pilled_epoch)
        try:
            channel = member.dm_channel or await member.create_dm()
            async for message in channel.history(limit=HISTORY_LIMIT):
                if message.author.id == self.bot.user.id and marker in (message.content or ""):
                    return True
        except discord.HTTPException:
            logger.warning("Could not read the DMs of pill summary subscriber %s", member.id)
        return False

    async def _send(self, member: discord.Member, text: str) -> bool:
        """DM the notice; False only when a retry on the next run makes sense.

        A member who closed their DMs counts as done, so they are not retried every run.
        """
        try:
            await member.send(text, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            logger.info("Pill summary subscriber %s does not accept DMs", member.id)
        except discord.HTTPException:
            logger.exception("Could not DM the pill summary notice to %s", member.id)
            return False
        return True


async def setup(bot: commands.Bot):
    """Extension entry point for bot.load_extension."""
    await bot.add_cog(PillSummaryNoticeJob(bot))
