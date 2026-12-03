import asyncio
import logging
import math
import time
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks

from config import config
from utils.api import warera
from utils.common import country_flag, get_mu_destination
from utils.computational import is_economy_build
from utils.db import get_job_subscribers, remove_job_subscription
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

MU_CONTRACT_MONITOR_INTERVAL_SECONDS = 30
# won contracts are scanned by createdAt; auctions last 5-25 minutes, so 3h comfortably covers the loop
# interval plus a long run of failed fetches
CONTRACT_LOOKBACK = timedelta(hours=3)
# posted contract IDs are forgotten after this long, once the contract's round/battle has finished
POSTED_RETENTION_SECONDS = 18 * 60 * 60
GAME_CONFIG_TTL_SECONDS = 60 * 60
COUNTRY_CACHE_TTL_SECONDS = 60 * 60

# a tick happens every 2 minutes and awards its ground points to one side (not in gameConfig)
TICK_INTERVAL = timedelta(minutes=2)
# fallbacks when gameConfig.battle is unavailable: 300 ground points win a round, and a tick is worth
# 1/2/3/4/5/6 points once the round's total ground points reach 1/100/200/300/400/500
DEFAULT_POINTS_TO_WIN_ROUND = 300
DEFAULT_TICK_POINTS = {1: 1, 100: 2, 200: 3, 300: 4, 400: 5, 500: 6}
DEFAULT_ROUNDS_TO_WIN = 2

SIDE_ICONS = {"attacker": "⚔️", "defender": "🛡️"}

# job name and target in the job_subscriptions table (see cogs/commands/subscriptions.py). The MU is not
# stored: a subscriber is pinged for the contracts of whichever configured MU they are in when one is won.
SUBSCRIPTION_JOB = "mu_contracts"
SUBSCRIPTION_TARGET = "current_mu"
# a subscriber is pinged only on a fight build (no skill points counts as economy) and when able to fight:
# not below one hit of health (~10) with no hunger left to eat food (1 per item), and not in a debuff
MIN_HEALTH_TO_FIGHT = 10
MIN_HUNGER_TO_EAT = 1


def format_amount(value, unknown: str = "unknown") -> str:
    """Thousands separators, at most 4 decimals and no trailing zeros (0.08, 400, 5,008,000)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return unknown
    return f"{number:,.4f}".rstrip("0").rstrip(".")


def format_duration(delta: timedelta) -> str:
    minutes = max(1, math.ceil(delta.total_seconds() / 60))
    hours, minutes = divmod(minutes, 60)
    return f"~{hours}h {minutes}m" if hours else f"~{minutes}m"


def tick_value(total_points: int, tick_points: dict[int, int]) -> int:
    """Ground points the next tick is worth, given the round's total ground points (both sides)."""
    thresholds = sorted(tick_points)
    value = tick_points[thresholds[0]]
    for threshold in thresholds:
        if total_points >= threshold:
            value = tick_points[threshold]
    return value


def ticks_to_win_round(leader_points: int, total_points: int, tick_points: dict[int, int], points_to_win: int) -> int:
    """Ticks until the leading side reaches `points_to_win`, assuming it wins every remaining tick."""
    ticks = 0
    while leader_points < points_to_win:
        points = tick_value(total_points, tick_points)
        leader_points += points
        total_points += points
        ticks += 1
    return ticks


def round_eta(round_obj: dict, tick_points: dict[int, int], points_to_win: int, now: datetime) -> timedelta:
    """Time until the leading side wins the round, assuming it wins every remaining tick.

    It is the earliest the round can end: a contested round lasts longer. The next tick comes at
    `round_obj.live.nextTickAt` (one tick interval from now when unknown), the rest one interval apart.
    """
    attacker_points = (round_obj.get("attacker") or {}).get("points") or 0
    defender_points = (round_obj.get("defender") or {}).get("points") or 0
    ticks = ticks_to_win_round(
        max(attacker_points, defender_points),
        attacker_points + defender_points,
        tick_points,
        points_to_win,
    )
    if ticks == 0:
        return timedelta(0)
    next_tick_at = parse_iso((round_obj.get("live") or {}).get("nextTickAt"))
    until_next_tick = max(next_tick_at - now, timedelta(0)) if next_tick_at else TICK_INTERVAL
    return until_next_tick + (ticks - 1) * TICK_INTERVAL


def parse_iso(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def current_round_id(battle: dict) -> str:
    """The id of the battle's current round; battle.getBattles populates it, battle.getById gives the id."""
    current = battle.get("currentRound")
    if isinstance(current, dict):
        current = current.get("_id")
    return str(current or "")


def contract_still_on(auction: dict, battle: dict) -> bool:
    """Whether a won contract still binds its MU in `battle`, which the caller knows to be active.

    A contract with a `round` is for that round only, one without is for the whole battle. Whether the MU
    already dealt the minimum damage is not visible with the bot's API key, so a filled contract counts too.
    """
    return not auction.get("round") or str(auction["round"]) == current_round_id(battle)


def contract_units() -> dict[str, dict]:
    """MU id -> config entry for the MUs that get contract embeds: those with a channelId or a contracts
    thread (the embed goes to the thread when set)."""
    return {
        str(unit["id"]): unit
        for unit in config.get("military_units", [])
        if unit.get("id") and (unit.get("channelId") or (unit.get("threadIds") or {}).get("contractsId"))
    }


def contract_ping_role_id(unit: dict | None) -> int | None:
    """The Discord role to tag for the MU's contracts instead of its subscribers, or None to ping subscribers.

    An MU's config entry opts in with ``"contractsPingRole": true``; its ``roleId`` is then tagged for every
    contract it wins and ``/subscribe contracts`` subscriptions are not used for it (they are kept, and apply
    again once the option is removed).

    Args:
        unit: The MU's entry in ``config["military_units"]``.

    Returns:
        The MU's ``roleId`` when the option is on and the id is valid, otherwise None.
    """
    if not unit or unit.get("contractsPingRole") is not True:
        return None
    try:
        return int(unit.get("roleId") or 0) or None
    except (TypeError, ValueError):
        return None


def _bar_value(skill) -> float:
    try:
        return float((skill or {}).get("currentBarValue") or 0)
    except (TypeError, ValueError):
        return 0.0


def can_fight(user: dict, now: datetime) -> bool:
    """False when the player has no stats (health < 10 and hunger < 1) or is in a debuff."""
    skills = user.get("skills") or {}
    if _bar_value(skills.get("health")) < MIN_HEALTH_TO_FIGHT and _bar_value(skills.get("hunger")) < MIN_HUNGER_TO_EAT:
        return False
    debuff_end = parse_iso((user.get("buffs") or {}).get("debuffEndAt"))
    return not (debuff_end and debuff_end > now)


class MilitaryUnitContractMonitorJob(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # contract id -> {"posted_at", "battle", "round"}; contracts seen at startup are stored without posting
        self._posted: dict[str, dict] = {}
        self._seeded = False
        self._game_config: tuple[dict, float] | None = None
        self._country_names: tuple[dict[str, str], float] | None = None
        self.mu_contract_monitor.start()

    def cog_unload(self):
        self.mu_contract_monitor.cancel()

    @tasks.loop(seconds=MU_CONTRACT_MONITOR_INTERVAL_SECONDS)
    async def mu_contract_monitor(self):
        """Post an embed for each mercenary contract a configured MU has newly won.

        The embed goes to the MU's contracts thread or channel, in one message whose text mentions
        the subscribers eligible to fight it (see `_subscriber_mentions`), or the MU's role when its
        config entry sets ``contractsPingRole`` (see `contract_ping_role_id`). Contracts already won at
        the first run after a restart are only recorded, not posted.
        """
        guild =self.bot.get_guild(config["guild"])
        if guild is None:
            return

        units = contract_units()
        if not units:
            return

        created_after = (datetime.now(timezone.utc) - CONTRACT_LOOKBACK).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        contracts = await warera.contracts.get_won_since(created_after)
        if contracts is None:
            return

        ours = [
            contract for contract in contracts
            if str(contract.get("currentWinner") or "") in units and contract.get("_id")
        ]

        if not self._seeded:
            # after a restart, contracts already won are marked as seen without posting
            for contract in ours:
                self._remember(contract)
            self._seeded = True
            logger.info("MU contract monitor seeded with %d already won contracts", len(ours))
            return

        tr = await get_translator(guild)
        # oldest first so the channel reads chronologically
        for contract in reversed(ours):
            contract_id = str(contract["_id"])
            if contract_id in self._posted:
                continue
            unit = units[str(contract["currentWinner"])]
            channel = await get_mu_destination(guild, unit, "contractsId")
            if channel is None:
                logger.warning("Contracts channel/thread for MU %s not found", unit.get("friendlyName"))
                continue
            embed = await self._build_embed(contract, unit, tr)
            role_id = contract_ping_role_id(unit)
            if role_id:
                # the MU's role replaces the subscriber pings; an unmentionable role also needs the bot
                # to have the "Mention @everyone, @here, and All Roles" permission in the channel
                content = f"<@&{role_id}>"
                allowed_mentions = discord.AllowedMentions(everyone=False, users=False, roles=[discord.Object(role_id)])
            else:
                # an MU has at most 25 members (dormitories level 5), so every mention fits in one message
                mentions = await self._subscriber_mentions(str(unit["id"]), guild)
                content = " ".join(mentions) or None
                allowed_mentions = discord.AllowedMentions(everyone=False, roles=False, users=True)
            try:
                await channel.send(content=content, embed=embed, allowed_mentions=allowed_mentions)
            except discord.DiscordException:
                logger.exception("Failed to post contract %s for MU %s", contract_id, unit.get("friendlyName"))
                continue
            self._remember(contract)

        await self._prune_posted()

    @mu_contract_monitor.before_loop
    async def before_mu_contract_monitor(self):
        await self.bot.wait_until_ready()

    async def _subscriber_mentions(self, mu_id: str, guild: discord.Guild) -> list[str]:
        """Mentions of the contract subscribers who are in the MU, on a fight build and able to fight.

        Subscribers who have left the server are not pinged and their subscriptions are dropped.
        """
        try:
            subscriptions = await asyncio.to_thread(get_job_subscribers, SUBSCRIPTION_JOB, SUBSCRIPTION_TARGET)
        except Exception:
            logger.exception("Could not read contract subscribers")
            return []
        subscriptions = await self._drop_departed(subscriptions, guild)
        api_ids = {str(s["discord_id"]): str(s["api_id"]) for s in subscriptions if s.get("api_id")}
        if not api_ids:
            return []
        # one batched request; a subscriber whose stats could not be fetched is not pinged
        # (getUserById: lite has no skills since v0.28.1)
        users = await warera.users.get_full_many(api_ids.values())
        now = datetime.now(timezone.utc)
        return [
            f"<@{discord_id}>"
            for discord_id, api_id in api_ids.items()
            if (user := users.get(api_id))
            and str(user.get("mu") or "") == mu_id
            and is_economy_build(user) is False
            and can_fight(user, now)
        ]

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
                    logger.info("Dropped the contract subscription of %s, who left the server", discord_id)
                except Exception:
                    logger.exception("Could not drop the contract subscription of %s", discord_id)
                continue
            staying.append(subscription)
        return staying

    def _remember(self, contract: dict):
        self._posted[str(contract["_id"])] = {
            "posted_at": time.monotonic(),
            "battle": contract.get("battle"),
            "round": contract.get("round"),
        }

    async def _prune_posted(self):
        now = time.monotonic()
        for contract_id, info in list(self._posted.items()):
            if now - info["posted_at"] < POSTED_RETENTION_SECONDS:
                continue
            # round contracts finish with their round, battle contracts with their battle
            if info["round"]:
                target = await warera.battles.get_round(info["round"])
            else:
                target = await warera.battles.get(info["battle"])
            if target is not None and not target.get("isActive"):
                del self._posted[contract_id]

    async def _build_embed(self, contract: dict, unit: dict, tr: Translator) -> discord.Embed:
        battle_id = str(contract.get("battle") or "")
        battle_link = f"https://app.warera.io/battle/{battle_id}"
        battle = await warera.battles.get(battle_id) if battle_id else None
        battle = battle or {}

        # a round contract carries its round; a battle contract follows the battle's current round
        round_id = contract.get("round") or battle.get("currentRound")
        round_obj, game_config, country_names, military_unit = await asyncio.gather(
            warera.battles.get_round(str(round_id)) if round_id else asyncio.sleep(0),
            self._get_game_config(),
            self._get_country_names(),
            warera.mus.get(str(unit["id"])),
        )
        military_unit = military_unit if isinstance(military_unit, dict) else {}

        attacker = battle.get("attacker") or {}
        defender = battle.get("defender") or {}
        unknown = tr("common.unknown")
        issuer_name = country_names.get(str(contract.get("country") or contract.get("forCountry") or ""), unknown)
        attacker_name = country_names.get(str(attacker.get("country") or ""), unknown)
        defender_name = country_names.get(str(defender.get("country") or ""), unknown)
        side_icon = SIDE_ICONS.get(contract.get("forCountrySide"), "")

        embed = discord.Embed(
            title=f"{side_icon} {tr('mu_contracts.title', country=issuer_name)}".strip(),
            url=battle_link,
            description=(
                f"{SIDE_ICONS['attacker']} {self._country_label(attacker_name)} vs. "
                f"{SIDE_ICONS['defender']} {self._country_label(defender_name)}"
            ),
            color=discord.Color.blue(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name=tr("mu_contracts.min_damage"), value=format_amount(contract.get("minimumDamage"), unknown), inline=True)
        embed.add_field(name=tr("mu_contracts.per_1k"), value=format_amount(contract.get("currentPerK"), unknown), inline=True)
        embed.add_field(name=tr("mu_contracts.total_payout"), value=format_amount(contract.get("currentPayout"), unknown), inline=True)
        embed.add_field(name=tr("mu_contracts.battle_eta"), value=self._eta_text(contract, battle, round_obj, game_config, tr), inline=True)
        embed.add_field(name=tr("mu_contracts.score"), value=self._score_text(battle, game_config, tr), inline=True)
        # in-game name and avatar make the winner clear; the config's friendlyName is often an abbreviation
        mu_name = military_unit.get("name") or unit.get("friendlyName") or tr("mu_contracts.unknown_mu")
        embed.set_footer(text=tr("mu_contracts.won_by", mu=mu_name))
        if military_unit.get("avatarUrl"):
            embed.set_thumbnail(url=military_unit["avatarUrl"])
        return embed

    def _country_label(self, name: str) -> str:
        flag = country_flag(name)
        return f"{flag} **{name}**" if flag else f"**{name}**"

    def _score_text(self, battle: dict, game_config: dict, tr: Translator) -> str:
        if not battle:
            return tr("common.unknown")
        attacker_wins = (battle.get("attacker") or {}).get("wonRoundsCount") or 0
        defender_wins = (battle.get("defender") or {}).get("wonRoundsCount") or 0
        rounds_to_win = battle.get("roundsToWin") or game_config["rounds_to_win"]
        round_number = len(battle.get("rounds") or []) or 1
        return tr(
            "mu_contracts.score_value",
            round=round_number,
            attacker_icon=SIDE_ICONS["attacker"],
            attacker_wins=attacker_wins,
            defender_wins=defender_wins,
            defender_icon=SIDE_ICONS["defender"],
            rounds_to_win=rounds_to_win,
        )

    def _eta_text(self, contract: dict, battle: dict, round_obj, game_config: dict, tr: Translator) -> str:
        is_round_contract = bool(contract.get("round"))
        if not battle or not isinstance(round_obj, dict):
            return tr("common.unknown")
        if not battle.get("isActive"):
            return tr("mu_contracts.battle_ended")
        if is_round_contract and not round_obj.get("isActive"):
            return tr("mu_contracts.round_ended")

        eta = self._round_eta(round_obj, game_config)
        if is_round_contract:
            return tr(
                "mu_contracts.round_eta",
                eta=format_duration(eta),
                round=contract.get("roundNumber") or round_obj.get("number"),
            )

        # battle contract: the side leading this round wins it, then keeps winning full rounds until roundsToWin
        attacker_points = (round_obj.get("attacker") or {}).get("points") or 0
        defender_points = (round_obj.get("defender") or {}).get("points") or 0
        attacker_wins = (battle.get("attacker") or {}).get("wonRoundsCount") or 0
        defender_wins = (battle.get("defender") or {}).get("wonRoundsCount") or 0
        if attacker_points != defender_points:
            leader_wins = attacker_wins if attacker_points > defender_points else defender_wins
        else:
            leader_wins = max(attacker_wins, defender_wins)
        rounds_to_win = battle.get("roundsToWin") or game_config["rounds_to_win"]
        extra_rounds = max(0, rounds_to_win - (leader_wins + 1))
        full_round_ticks = ticks_to_win_round(0, 0, game_config["tick_points"], game_config["points_to_win"])
        return format_duration(eta + extra_rounds * full_round_ticks * TICK_INTERVAL)

    def _round_eta(self, round_obj: dict, game_config: dict) -> timedelta:
        """Time until the leading side wins the round, assuming it wins every remaining tick."""
        return round_eta(round_obj, game_config["tick_points"], game_config["points_to_win"], datetime.now(timezone.utc))

    async def _get_game_config(self) -> dict:
        now = time.monotonic()
        if self._game_config and now - self._game_config[1] < GAME_CONFIG_TTL_SECONDS:
            return self._game_config[0]
        raw = await warera.game.get_config()
        battle_config = (raw or {}).get("battle") or {}
        try:
            tick_points = {int(k): int(v) for k, v in (battle_config.get("tickPoints") or {}).items()}
        except (TypeError, ValueError):
            tick_points = {}
        parsed = {
            "tick_points": tick_points or DEFAULT_TICK_POINTS,
            "points_to_win": int(battle_config.get("pointsToWinRound") or DEFAULT_POINTS_TO_WIN_ROUND),
            "rounds_to_win": int(battle_config.get("roundsToWin") or DEFAULT_ROUNDS_TO_WIN),
        }
        # a failed fetch falls back to the defaults now and is retried next time
        if raw is not None:
            self._game_config = (parsed, now)
        return parsed

    async def _get_country_names(self) -> dict[str, str]:
        now = time.monotonic()
        if self._country_names and now - self._country_names[1] < COUNTRY_CACHE_TTL_SECONDS:
            return self._country_names[0]
        countries = await warera.countries.get_all()
        if not countries:
            return self._country_names[0] if self._country_names else {}
        names = {
            str(country.get("_id") or country.get("id")): str(country.get("name"))
            for country in countries
            if (country.get("_id") or country.get("id")) and country.get("name")
        }
        self._country_names = (names, now)
        return names


async def setup(bot: commands.Bot):
    await bot.add_cog(MilitaryUnitContractMonitorJob(bot))
