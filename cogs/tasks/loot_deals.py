"""loot_deals: DM subscribers when a battle's loot pool has a red or gold item going for little damage.

Members subscribe with `/subscribe loot_deals` (cogs/commands/subscriptions.py). Every tick (2 minutes,
config.json task_intervals.loot_deal_monitor) the job:

1. Reads the subscribers and stops there when there are none, so it makes no API request without them.
2. Lists the active battles (tournament battles are skipped: only their teams can fight) and keeps those
   whose current round can end within ALERT_WINDOW (its last 10 minutes). A round ends when a side reaches
   the points to win and the API has no end time, so this uses `round_eta` (the leading side wins every
   remaining tick), the earliest the round can end; a contested round lasts longer than that.
3. Reads the top of the round pool and the battle pool (battleRanking merged, as /loot_targets does) and
   finds the damage the last rank holding each rarity has (`rarity_thresholds`). A pool is a deal for a
   rarity when that damage is under DEAL_LIMITS: a mythic (red) item under 3M, a legendary (gold) item
   under 1M. Passing that rank by 1 damage takes its item, assuming nobody else moves.
4. DMs each subscriber on a fight build who can fight (health 10+ or hunger left, not in debuff) the deals
   they were not told about yet, all of one run in one DM.

Each subscriber hears about a pool and rarity once while that round (or battle) lasts, even when its price
drops later. A subscriber who cannot fight yet, or whose player failed to load, is checked again on the next
run while the deal lasts and the round is still in its window. The pool is a live snapshot: damage keeps
growing until the round ends, so the price can still rise.

State is in memory. The first run after a restart that reads every pool records the deals open then as
already sent and sends nothing, so a restart never repeats a DM (the trade-off: those deals are never sent
to the subscribers who had not heard of them yet).
"""
import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

from cogs.commands.fight_wealth import _messages
from cogs.commands.loot_targets import _rarity_index, battle_title, item_label, pool_scopes, rarity_thresholds
from cogs.commands.mu_order_alignment import TOURNAMENT_BATTLE_TYPE
from cogs.commands.mu_readiness import RARITY_ORDER
from cogs.tasks.loot_alerts import _current_round_id
from cogs.tasks.military_unit_contract_monitor import (
    DEFAULT_POINTS_TO_WIN_ROUND,
    DEFAULT_TICK_POINTS,
    can_fight,
    format_duration,
    round_eta,
)
from config import config, task_interval
from utils.api import warera
from utils.computational import is_economy_build
from utils.db import get_job_subscribers, remove_job_subscription
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

# job name and target in the job_subscriptions table; a subscriber hears about every battle
SUBSCRIPTION_JOB = "loot_deals"
SUBSCRIPTION_TARGET = "all_battles"

# the most damage the last rank holding a rarity (or better) may have for its pool to count as a deal
# (user spec, 2026-12-08: red = mythic under 3M, gold = legendary under 1M)
DEAL_LIMITS = {"mythic": 3_000_000, "legendary": 1_000_000}
# deals are only looked for while the round can end within this: its last 10 minutes (user, 2026-12-08).
# With the 2-minute tick a round is looked at about 5 times in the window; a much longer tick could miss it.
ALERT_WINDOW = timedelta(minutes=10)
# the rare items sit at the top ranks, so one page of 100 normally shows where they end; this caps a pool
# whose top 100 all hold gold or better
MAX_POOL_PAGES = 5
COUNTRIES_TTL = 3600
EMBED_DESCRIPTION_LIMIT = 4000
# the lowest rarity a deal can be for; reading a pool stops once a lower rarity (or no item) shows up
_LOWEST_DEAL_RARITY = min(RARITY_ORDER.index(rarity) for rarity in DEAL_LIMITS)


def format_limit(value: int) -> str:
    """A deal limit as players write it: 3M, 1M, 500K."""
    for divisor, suffix in ((1_000_000, "M"), (1_000, "K")):
        if value >= divisor:
            return f"{value / divisor:g}{suffix}"
    return str(value)


def pool_deals(items: list[dict], complete: bool, game_items: dict) -> list[tuple[str, dict]]:
    """(rarity, entry) for each rarity of DEAL_LIMITS the pool offers under its limit, best rarity first.

    `items` is the merged damage ranking from the top (each entry's `lootItem` is what that rank gets now);
    `entry` is the last rank holding that rarity or better, the cheapest one to pass. A rarity counts only
    when that rank is known (see `rarity_thresholds`).
    """
    deals = []
    for rarity, value in rarity_thresholds(items, complete, game_items):
        limit = DEAL_LIMITS.get(rarity)
        if limit is None or value >= limit:
            continue
        rarity_index = RARITY_ORDER.index(rarity)
        entry = [item for item in items if _rarity_index(item, game_items) >= rarity_index][-1]
        deals.append((rarity, entry))
    return deals


class LootDealJob(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._seeded = False
        # (pool scope id, rarity) -> Discord ids already told about it (or skipped by the seed)
        self._notified: dict[tuple[str, str], set[str]] = {}
        self._country_names: dict[str, str] = {}
        self._countries_at = 0.0
        self.loot_deal_monitor.start()

    def cog_unload(self):
        """Stop the loop."""
        self.loot_deal_monitor.cancel()

    @tasks.loop(**task_interval("loot_deal_monitor"))
    async def loot_deal_monitor(self):
        """DM the eligible subscribers the red and gold pool items that go for little damage."""
        guild = self.bot.get_guild(config["guild"])
        if guild is None:
            return
        try:
            subscriptions = await asyncio.to_thread(get_job_subscribers, SUBSCRIPTION_JOB, SUBSCRIPTION_TARGET)
        except Exception:
            logger.exception("Could not read the loot deal subscribers")
            return
        # without subscribers the job makes no API request
        if not subscriptions:
            return
        subscriptions = await self._drop_departed(subscriptions, guild)
        api_ids = {str(s["discord_id"]): str(s["api_id"]) for s in subscriptions if s.get("api_id")}
        if not api_ids:
            return

        battles, game_config = await asyncio.gather(warera.battles.get_active(), self._load_game_config())
        if battles is None or not game_config:
            return
        now = datetime.now(timezone.utc)
        # forget the pools of rounds and battles that are over
        active_scopes = {str(battle.get("_id")) for battle in battles} | {
            round_id for battle in battles if (round_id := _current_round_id(battle))
        }
        self._notified = {key: done for key, done in self._notified.items() if key[0] in active_scopes}

        tr = await get_translator()
        deals, read_all = await self._find_deals(battles, game_config, now, tr)
        if not self._seeded:
            # after a restart, the deals open now may have been sent before it; a pool that failed to load
            # would look new on the next run, so only a run that read every pool seeds
            if not read_all:
                return
            for deal in deals:
                self._notified.setdefault(deal["key"], set()).update(api_ids)
            self._seeded = True
            logger.info("Loot deals seeded with %d open deals", len(deals))
            return

        pending = {
            discord_id: [deal for deal in deals if discord_id not in self._notified.get(deal["key"], set())]
            for discord_id in api_ids
        }
        pending = {discord_id: waiting for discord_id, waiting in pending.items() if waiting}
        if not pending:
            return
        # one batched request (getUserById: lite has no skills since v0.28.1); a subscriber whose player
        # failed to load, or who cannot fight now, is checked again on the next run
        users = await warera.users.get_full_many([api_ids[discord_id] for discord_id in pending])
        await self._load_countries()
        for discord_id, waiting in pending.items():
            user = users.get(api_ids[discord_id])
            if not user or is_economy_build(user) is not False or not can_fight(user, now):
                continue
            embeds = self._build_embeds(waiting, game_config.get("items") or {}, now, tr)
            if await self._send(guild, discord_id, embeds):
                for deal in waiting:
                    self._notified.setdefault(deal["key"], set()).add(discord_id)

    @loot_deal_monitor.before_loop
    async def before_loot_deal_monitor(self):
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
                    logger.info("Dropped the loot deal subscription of %s, who left the server", discord_id)
                except Exception:
                    logger.exception("Could not drop the loot deal subscription of %s", discord_id)
                continue
            staying.append(subscription)
        return staying

    async def _find_deals(
        self, battles: list[dict], game_config: dict, now: datetime, tr: Translator
    ) -> tuple[list[dict], bool]:
        """The open deals of the battles whose round can end within ALERT_WINDOW, and whether every pool was read.

        Each deal is {"key": (scope id, rarity), "battle", "pool": label, "rarity", "entry", "eta"}.
        """
        battle_config = game_config.get("battle") or {}
        try:
            tick_points = {int(k): int(v) for k, v in (battle_config.get("tickPoints") or {}).items()}
        except (TypeError, ValueError):
            tick_points = {}
        points_to_win = int(battle_config.get("pointsToWinRound") or DEFAULT_POINTS_TO_WIN_ROUND)
        game_items = game_config.get("items") or {}

        def past_deals(items: list[dict]) -> bool:
            # every rarity a deal can be for has ended once a lower one (or no item) shows up
            return bool(items) and _rarity_index(items[-1], game_items) < _LOWEST_DEAL_RARITY

        pools = []
        for battle in battles:
            round_obj = battle.get("currentRound")
            # battle.getBattles populates the current round; an id alone has no points to estimate from
            if battle.get("type") == TOURNAMENT_BATTLE_TYPE or not isinstance(round_obj, dict) or not battle.get("_id"):
                continue
            eta = round_eta(round_obj, tick_points or DEFAULT_TICK_POINTS, points_to_win, now)
            if eta > ALERT_WINDOW:
                continue
            for _, label, scope in pool_scopes(battle, tr):
                pools.append((battle, label, scope, eta))
        # the first pages of every pool start together, so they share a few batched requests
        rankings = await asyncio.gather(*(
            warera.battles.get_ranking_pages(scope, "damage", "user", "merged", stop=past_deals, max_pages=MAX_POOL_PAGES)
            for _, _, scope, _ in pools
        ))
        deals = []
        for (battle, label, scope, eta), ranking in zip(pools, rankings):
            if ranking is None:
                continue
            items, complete = ranking
            scope_id = str(scope.get("roundId") or scope.get("battleId"))
            for rarity, entry in pool_deals(items, complete, game_items):
                deals.append({
                    "key": (scope_id, rarity), "battle": battle, "pool": label,
                    "rarity": rarity, "entry": entry, "eta": eta,
                })
        return deals, all(ranking is not None for ranking in rankings)

    def _build_embeds(self, deals: list[dict], game_items: dict, now: datetime, tr: Translator) -> list[discord.Embed]:
        """The deals as embeds of whole lines, red items first, then the cheapest; `game_items` is gameConfig `items`."""
        deals = sorted(deals, key=lambda deal: (-RARITY_ORDER.index(deal["rarity"]), deal["entry"].get("value") or 0))
        lines = []
        for deal in deals:
            entry = deal["entry"]
            lines.append(tr(
                "loot_deals.line",
                battle=battle_title(deal["battle"], self._country_names, tr), pool=deal["pool"],
                item=item_label(entry, game_items, tr), rank=entry.get("rank"),
                # exact, because a rounded 2,960,000 would read "3.0M" in a list of items under 3M
                damage=f"{round(entry.get('value') or 0) + 1:,}", eta=format_duration(deal["eta"]),
            ))
        header = tr(
            "loot_deals.description",
            red=format_limit(DEAL_LIMITS["mythic"]), gold=format_limit(DEAL_LIMITS["legendary"]),
        )
        descriptions = [header]
        for line in lines:
            if len(descriptions[-1]) + 2 + len(line) > EMBED_DESCRIPTION_LIMIT:
                descriptions.append(line)
            else:
                descriptions[-1] += "\n\n" + line
        embeds = []
        for index, description in enumerate(descriptions, 1):
            title = tr("loot_deals.title")
            if len(descriptions) > 1:
                title += f" ({index}/{len(descriptions)})"
            embed = discord.Embed(title=title, description=description, color=discord.Color.gold(), timestamp=now)
            embed.set_footer(text=tr("loot_deals.footer"))
            embeds.append(embed)
        return embeds

    async def _send(self, guild: discord.Guild, discord_id: str, embeds: list[discord.Embed]) -> bool:
        """DM the embeds to a member of the guild; False only when a retry on the next run makes sense.

        A member who left or closed their DMs counts as done, so they are not retried every run. A failure
        after the first message was sent also counts as done, so a retry never repeats that message.
        """
        if not discord_id.isdigit():
            return True
        member = guild.get_member(int(discord_id))
        sent = 0
        try:
            if member is None:
                member = await guild.fetch_member(int(discord_id))
            for message_embeds in _messages(embeds):
                await member.send(embeds=message_embeds)
                sent += 1
        except discord.NotFound:
            logger.info("Loot deal subscriber %s is not in the server", discord_id)
        except discord.Forbidden:
            logger.info("Loot deal subscriber %s does not accept DMs", discord_id)
        except discord.HTTPException:
            logger.exception("Could not DM the loot deals to %s", discord_id)
            return sent > 0
        return True

    async def _load_game_config(self) -> dict:
        """gameConfig, or {} when it was never fetched; the client caches it for an hour and keeps the last good copy when a refresh fails."""
        return await warera.game.get_config() or {}

    async def _load_countries(self) -> None:
        """Refresh the country names when stale; a failed refresh keeps the previous ones."""
        if self._country_names and time.monotonic() - self._countries_at < COUNTRIES_TTL:
            return
        countries = await warera.countries.get_all()
        if not countries:
            return
        for country in countries:
            country_id = str(country.get("_id") or country.get("id") or "")
            if country_id and country.get("name"):
                self._country_names[country_id] = str(country["name"])
        self._countries_at = time.monotonic()


async def setup(bot: commands.Bot):
    """Extension entry point for bot.load_extension."""
    await bot.add_cog(LootDealJob(bot))
