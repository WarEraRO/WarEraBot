"""DMs to Fighter-role members about their pill buff and their hourly regen.

Two loops share the member lookup:

- ``buff_monitor`` warns a fighter whose pill buff is about to expire while they can still hit or eat
  before it ends (see `has_usable_bars`).
- ``regen_overflow`` runs REGEN_WARNING_LEAD_MINUTES before each hourly regen tick and warns each
  `/subscribe regen` subscriber whose health or hunger the tick would push over its max, so
  they can spend it first (opt-in, fight builds only; see cogs/commands/subscriptions.py).
"""

import asyncio
import logging
import discord
from discord.ext import commands, tasks
from utils.api import warera
from utils.db import init_db, find_api_id_by_display_name, find_api_id_by_discord_username, find_api_id_by_discord_id, get_api_ids_by_discord_id, save_user, get_job_subscribers, remove_job_subscription
from utils.i18n import get_translator
from utils.computational import REGEN_BARS, REGEN_DIVIDED_BY, bar_overflows, is_economy_build  # noqa: F401 (re-exported)
from cogs.tasks.fight_ready import ready_state
from cogs.commands.damage import _mitigation
from config import config, task_interval, task_interval_seconds, task_minutes_before_hour
from datetime import datetime, timezone, timedelta, time as dt_time

logger = logging.getLogger(__name__)

# how long to wait before re-checking users with no active buff/debuff
DEFAULT_SKIP_HOURS = 1
# minutes before buff end to notify the user
NOTIFY_THRESHOLD_MINUTES = 30
# how often the buff monitor runs (minutes), from config.json task_intervals.buff_monitor
BUFF_MONITOR_INTERVAL_MINUTES = task_interval_seconds("buff_monitor") / 60
# effective notify threshold to account for the monitor interval so users are
# guaranteed to be notified at least NOTIFY_THRESHOLD_MINUTES before expiry
EFFECTIVE_NOTIFY_MINUTES = NOTIFY_THRESHOLD_MINUTES

# minutes before each hourly regen tick (on the hour, UTC) that regen_overflow runs,
# from config.json task_intervals.regen_overflow (minutes_before_hour)
REGEN_WARNING_LEAD_MINUTES = task_minutes_before_hour("regen_overflow")
# REGEN_BARS (the bars the warning covers, in the order the DM lists them), REGEN_DIVIDED_BY and
# bar_overflows live in utils.computational, shared with the MU daily report's regen-lost count;
# only pilled fighters are checked (see regen_overflow)
# job name and target of `/subscribe regen` in the job_subscriptions table; the WarEra player is the
# one stored with the subscription (linked to the member's Discord account when they subscribed)
REGEN_SUBSCRIPTION_JOB = "regen_overflow"
REGEN_SUBSCRIPTION_TARGET = "own_bars"
# Hunger one meal costs; less than this cannot be eaten (1 Hunger per food item)
HUNGER_PER_MEAL = 1
# Health one hit costs before armor when gameConfig battle.healthCost cannot be read
DEFAULT_HEALTH_COST = 10.0
# armor soft cap of the armor share, the same as /damage uses
ARMOR_SOFT_CAP = 40.0
# a bar is a float that can sit just under a whole number
BAR_EPSILON = 1e-6


def health_per_hit(skills: dict, health_cost: float) -> float:
    """Health one hit costs: ``healthCost × (1 − armor share)``, as in /damage.

    Dodge is left out: it only makes some hits free, so a hit may still cost the full amount.

    Args:
        skills: The ``skills`` object of a ``user.getUserById`` record.
        health_cost: gameConfig ``battle.healthCost`` (Health per hit before armor).

    Returns:
        The Health one hit takes from this player.
    """
    try:
        armor = float((skills.get("armor") or {}).get("total") or 0)
    except (TypeError, ValueError):
        armor = 0.0
    return health_cost * (1 - _mitigation(armor, ARMOR_SOFT_CAP))


def regen_ticks(now: datetime, until: datetime) -> int:
    """Hourly regen ticks (on the hour, UTC) after `now` and no later than `until`."""
    first = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    if first > until:
        return 0
    return (until - first) // timedelta(hours=1) + 1


def has_usable_bars(skills, now: datetime, buff_end: datetime, health_cost: float) -> bool:
    """Whether a pilled player can still hit or eat before their buff ends.

    Usable means Health for at least one hit (`health_per_hit`) or Hunger for one meal
    (HUNGER_PER_MEAL). The bars are tested as they are now and, when neither is usable, again with
    the hourly regens that land before ``buff_end`` added (capped at the bar's max; the regen is the
    API's ``hourlyBarRegen``, or ``total / REGEN_DIVIDED_BY`` when that is missing). So a player with
    empty bars is warned only when a regen refills them in time, and one with leftovers too small to
    use (e.g. 3 Health when a hit costs 6, 0.5 Hunger) is not warned.

    Args:
        skills: The ``skills`` object of a ``user.getUserById`` record. When it is not a dict the
            bars cannot be read, and the player counts as able (a reminder is not lost on bad data).
        now: Current time, timezone-aware UTC.
        buff_end: When the Pill buff ends, timezone-aware UTC.
        health_cost: gameConfig ``battle.healthCost``.

    Returns:
        True when the player can use Health or Hunger before the buff ends.
    """
    if not isinstance(skills, dict):
        return True
    needed = {"health": health_per_hit(skills, health_cost), "hunger": HUNGER_PER_MEAL}
    ticks = regen_ticks(now, buff_end)
    for bar, minimum in needed.items():
        skill = skills.get(bar)
        if not isinstance(skill, dict):
            continue
        try:
            current = max(0.0, float(skill.get("currentBarValue") or 0))
            maximum = float(skill.get("total") or 0)
            regen = float(skill.get("hourlyBarRegen") or 0) or maximum / REGEN_DIVIDED_BY
        except (TypeError, ValueError):
            continue
        if ticks and maximum > 0:
            # a bar above its max (it can't regen) keeps its value
            current = max(current, min(maximum, current + ticks * regen))
        if current + BAR_EPSILON >= minimum:
            return True
    return False


def format_bar_value(value: float) -> str:
    """Format a bar value with at most one decimal and no trailing ``.0`` (170.0 -> "170", 17.25 -> "17.2")."""
    rounded = round(float(value), 1)
    return str(int(rounded)) if rounded == int(rounded) else f"{rounded:.1f}"


class BuffMonitorJob(commands.Cog):
    """The pill-expiry DMs to fighters (buff_monitor) and the opt-in regen overflow DMs (regen_overflow)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # cache for buff checks: api_id -> { next_check: datetime, notified_for_end_at: str|None }
        self.buff_check_cache: dict = {}
        # buffs already expiring at the first run after a restart are marked notified without a DM
        self._seeded = False
        # regen_overflow streaks: subscriber's Discord id -> bars that overflowed at the last check (one DM per streak)
        self._overflowing: dict[str, set[str]] = {}
        # the first regen_overflow run after a restart only records the streaks, so a restart sends no DMs
        self._regen_seeded = False
        # subscribers whose player failed to load on the seeding run: seeded silently when they first load
        self._regen_unseeded: set[str] = set()
        try:
            init_db()
        except Exception:
            pass
        self.buff_monitor.start()
        self.regen_overflow.start()

    def cog_unload(self):
        """Stop both loops when the cog is unloaded."""
        self.buff_monitor.cancel()
        self.regen_overflow.cancel()

    def _resolve_api_id(self, member, api_ids_by_discord_id: dict | None = None) -> str | None:
        """The member's API id from the local DB (by Discord id, display name, then username), or None.

        Blocking. `api_ids_by_discord_id` is a get_api_ids_by_discord_id() snapshot used for the
        Discord-id step instead of one table read per member; it is only valid until the next save_user.
        """
        try:
            if api_ids_by_discord_id is not None:
                api_id = api_ids_by_discord_id.get(str(member.id))
            else:
                api_id = find_api_id_by_discord_id(member.id)
            return api_id or find_api_id_by_display_name(member.display_name) or find_api_id_by_discord_username(member.name)
        except Exception:
            return None

    @staticmethod
    def _db_keys(member, api_id) -> set:
        """The user-record keys that a save of this member, or a lookup resolving to `api_id`, depends on."""
        return {('discord_id', str(member.id)), ('display_name', member.display_name), ('discord_username', member.name), ('api_id', api_id)}

    @tasks.loop(**task_interval("buff_monitor"))
    async def buff_monitor(self):
        """Warn fighter members whose buff is about to expire.

        A member is notified at most once per buff, when it ends within NOTIFY_THRESHOLD_MINUTES
        and they can still use it: Health for at least one hit or Hunger for one meal, now or after
        the hourly regens that land before the buff ends (`has_usable_bars`). A member with nothing
        usable is not notified, and is not checked again until the buff has ended.
        The method uses an in-memory cache (`self.buff_check_cache`) to avoid
        scanning all fighters every run; entries store the earliest `next_check`.
        The first run after a restart sends nothing: buffs already within the
        threshold may have been notified before the restart, so they are only
        recorded as notified.
        """
        guild = self.bot.get_guild(config['guild'])
        if guild is None:
            return
        fight_role = guild.get_role(config['roles']['fight'])
        if fight_role is None:
            return

        now = datetime.now(timezone.utc)
        members = fight_role.members if fight_role else []
        seen_api_ids = set()
        # DMs are sent in the language of the server that triggers them
        tr = await get_translator(guild)
        # gameConfig battle.healthCost, read once per run when a buff is first within the threshold
        health_cost = None

        # Prefetch every user this run will look at in batched requests (instead of one or more requests
        # per member). The loop below is unchanged except that it reads these results.
        # The Discord-id mappings are read in one go; nothing is saved before every member is resolved.
        try:
            api_ids_by_discord_id = await asyncio.to_thread(get_api_ids_by_discord_id)
        except Exception:
            api_ids_by_discord_id = None  # per-member lookups, as before
        resolved_ids = await asyncio.to_thread(
            lambda: [self._resolve_api_id(member, api_ids_by_discord_id) for member in members]
        )
        to_fetch = []
        for api_id in resolved_ids:
            entry = self.buff_check_cache.get(api_id) if api_id else None
            if api_id and not (entry and entry.get('next_check') and entry['next_check'] > now):
                to_fetch.append(api_id)
        # full users: the health/hunger check reads skills (getUserById: lite has no skills since v0.28.1)
        prefetched_by_id = await warera.users.get_full_many(to_fetch)
        to_fetch = set(to_fetch)
        to_search = {
            member.display_name
            for member, api_id in zip(members, resolved_ids)
            if not api_id or (api_id in to_fetch and api_id not in prefetched_by_id)
        }
        prefetched_by_name = await warera.users.find_many_by_name(to_search, full=True) if to_search else {}
        # save_user rewrites one record, which can only change the lookup of a member sharing one of its
        # keys (Discord id, display name, username) or resolved to its api id; those are looked up again
        saved_keys: set = set()

        for member, resolved_id in zip(members, resolved_ids):
                stale = saved_keys and not saved_keys.isdisjoint(self._db_keys(member, resolved_id))
                api_id = await asyncio.to_thread(self._resolve_api_id, member) if stale else resolved_id

                # If we already know the next time to check this API id, skip for now
                if api_id:
                    entry = self.buff_check_cache.get(api_id)
                    if entry:
                        next_check = entry.get('next_check')
                        if next_check and next_check > now:
                            seen_api_ids.add(api_id)
                            continue

                # Retrieve user info. Prefer warera.users.get_full when we already have api_id
                user_obj = None
                if api_id:
                    if api_id in to_fetch:
                        user_obj = prefetched_by_id.get(api_id)
                    else:
                        try:
                            user_obj = await warera.users.get_full(api_id)
                        except Exception:
                            user_obj = None

                if not user_obj:
                    if member.display_name in to_search:
                        user_obj = prefetched_by_name.get(member.display_name)
                    else:
                        user_obj = await warera.users.find_by_name(member.display_name, full=True)
                    if isinstance(user_obj, dict):
                        api_id = user_obj.get('_id') or api_id
                        if api_id:
                            saved_keys.update(self._db_keys(member, api_id))
                            try:
                                await asyncio.to_thread(save_user, member.name, member.display_name, api_id, member.id)
                            except Exception:
                                pass

                if not user_obj:
                    continue

                # Parse buff/debuff information from the user object
                buffs = user_obj.get('buffs') or {}
                buff_end_at = None
                buff_type = None
                buff_active = False
                if isinstance(buffs, dict) and buffs:
                    if 'debuffEndAt' in buffs and buffs.get('debuffEndAt'):
                        buff_end_at = buffs.get('debuffEndAt')
                        buff_type = 'Debuff'
                    elif 'buffEndAt' in buffs and buffs.get('buffEndAt'):
                        buff_end_at = buffs.get('buffEndAt')
                        buff_type = 'Buff'

                    if buff_end_at:
                        try:
                            buff_dt = datetime.fromisoformat(buff_end_at.replace('Z', '+00:00'))
                            remaining = buff_dt - now
                            buff_active = remaining.total_seconds() > 0
                        except Exception:
                            buff_active = False

                cache_entry = self.buff_check_cache.get(api_id, {})

                # No active buff/debuff
                if not buff_end_at or not buff_active:
                    cache_entry['next_check'] = now + timedelta(hours=DEFAULT_SKIP_HOURS)
                    cache_entry['notified_for_end_at'] = None
                    self.buff_check_cache[api_id] = cache_entry
                    seen_api_ids.add(api_id)
                    continue

                # Currently on debuff -> avoid until debuff ends
                if buff_type == 'Debuff':
                    cache_entry['next_check'] = buff_dt + timedelta(minutes=1)
                    cache_entry['notified_for_end_at'] = None
                    self.buff_check_cache[api_id] = cache_entry
                    seen_api_ids.add(api_id)
                    continue

                # Active buff: notify when within effective threshold (accounts for poll delay)
                remaining_seconds = (buff_dt - now).total_seconds()
                notified_token = cache_entry.get('notified_for_end_at')
                if remaining_seconds <= EFFECTIVE_NOTIFY_MINUTES * 60:
                    # notify only a player who can still hit or eat before the buff ends, counting
                    # the hourly regens that land before then (has_usable_bars)
                    if health_cost is None:
                        game_config = await warera.game.get_config() or {}
                        try:
                            health_cost = float((game_config.get('battle') or {}).get('healthCost') or DEFAULT_HEALTH_COST)
                        except (TypeError, ValueError):
                            health_cost = DEFAULT_HEALTH_COST
                    should_notify = has_usable_bars(user_obj.get('skills'), now, buff_dt, health_cost)

                    # Only send notification when conditions are met and we haven't
                    # already notified for this buff end timestamp.
                    if should_notify and notified_token != buff_end_at:
                        if self._seeded:
                            minutes = max(1, int(remaining_seconds // 60))
                            text = tr.plural("buff_monitor.expiring", minutes, name=member.display_name)
                            try:
                                await member.send(text)
                            except Exception:
                                channel = guild.get_channel(config.get('channels', {}).get('public')) if guild else None
                                if channel:
                                    try:
                                        await channel.send(f"{member.mention} — {text}")
                                    except Exception:
                                        pass
                        cache_entry['notified_for_end_at'] = buff_end_at
                        cache_entry['next_check'] = buff_dt + timedelta(minutes=1)
                    else:
                        # Don't notify now — schedule a re-check after buff end
                        cache_entry['next_check'] = buff_dt + timedelta(minutes=1)
                    self.buff_check_cache[api_id] = cache_entry
                    seen_api_ids.add(api_id)
                    continue

                # Schedule next check at buff_dt - (effective threshold)
                next_check = buff_dt - timedelta(minutes=EFFECTIVE_NOTIFY_MINUTES)
                if next_check <= now:
                    next_check = now + timedelta(minutes=BUFF_MONITOR_INTERVAL_MINUTES)
                cache_entry['next_check'] = next_check
                cache_entry['notified_for_end_at'] = cache_entry.get('notified_for_end_at')
                self.buff_check_cache[api_id] = cache_entry
                seen_api_ids.add(api_id)

        self._seeded = True

        # Prune cache entries for API ids we did not see during this run
        to_prune = [k for k in list(self.buff_check_cache.keys()) if k not in seen_api_ids]
        for k in to_prune:
            try:
                entry = self.buff_check_cache.get(k)
                if not entry:
                    del self.buff_check_cache[k]
                    continue
                next_check = entry.get('next_check')
                if not next_check or (isinstance(next_check, datetime) and next_check < datetime.now(timezone.utc) - timedelta(hours=24)):
                    del self.buff_check_cache[k]
            except Exception:
                pass

    @tasks.loop(time=[dt_time(hour, 60 - REGEN_WARNING_LEAD_MINUTES, tzinfo=timezone.utc) for hour in range(24)])
    async def regen_overflow(self):
        """DM the `/subscribe regen` subscribers whose bars the next hourly regen would push over their max.

        Runs REGEN_WARNING_LEAD_MINUTES before every hour (UTC), and makes no API request while nobody
        is subscribed. For each subscriber still in the server, reads the health and hunger (not energy)
        of the WarEra player stored with the subscription and lists every bar that would lose regen,
        e.g. "Health: 170/180 +18 → 8 lost" (see bar_overflows). Only pilled fighters are warned: a
        fight build (``is_economy_build(user) is False``, as for contract and loot alerts) whose Pill
        buff (``buffs.buffEndAt``) is still active at the tick (``fight_ready.ready_state``). An
        economy build, a player with no skill points to judge by, a player in debuff or one without a
        buff (including a buff that ends before the tick) gets no DM and has their streaks cleared.

        One DM per streak: a bar is reported when it starts overflowing and not again until a check
        finds it no longer would (not being a pilled fighter at a check also ends the streak, so the
        bar is reported again during the next buff). Streaks live in memory (`self._overflowing`,
        by Discord id). A subscriber whose player failed to load keeps their streaks. The first run
        after a restart, or after a run whose fetch failed, records the streaks without sending
        anything, so a restart does
        not repeat warnings already sent; a subscriber that run could not load is recorded silently the
        first time they load. A DM that fails with a transient Discord error is retried at the next
        check while the bar still overflows. A /run_job run checks against the next top of the hour and
        updates the streaks like a scheduled run. Subscribers who refuse DMs are skipped (no public
        fallback, since this runs every hour); subscribers who left the server are unsubscribed.
        """
        guild = self.bot.get_guild(config['guild'])
        if guild is None:
            return
        try:
            subscriptions = await asyncio.to_thread(get_job_subscribers, REGEN_SUBSCRIPTION_JOB, REGEN_SUBSCRIPTION_TARGET)
        except Exception:
            logger.exception("Could not read the regen overflow subscribers")
            return
        subscriptions = await self._drop_departed_regen(subscriptions, guild)
        api_ids = {str(s["discord_id"]): str(s["api_id"]) for s in subscriptions if s.get("api_id")}
        if not api_ids:
            # without subscribers the job makes no API request
            self._overflowing = {}
            self._regen_unseeded = set()
            self._regen_seeded = True
            return

        now = datetime.now(timezone.utc)
        next_tick = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        # full users: skills are only on getUserById since v0.28.1
        users_by_id = await warera.users.get_full_many(sorted(set(api_ids.values())))
        fetched = bool(users_by_id)

        seen: set[str] = set()
        tr = None
        for key, api_id in api_ids.items():
            seen.add(key)  # a subscriber whose player failed to load keeps their streaks
            user = users_by_id.get(api_id)
            if not isinstance(user, dict):
                if not self._regen_seeded:
                    self._regen_unseeded.add(key)
                continue

            # only fight builds whose Pill buff lasts past the tick are warned (not in debuff, not unbuffed);
            # anyone else overflows nothing, which ends their streaks
            if is_economy_build(user) is False and ready_state(user, next_tick) == "buff":
                overflows = bar_overflows(user.get('skills') or {})
            else:
                overflows = []

            previous = self._overflowing.get(key, set())
            self._overflowing[key] = {overflow['bar'] for overflow in overflows}
            new = [overflow for overflow in overflows if overflow['bar'] not in previous]
            # the seeding run, or the first load of a subscriber it could not load, only records the streaks
            quiet = not self._regen_seeded or key in self._regen_unseeded
            self._regen_unseeded.discard(key)
            if not new or quiet:
                continue

            member = guild.get_member(int(key)) if key.isdigit() else None
            if member is None and key.isdigit():
                try:
                    member = await guild.fetch_member(int(key))
                except discord.HTTPException:
                    member = None
            if member is None:
                continue

            if tr is None:
                # DMs are sent in the language of the server that triggers them
                tr = await get_translator(guild)
            minutes = max(1, round((next_tick - now).total_seconds() / 60))
            lines = [tr.plural("regen_overflow.header", minutes, name=member.display_name)]
            lines += [
                tr(
                    "regen_overflow.line",
                    bar=tr(f"regen_overflow.bar_{overflow['bar']}"),
                    current=format_bar_value(overflow['current']),
                    max=format_bar_value(overflow['max']),
                    regen=format_bar_value(overflow['regen']),
                    lost=format_bar_value(overflow['lost']),
                )
                for overflow in new
            ]
            try:
                await member.send("\n".join(lines))
            except discord.Forbidden:
                logger.info("Regen overflow subscriber %s does not accept DMs", member.id)
            except discord.HTTPException:
                logger.exception("Could not DM the regen overflow warning to %s", member.id)
                # a transient failure: the bars are reported again at the next check if they still overflow
                self._overflowing[key] -= {overflow['bar'] for overflow in new}

        # members who unsubscribed start a new streak if they subscribe again
        self._overflowing = {key: bars for key, bars in self._overflowing.items() if key in seen}
        self._regen_unseeded &= seen
        if fetched:
            self._regen_seeded = True

    async def _drop_departed_regen(self, subscriptions: list[dict], guild: discord.Guild) -> list[dict]:
        """Return the regen subscriptions of members still in the guild; remove the others from the database.

        Membership is only judged once the guild's member list is fully cached (`guild.chunked`),
        so a member missing from a partial cache is neither skipped nor unsubscribed (as in loot_alerts).
        """
        if not guild.chunked:
            return subscriptions
        staying = []
        for subscription in subscriptions:
            discord_id = str(subscription["discord_id"])
            if discord_id.isdigit() and guild.get_member(int(discord_id)) is None:
                try:
                    await asyncio.to_thread(remove_job_subscription, REGEN_SUBSCRIPTION_JOB, REGEN_SUBSCRIPTION_TARGET, discord_id)
                    logger.info("Dropped the regen overflow subscription of %s, who left the server", discord_id)
                except Exception:
                    logger.exception("Could not drop the regen overflow subscription of %s", discord_id)
                continue
            staying.append(subscription)
        return staying

async def setup(bot: commands.Bot):
    await bot.add_cog(BuffMonitorJob(bot))