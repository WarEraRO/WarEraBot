"""The MU daily report DMed to each configured MU leader, and the hourly regen sampler that feeds it.

- ``mu_daily_report`` (23:30 UTC) builds the report: pills, damage today, levels, orders, tips,
  readiness and fight wealth of the MU's members.
- ``mu_regen_sample`` runs shortly before every hourly regen tick and adds up the health and hunger
  regen each fighter in an active pill buff would lose, so the report can show the day's total.

History that the API does not keep lives in the ``bot_state`` table (utils.db.get_state):
``mu_regen/<MU id>`` holds the current day's regen losses (written only by the sampler), and
``mu_daily/<MU id>`` holds each fighter's pill and level per day plus the last report time (written
only by the report).
"""

import asyncio
import logging
import math
from collections import Counter
from datetime import date, datetime, time as dt_time, timedelta, timezone
from statistics import median

import discord
from discord.ext import commands, tasks

from config import config, task_minutes_before_hour
from utils.api import warera
from utils.common import country_with_flag, to_local
from utils.computational import (
    FIGHT_WEALTH_TIERS,
    REGEN_BARS,
    bar_overflows,
    fight_wealth,
    fight_wealth_tier,
    is_economy_build,
)
from utils.db import get_state, save_state
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

# the game day and the daily missions reset at 00:00 UTC (gameConfig.getDates.nextDayAt), so the report runs just before;
# the schedule and day boundaries stay in UTC, only the times shown are converted to config.json "timezone"
REPORT_TIME = dt_time(hour=23, minute=30, tzinfo=timezone.utc)
# MUs with less weekly damage than this get no report
MIN_REPORT_DAMAGE = 5_000_000
# item code of the pill, as listed in user.buffs.buffCodes / debuffCodes and gameConfig.items
PILL_CODE = "cocain"
# fallbacks for gameConfig items.cocain.flatStats.buffDurationHours / debuffDurationHours and user.resetSkillDaysCooldown
DEFAULT_PILL_BUFF_HOURS = 8
DEFAULT_PILL_DEBUFF_HOURS = 15.5
DEFAULT_SKILL_RESET_COOLDOWN_DAYS = 7
OFFLINE_AFTER = timedelta(hours=24)
RESKILL_WINDOW = timedelta(hours=24)
# share of fighters that should be able to pill at the suggested shared pill time
SHARED_WINDOW_PERCENT = 80
# an MU has at most 25 members, so lists normally show everyone
NAMES_SHOWN = 25
# the report names only the richest few of each fight wealth tier; /fight_wealth lists everyone
FIGHT_WEALTH_SHOWN = 5
FIGHT_WEALTH_EMOJI = {"gold": "🥇", "silver": "🥈", "bronze": "🥉", "iron": "🔩"}
ORDERS_SHOWN = 3
EMBED_FIELD_VALUE_LIMIT = 1024
# per embed, kept below Discord's 6000 so each part stays readable; longer reports are split into more embeds
EMBED_TOTAL_LIMIT = 4000
# Discord caps a message at 10 embeds and 6000 characters across all of them
MESSAGE_EMBED_LIMIT = 10
MESSAGE_TOTAL_LIMIT = 6000
BATTLE_LINK = "https://app.warera.io/battle/{}"

# minutes before each hourly regen tick (on the hour, UTC) that mu_regen_sample runs,
# from config.json task_intervals.mu_regen_sample (minutes_before_hour)
REGEN_SAMPLE_LEAD_MINUTES = task_minutes_before_hour("mu_regen_sample")
# bot_state namespaces: per-day pill and level history (written by the report) and the current day's
# regen losses (written by the sampler); one writer per record, so neither overwrites the other
STATE_NAMESPACE = "mu_daily"
REGEN_NAMESPACE = "mu_regen"
STATE_VERSION = 1
# days of pill and level history kept per fighter
HISTORY_DAYS = 14
# rolling window of the "days without pill" count
PILL_WEEK_DAYS = 7
# rankingSnapshot range read for the damage history; 30d costs the same as 7d and covers the streaks
DAMAGE_HISTORY_RANGE = "30d"
# days of per-day damage worked out from that history, today included
DAMAGE_DAYS = 30
# a history that starts within this many days of the range start may have been cut by the range,
# so the days before it are unknown rather than 0 (the player was ranked before)
HISTORY_EDGE_DAYS = 3
TREND_DAYS = 7
# a fighter is a drop-off when today's damage is below this share of their own average of the 7 days
# before, that average is at least DROP_OFF_MIN_AVERAGE, and at least DROP_OFF_MIN_DAYS of them are known
DROP_OFF_SHARE = 0.3
DROP_OFF_MIN_AVERAGE = 100_000
DROP_OFF_MIN_DAYS = 3
# shortest run of 0-damage days (today included) listed as a streak; one day is the "0 damage today" count
NO_DAMAGE_STREAK_MIN = 2
# names shown next to the lowest and highest level when several fighters share it
LEVEL_NAMES_SHOWN = 3


def _parse_iso(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _week_start(now: datetime) -> datetime:
    monday = now - timedelta(days=now.weekday())
    return monday.replace(hour=0, minute=0, second=0, microsecond=0)


def _fmt_short(value) -> str:
    """Compact damage figures: 950, 12.3K, 4.5M."""
    value = value or 0
    for divisor, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if abs(value) >= divisor:
            return f"{value / divisor:.1f}{suffix}"
    return f"{round(value)}"


def _fmt_bar(value: float) -> str:
    """Bar points with at most one decimal and no trailing ``.0`` (120.0 -> "120", 4.25 -> "4.2"); 1K and up as `_fmt_short`."""
    if abs(value) >= 1_000:
        return _fmt_short(value)
    return f"{round(value, 1):g}"


def _fmt_threshold(value: float) -> str:
    """Round tier thresholds: 15K, 5K."""
    return f"{value / 1000:g}K"


def _wealth_tier_label(tier: str, tr: Translator) -> str:
    """The tier's emoji, translated name and fight wealth range, e.g. `🥈 SILVER 10K–15K`."""
    names = [name for name, _ in FIGHT_WEALTH_TIERS]
    index = names.index(tier)
    low = FIGHT_WEALTH_TIERS[index][1]
    high = FIGHT_WEALTH_TIERS[index - 1][1] if index else None
    if high is None:
        span = f"≥{_fmt_threshold(low)}"
    elif not low:
        span = f"<{_fmt_threshold(high)}"
    else:
        span = f"{_fmt_threshold(low)}–{_fmt_threshold(high)}"
    return f"{FIGHT_WEALTH_EMOJI[tier]} {tr(f'fight_wealth.tier.{tier}')} {span}"


def _wealth_tier_counts(by_tier: dict[str, list], tr: Translator) -> str:
    """Members per fight wealth tier on one line: `🥇 GOLD **5** · 🥈 SILVER **3** · …`."""
    return " · ".join(
        f"{FIGHT_WEALTH_EMOJI[tier]} {tr(f'fight_wealth.tier.{tier}')} **{len(tier_rows)}**"
        for tier, tier_rows in by_tier.items()
    )


def _truncate(text: str) -> str:
    if len(text) <= EMBED_FIELD_VALUE_LIMIT:
        return text
    return text[: EMBED_FIELD_VALUE_LIMIT - 1] + "…"


def _hour_buckets(times: list[datetime], tr: Translator, now: datetime | None = None) -> str:
    """`07h ×2 · 18h ×5` in local time, sorted by time; times not after `now` are grouped as `now`, the first
    hour after `now`'s local day is marked `tmrw`."""
    ready_now = sum(1 for value in times if now is not None and value <= now)
    buckets = Counter(
        to_local(value).replace(minute=0, second=0, microsecond=0) for value in times if now is None or value > now
    )
    now = to_local(now) if now is not None else None
    parts = [f"{tr('mu_daily.now')} ×{ready_now}"] if ready_now else []
    marked = False
    for hour, count in sorted(buckets.items()):
        prefix = ""
        if now is not None and not marked and hour.date() > now.date():
            prefix, marked = f"{tr('mu_daily.tomorrow_short')} ", True
        parts.append(f"{prefix}{hour:%H}h ×{count}")
    return " · ".join(parts)


def _pill_settings(game_config: dict | None) -> dict:
    game_config = game_config or {}
    pill_stats = (((game_config.get("items") or {}).get(PILL_CODE) or {}).get("flatStats")) or {}
    return {
        "buff": timedelta(hours=float(pill_stats.get("buffDurationHours") or DEFAULT_PILL_BUFF_HOURS)),
        "debuff": timedelta(hours=float(pill_stats.get("debuffDurationHours") or DEFAULT_PILL_DEBUFF_HOURS)),
        "reset_cooldown": timedelta(
            days=float((game_config.get("user") or {}).get("resetSkillDaysCooldown") or DEFAULT_SKILL_RESET_COOLDOWN_DAYS)
        ),
    }


def pill_state(user: dict, now: datetime, settings: dict) -> dict:
    """Pill phase of a user: {"phase": "buff" | "debuff" | None, "pilled_at", "ready_at"}.

    The pill time is derived from when the buff or debuff ends, using the durations from gameConfig
    (`settings` from `_pill_settings`).
    """
    buffs = user.get("buffs") or {}
    # older responses had no codes, so an end time without codes is taken as a pill
    buff_end = _parse_iso(buffs.get("buffEndAt")) if PILL_CODE in (buffs.get("buffCodes") or [PILL_CODE]) else None
    debuff_end = _parse_iso(buffs.get("debuffEndAt")) if PILL_CODE in (buffs.get("debuffCodes") or [PILL_CODE]) else None
    if buff_end and buff_end > now:
        return {"phase": "buff", "pilled_at": buff_end - settings["buff"], "ready_at": buff_end + settings["debuff"]}
    if debuff_end and debuff_end > now:
        return {
            "phase": "debuff",
            "pilled_at": debuff_end - settings["debuff"] - settings["buff"],
            "ready_at": debuff_end,
        }
    return {"phase": None, "pilled_at": None, "ready_at": now}


def _report_units() -> dict[str, dict]:
    """Configured MUs that get a daily report (both ``id`` and ``leaderId`` set), by MU id."""
    return {
        str(unit["id"]): unit
        for unit in config.get("military_units", [])
        if unit.get("id") and unit.get("leaderId")
    }


def _number(value) -> float | None:
    """`value` as a float when it is a real number (not a bool), else None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def daily_damages(history: list[dict] | None, live, today: date, days: int = DAMAGE_DAYS) -> dict[str, float | None]:
    """Damage dealt on each of the last `days` UTC days (today included), from a player's all-time damage.

    Day D's damage is the all-time total at the end of D minus the total at the end of D-1. Past totals come
    from a ``rankingSnapshot.getHistory`` list for ``userDamages`` (day D's ``value`` is the total at the end
    of D); today's total is the live ``rankings.userDamages.value``, so today counts from 00:00 UTC to now.

    The ranking leaves out players at 0, so a day before the history starts counted 0, unless the history
    starts within HISTORY_EDGE_DAYS of the range start: then the range may have cut it and those days are
    unknown. A day missing inside the history is unknown too.

    Args:
        history: The player's snapshot list (oldest first), ``[]`` when never ranked, or None when it could
            not be read.
        live: The player's live all-time damage, or None when missing.
        today: The current UTC date.
        days: How many days to return, counting back from today.

    Returns:
        ``{"YYYY-MM-DD": damage or None}`` for each day, None meaning unknown; ``{}`` when `history` is None.
    """
    if history is None:
        return {}
    totals = {
        str(entry.get("day")): _number(entry.get("value"))
        for entry in history
        if isinstance(entry, dict) and entry.get("day") and _number(entry.get("value")) is not None
    }
    first_day = min(totals) if totals else None
    cut = first_day is not None and first_day <= (today - timedelta(days=days - HISTORY_EDGE_DAYS)).isoformat()
    today_key = today.isoformat()
    # never ranked and no live value: the player has dealt no damage at all
    live_total = _number(live) if live is not None or totals else 0.0

    def total(day: str) -> float | None:
        if day == today_key:
            return live_total
        if day in totals:
            return totals[day]
        if first_day is None or day < first_day:
            return None if cut else 0.0
        return None

    damages = {}
    for offset in range(days):
        day = today - timedelta(days=offset)
        current, previous = total(day.isoformat()), total((day - timedelta(days=1)).isoformat())
        damages[day.isoformat()] = None if current is None or previous is None else max(0.0, current - previous)
    return damages


def no_damage_streak(damages: dict[str, float | None], today: date) -> tuple[int, bool]:
    """Days in a row, ending today, on which the player dealt 0 damage.

    Returns:
        ``(days, open_ended)``: `open_ended` is True when the run reaches an unknown day or the end of
        `damages`, so it may be longer than shown.
    """
    streak = 0
    day = today
    while True:
        key = day.isoformat()
        if key not in damages or damages[key] is None:
            return streak, True
        if damages[key] > 0:
            return streak, False
        streak += 1
        day -= timedelta(days=1)


def pill_history(days: dict[str, dict], today: date, week_days: int = PILL_WEEK_DAYS) -> dict:
    """A fighter's days without a pill, from their stored per-day records.

    Args:
        days: ``{"YYYY-MM-DD": {"pill": bool, ...}}`` as stored in ``mu_daily`` (today included).
        today: The report day.
        week_days: Length of the rolling window counted back from today.

    Returns:
        ``{"streak", "missed", "known"}``: days in a row without a pill ending today (a day with no record
        ends the run), and the days without a pill / days with a record in the last `week_days` days.
    """
    streak = 0
    day = today
    while (record := days.get(day.isoformat())) is not None and not record.get("pill"):
        streak += 1
        day -= timedelta(days=1)
    window = [days.get((today - timedelta(days=offset)).isoformat()) for offset in range(week_days)]
    known = [record for record in window if record is not None]
    return {"streak": streak, "missed": sum(1 for record in known if not record.get("pill")), "known": len(known)}


def _with_names(rows: list[dict], limit: int = LEVEL_NAMES_SHOWN) -> str:
    """Up to `limit` row names joined by ", ", plus "+N" for the rest."""
    names = ", ".join(row["name"] for row in rows[:limit])
    return names + (f" +{len(rows) - limit}" if len(rows) > limit else "")


class MilitaryUnitDailyReportJob(commands.Cog):
    """The MU daily report (mu_daily_report) and the hourly regen-lost sampler that feeds it (mu_regen_sample)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # serializes every read-change-write of a bot_state record, e.g. /run_job next to a scheduled run
        self._state_lock = asyncio.Lock()
        # MU id -> (UTC day, member user ids): the sampler reads each MU's member list once a day
        self._member_ids: dict[str, tuple[str, list[str]]] = {}
        self.mu_daily_report.start()
        self.mu_regen_sample.start()

    def cog_unload(self):
        """Stop both loops."""
        self.mu_daily_report.cancel()
        self.mu_regen_sample.cancel()

    @tasks.loop(time=[dt_time(hour, 60 - REGEN_SAMPLE_LEAD_MINUTES, tzinfo=timezone.utc) for hour in range(24)])
    async def mu_regen_sample(self):
        """Add the regen each reported MU's fighters would lose at the next hourly tick to the day's total.

        Runs REGEN_SAMPLE_LEAD_MINUTES before every hour (UTC). For each MU that gets a daily report, reads
        its members (the list is fetched once per UTC day) in one batched request and, for each fighter
        (``is_economy_build(user) is False``) whose pill buff lasts past the tick (no pill and pill debuff
        are skipped), adds what ``bar_overflows`` says the tick
        would push over the health and hunger max to ``mu_regen/<MU id>``. The record covers the UTC day of
        the tick (the 00:00 tick starts a new day, after that day's report has gone out) and lists the ticks
        already counted, so a /run_job run or a restart never counts a tick twice. An MU whose members fail
        to load gets no sample for that tick; one failing MU does not stop the others.
        """
        units = _report_units()
        if not units:
            return
        now = datetime.now(timezone.utc)
        # the nearest top of the hour: a run delayed past the hour still credits the tick it was meant for
        tick = (now + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
        settings = _pill_settings(await warera.game.get_config())
        for mu_id, unit in units.items():
            try:
                await self._sample_regen(mu_id, tick, settings)
            except Exception:
                logger.exception("Regen sample failed for MU %s", unit.get("friendlyName"))

    @mu_regen_sample.before_loop
    async def before_mu_regen_sample(self):
        """Wait until the bot is ready before the first sample."""
        await self.bot.wait_until_ready()

    async def _member_user_ids(self, mu_id: str, day: str) -> list[str] | None:
        """The MU's member user ids, fetched once per UTC `day`; None when they could not be fetched."""
        cached = self._member_ids.get(mu_id)
        if cached and cached[0] == day:
            return cached[1]
        members = await warera.mus.get_members(mu_id)
        if members is None:
            return None
        user_ids = [str(member.get("user")) for member in members if member.get("user")]
        self._member_ids[mu_id] = (day, user_ids)
        return user_ids

    async def _sample_regen(self, mu_id: str, tick: datetime, settings: dict) -> None:
        """Add one tick's regen losses of the MU's fighters to ``mu_regen/<mu_id>`` (see mu_regen_sample)."""
        day = tick.date().isoformat()
        user_ids = await self._member_user_ids(mu_id, day)
        if not user_ids:
            return
        users_by_id = await warera.users.get_full_many(user_ids)
        if not users_by_id:
            return
        losses: dict[str, dict[str, float]] = {}
        for user_id in user_ids:
            user = users_by_id.get(user_id)
            # regen only counts as lost while the pill buff is active: it must last past the tick
            # (no pill or in debuff means the fighter is not expected to be spending it)
            if not user or is_economy_build(user) is not False or pill_state(user, tick, settings)["phase"] != "buff":
                continue
            overflows = bar_overflows(user.get("skills") or {})
            if overflows:
                losses[user_id] = {overflow["bar"]: overflow["lost"] for overflow in overflows}
        async with self._state_lock:
            record = await asyncio.to_thread(get_state, REGEN_NAMESPACE, mu_id)
            if not record or record.get("day") != day:
                record = {"v": STATE_VERSION, "day": day, "ticks": [], "regen_lost": {}}
            if tick.hour in record["ticks"]:
                return
            record["ticks"].append(tick.hour)
            for user_id, bars in losses.items():
                totals = record["regen_lost"].setdefault(user_id, {})
                for bar, lost in bars.items():
                    totals[bar] = round(totals.get(bar, 0) + lost, 1)
            await asyncio.to_thread(save_state, REGEN_NAMESPACE, mu_id, record)

    @tasks.loop(time=REPORT_TIME)
    async def mu_daily_report(self):
        """DM each reported MU's leader the daily report (see _build_embeds)."""
        # only MUs with a leaderId get a report, sent to the leader by DM
        units = _report_units()
        if not units:
            return

        now = datetime.now(timezone.utc)
        game_config, battles, countries = await asyncio.gather(
            warera.game.get_config(),
            warera.battles.get_active(),
            warera.countries.get_all(),
        )
        settings = _pill_settings(game_config)
        # reports are DMed to the leaders in the language of the configured server
        tr = await get_translator()
        country_names = {
            str(country.get("_id")): str(country.get("name"))
            for country in countries or []
            if country.get("_id") and country.get("name")
        }

        for mu_id, unit in units.items():
            try:
                embeds = await self._build_embeds(mu_id, unit, now, settings, battles, country_names, tr)
                if not embeds:
                    continue
                leader = await self._leader(unit["leaderId"])
                if leader is None:
                    logger.warning("Leader %s of MU %s not found", unit["leaderId"], unit.get("friendlyName"))
                    continue
                for message_embeds in self._messages(embeds):
                    await leader.send(embeds=message_embeds)
            except discord.Forbidden:
                logger.warning("Cannot DM leader %s of MU %s (DMs closed?)", unit["leaderId"], unit.get("friendlyName"))
            except discord.DiscordException:
                logger.exception("Failed to send daily report for MU %s", unit.get("friendlyName"))
            except Exception:
                # an unexpected API shape or stored record must not stop the loop for every other MU
                logger.exception("Failed to build the daily report for MU %s", unit.get("friendlyName"))

    @mu_daily_report.before_loop
    async def before_mu_daily_report(self):
        await self.bot.wait_until_ready()

    async def _leader(self, leader_id: int) -> discord.User | None:
        user = self.bot.get_user(int(leader_id))
        if user is not None:
            return user
        try:
            return await self.bot.fetch_user(int(leader_id))
        except discord.HTTPException:
            return None

    def _pill_state(self, user: dict, now: datetime, settings: dict) -> dict:
        """Pill phase of a user; see `pill_state`."""
        return pill_state(user, now, settings)

    async def _build_embeds(
        self,
        mu_id: str,
        unit: dict,
        now: datetime,
        settings: dict,
        battles: list[dict] | None,
        country_names: dict[str, str],
        tr: Translator,
    ) -> list[discord.Embed] | None:
        """Build the MU's daily report as one or more embeds, ending with the members' fight wealth tiers.

        Topics, in order: pills (with days without a pill over the last PILL_WEEK_DAYS once history exists),
        damage today (fighters' total vs yesterday, the last TREND_DAYS days, highest and lowest non-zero
        hitter, 0-damage count, drop-offs, 0-damage streaks; from ``rankingSnapshot`` history and the live
        all-time damage), levels (average, lowest, highest, level-ups since the last stored day), orders and
        skill resets, tips, readiness (no help asked, regen lost in pill buff today from ``mu_regen`` or else
        the full bars of fighters in buff right now, quiet members longest offline first) and fight wealth.

        Side effect: after building, merges each fighter's pill and level for today into ``mu_daily/<MU id>``
        (see _save_history), so a build always updates the history, even when the DM then fails.

        Returns None (and saves nothing) when the MU has no members or dealt less than MIN_REPORT_DAMAGE this week.
        """
        military_unit, members = await asyncio.gather(
            warera.mus.get(mu_id),
            warera.mus.get_members(mu_id),
        )
        if members is None:
            logger.warning("Skipping daily report for MU %s: members could not be fetched", unit.get("friendlyName"))
            return None
        if not members:
            logger.info("Skipping daily report for MU %s: no members", unit.get("friendlyName"))
            return None
        military_unit = military_unit if isinstance(military_unit, dict) else {}
        mu_name = military_unit.get("name") or unit.get("friendlyName") or mu_id

        weekly = (military_unit.get("rankings") or {}).get("muWeeklyDamages") or {}
        weekly_damage = weekly.get("value")
        if weekly_damage is None:
            weekly_damage = sum(member.get("weeklyDamagesCount") or 0 for member in members)
        if weekly_damage < MIN_REPORT_DAMAGE:
            logger.info("Skipping daily report for MU %s: %s weekly damage", mu_name, _fmt_short(weekly_damage))
            return None

        # one batched request for every member; the full user also carries stats.wealth
        users_by_id = await warera.users.get_full_many([str(member.get("user")) for member in members])
        users = [users_by_id.get(str(member.get("user"))) for member in members]
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        rows = []
        for member, user in zip(members, users):
            if not user:
                continue
            dates = user.get("dates") or {}
            level = (user.get("leveling") or {}).get("level")
            rows.append({
                "user_id": str(member.get("user")),
                "name": discord.utils.escape_markdown(str(user.get("username") or tr("common.unknown"))),
                # leveling.level, not the frozen prestigeLevel
                "level": int(level) if _number(level) is not None else None,
                "lifetime_damage": ((user.get("rankings") or {}).get("userDamages") or {}).get("value"),
                "weekly": member.get("weeklyDamagesCount") or 0,
                "economy": is_economy_build(user),
                "pill": self._pill_state(user, now, settings),
                "skills": user.get("skills") or {},
                "last_reset_at": _parse_iso(dates.get("lastSkillsResetAt")),
                "last_help_at": _parse_iso(dates.get("lastHelpAskedAt")),
                "last_seen_at": _parse_iso(dates.get("lastConnectionAt")),
                "wealth": fight_wealth(user),
            })
        missing = len(members) - len(rows)
        # biggest hitters first, so the most impactful names are never cut from a list
        rows.sort(key=lambda row: row["weekly"], reverse=True)
        fighters = [row for row in rows if row["economy"] is False]

        # stored history (pills, levels, today's regen losses) and the fighters' daily damage
        today = now.date()
        day_key = today.isoformat()
        state, regen, histories = await asyncio.gather(
            self._read_state(STATE_NAMESPACE, mu_id),
            self._read_state(REGEN_NAMESPACE, mu_id),
            warera.game.get_ranking_histories([row["user_id"] for row in fighters], "userDamages", DAMAGE_HISTORY_RANGE),
        )
        last_report_at = _parse_iso((state or {}).get("last_report_at"))
        # a pill counts for the report day when taken after the previous report (at most 24h back)
        pill_since = max(last_report_at or now - timedelta(hours=24), now - timedelta(hours=24))
        for row in fighters:
            row["pilled"] = bool(row["pill"]["pilled_at"] and row["pill"]["pilled_at"] > pill_since)
            stored = dict(((state or {}).get("players") or {}).get(row["user_id"]) or {})
            stored[day_key] = {"pill": row["pilled"] or bool((stored.get(day_key) or {}).get("pill")), "level": row["level"]}
            row["history"] = stored
            row["damages"] = daily_damages(histories.get(row["user_id"]), row["lifetime_damage"], today)

        # pills
        pilled_today = [row for row in fighters if row["pill"]["pilled_at"] and row["pill"]["pilled_at"] >= day_start]
        buffed = [row for row in pilled_today if row["pill"]["phase"] == "buff"]
        no_pill = [row for row in fighters if row["pill"]["phase"] is None]
        # still in the debuff of a pill taken before today (only when the report runs early in the day)
        cooling_down = [row for row in fighters if row["pill"]["phase"] == "debuff" and row not in pilled_today]

        # skill resets in the last 24h, for all members
        reskilled = sorted(
            (row for row in rows if row["last_reset_at"] and row["last_reset_at"] >= now - RESKILL_WINDOW),
            key=lambda row: row["last_reset_at"],
        )

        # MU orders on active battles
        orders = [
            (battle, side)
            for battle in battles or []
            for side in ("attacker", "defender")
            if mu_id in [str(item) for item in ((battle.get(side) or {}).get("muOrders") or [])]
        ]

        no_help = [row for row in fighters if not row["last_help_at"] or row["last_help_at"] < day_start]
        # regen is lost while a bar is full; it only counts during an active pill buff
        # (without a pill or in debuff the fighter is not expected to be spending it)
        full_bars = []
        for row in fighters:
            if row["pill"]["phase"] != "buff":
                continue
            bars = [
                label for skill, label in (("health", tr("mu_daily.bar_health")), ("hunger", tr("mu_daily.bar_hunger")))
                if (row["skills"].get(skill) or {}).get("total")
                and (row["skills"][skill].get("currentBarValue") or 0) >= row["skills"][skill]["total"]
            ]
            if bars:
                full_bars.append((row, bars))
        # regen lost today as added up by mu_regen_sample; without that record, the full bars above are shown
        regen_today = regen if isinstance(regen, dict) and regen.get("day") == day_key else None
        regen_rows = []
        if regen_today:
            losses = regen_today.get("regen_lost") or {}
            for row in fighters:
                lost = {bar: _number((losses.get(row["user_id"]) or {}).get(bar)) or 0.0 for bar in REGEN_BARS}
                if any(lost.values()):
                    regen_rows.append((row, lost))
            regen_rows.sort(key=lambda item: sum(item[1].values()), reverse=True)
        # longest offline first
        offline = sorted(
            (row for row in rows if row["last_seen_at"] and now - row["last_seen_at"] >= OFFLINE_AFTER),
            key=lambda row: row["last_seen_at"],
        )
        no_damage = [row for row in fighters if not row["weekly"] and row not in offline]

        # damage today, the MU's last days, drop-offs and 0-damage streaks (fighters only)
        today_damage = {row["user_id"]: row["damages"].get(day_key) for row in fighters}
        known_today = [row for row in fighters if today_damage[row["user_id"]] is not None]
        trend_days = [(today - timedelta(days=offset)).isoformat() for offset in reversed(range(TREND_DAYS))]
        drop_offs = []
        no_damage_streaks = []
        for row in known_today:
            value = today_damage[row["user_id"]]
            if value > 0:
                before = [row["damages"].get((today - timedelta(days=offset)).isoformat()) for offset in range(1, TREND_DAYS + 1)]
                before = [item for item in before if item is not None]
                average = sum(before) / len(before) if before else 0
                if len(before) >= DROP_OFF_MIN_DAYS and average >= DROP_OFF_MIN_AVERAGE and value < average * DROP_OFF_SHARE:
                    drop_offs.append((row, value, average))
            else:
                streak, open_ended = no_damage_streak(row["damages"], today)
                if streak >= NO_DAMAGE_STREAK_MIN:
                    no_damage_streaks.append((row, streak, open_ended))
        drop_offs.sort(key=lambda item: item[1] / item[2])
        no_damage_streaks.sort(key=lambda item: item[1], reverse=True)

        # levels and level-ups since the last stored day
        leveled = [row for row in fighters if row["level"] is not None]
        level_ups = []
        for row in leveled:
            earlier = [day for day, record in row["history"].items() if day < day_key and (record or {}).get("level") is not None]
            if earlier and row["level"] > row["history"][max(earlier)]["level"]:
                level_ups.append(row)

        # days without a pill, once there is more than today's record
        pill_misses = []
        if any(len(row["history"]) > 1 for row in fighters):
            for row in fighters:
                stats = pill_history(row["history"], today)
                if stats["missed"]:
                    pill_misses.append((row, stats))
            pill_misses.sort(key=lambda item: (item[1]["streak"], item[1]["missed"]), reverse=True)

        # fight wealth (all wealth but companies) shows how long members can keep paying for fighting
        wealthy = sorted((row for row in rows if row["wealth"]), key=lambda row: row["wealth"]["total"], reverse=True)
        by_tier = {
            tier: [row for row in wealthy if fight_wealth_tier(row["wealth"]["total"]) == tier]
            for tier, _ in FIGHT_WEALTH_TIERS
        }
        poorest_tier = FIGHT_WEALTH_TIERS[-1][0]
        poor_fighters = [row for row in by_tier[poorest_tier] if row["economy"] is False]

        # EET or EEST for Europe/Bucharest, depending on daylight saving time
        tz_name = to_local(now).tzname()

        # topics in report order; each is a list of (name, value, inline) fields that stays in one embed when it fits
        pills_text = tr(
            "mu_daily.pills_value",
            buffed=len(buffed),
            pilled_earlier=len(pilled_today) - len(buffed),
            no_pill=len(no_pill),
        )
        if cooling_down:
            pills_text += "\n" + tr("mu_daily.pills_cooling_down", count=len(cooling_down))
        pills = [(tr("mu_daily.pills_title", fighters=len(fighters)), pills_text, False)]
        if no_pill:
            pills.append((
                tr("mu_daily.no_pill_title", count=len(no_pill)),
                self._name_list([f"{row['name']} ({_fmt_short(row['weekly'])})" for row in no_pill], tr),
                False,
            ))
        if pilled_today:
            pills.append((
                tr("mu_daily.pill_times_title", tz=tz_name),
                _hour_buckets([row["pill"]["pilled_at"] for row in pilled_today], tr),
                True,
            ))
        if fighters:
            pills.append((
                tr("mu_daily.next_pill_title", tz=tz_name),
                _hour_buckets([row["pill"]["ready_at"] for row in fighters], tr, now),
                True,
            ))
        if pill_misses:
            pills.append((
                tr("mu_daily.pill_history_title", days=PILL_WEEK_DAYS, count=len(pill_misses)),
                self._name_list(
                    [
                        tr(
                            "mu_daily.pill_history_line" if stats["streak"] else "mu_daily.pill_history_week_line",
                            name=row["name"],
                            missed=stats["missed"],
                            days=stats["known"],
                            streak=stats["streak"],
                        )
                        for row, stats in pill_misses
                    ],
                    tr,
                    separator="\n",
                ),
                False,
            ))

        damage = []
        if fighters:
            damage.append((
                tr("mu_daily.damage_title", fighters=len(fighters)),
                self._damage_text(fighters, known_today, today_damage, trend_days, tr),
                False,
            ))
        if drop_offs:
            damage.append((
                tr("mu_daily.drop_offs_title", count=len(drop_offs)),
                self._name_list(
                    [
                        tr("mu_daily.drop_off_line", name=row["name"], today=_fmt_short(value), average=_fmt_short(average))
                        for row, value, average in drop_offs
                    ],
                    tr,
                ),
                False,
            ))
        if no_damage_streaks:
            damage.append((
                tr("mu_daily.no_damage_streaks_title", count=len(no_damage_streaks)),
                self._name_list(
                    [
                        tr(
                            "mu_daily.no_damage_streak_open_line" if open_ended else "mu_daily.no_damage_streak_line",
                            name=row["name"],
                            days=streak,
                        )
                        for row, streak, open_ended in no_damage_streaks
                    ],
                    tr,
                ),
                False,
            ))

        levels = []
        if leveled:
            values = [row["level"] for row in leveled]
            lowest, highest = min(values), max(values)
            levels.append((
                tr("mu_daily.levels_title", fighters=len(leveled)),
                tr(
                    "mu_daily.levels_value",
                    average=f"{sum(values) / len(values):.1f}",
                    lowest=lowest,
                    lowest_names=_with_names([row for row in leveled if row["level"] == lowest]),
                    highest=highest,
                    highest_names=_with_names([row for row in leveled if row["level"] == highest]),
                ),
                False,
            ))
        if level_ups:
            levels.append((
                tr("mu_daily.level_ups_title", count=len(level_ups)),
                self._name_list([tr("mu_daily.level_up_line", name=row["name"], level=row["level"]) for row in level_ups], tr),
                False,
            ))

        orders_and_skills = [(tr("mu_daily.orders_title"), self._orders_text(orders, battles, country_names, tr), False)]
        if reskilled:
            lines = [
                tr(
                    "mu_daily.reskill_line",
                    name=row["name"],
                    build=tr("mu_daily.build_economy") if row["economy"] else tr("mu_daily.build_fight"),
                    next_reset=tr.strftime(
                        to_local(row["last_reset_at"] + settings["reset_cooldown"]), tr("mu_daily.datetime_format")
                    ),
                )
                for row in reskilled
            ]
            orders_and_skills.append((
                tr("mu_daily.reskills_title", count=len(reskilled)),
                self._name_list(lines, tr, separator="\n"),
                False,
            ))

        wealth = []
        if wealthy:
            totals = [row["wealth"]["total"] for row in wealthy]
            summary = tr("mu_daily.wealth_value", total=_fmt_short(sum(totals)), median=_fmt_short(median(totals)))
            summary += "\n" + _wealth_tier_counts(by_tier, tr)
            if len(wealthy) < len(rows):
                summary += "\n" + tr("mu_daily.wealth_unknown", count=len(rows) - len(wealthy))
            wealth.append((tr("mu_daily.wealth_title"), summary, False))
            for tier, tier_rows in by_tier.items():
                if tier_rows:
                    wealth.append((
                        f"{_wealth_tier_label(tier, tr)} ({len(tier_rows)})",
                        self._name_list(
                            [f"{row['name']} ({_fmt_short(row['wealth']['total'])})" for row in tier_rows],
                            tr,
                            limit=FIGHT_WEALTH_SHOWN,
                        ),
                        False,
                    ))

        tips = self._insights(
            fighters, no_pill, pilled_today, reskilled, orders, battles, no_help, poor_fighters, now, settings, tr
        )
        advice = [(tr("mu_daily.tips_title"), "\n".join(f"• {tip}" for tip in tips), False)] if tips else []

        readiness = []
        if no_help:
            readiness.append((
                tr("mu_daily.no_help_title", count=len(no_help)),
                self._name_list([row["name"] for row in no_help], tr),
                False,
            ))
        if regen_today is not None:
            if regen_rows:
                labels = {"health": tr("mu_daily.bar_health"), "hunger": tr("mu_daily.bar_hunger")}

                def bars_text(lost: dict[str, float]) -> str:
                    return " · ".join(f"{labels[bar]} {_fmt_bar(lost[bar])}" for bar in REGEN_BARS if lost[bar])

                totals = {bar: sum(lost[bar] for _, lost in regen_rows) for bar in REGEN_BARS}
                lines = [tr("mu_daily.regen_lost_total", bars=bars_text(totals))]
                lines += [tr("mu_daily.regen_lost_line", name=row["name"], bars=bars_text(lost)) for row, lost in regen_rows]
                readiness.append((
                    tr("mu_daily.regen_lost_title", count=len(regen_rows), checks=len(regen_today.get("ticks") or [])),
                    self._name_list(lines, tr, separator="\n", limit=NAMES_SHOWN + 1),
                    False,
                ))
            else:
                # says how many ticks were checked, so "nothing lost" can't be mistaken for "not sampled"
                readiness.append((
                    tr("mu_daily.regen_lost_title", count=0, checks=len(regen_today.get("ticks") or [])),
                    tr("mu_daily.regen_lost_none"),
                    False,
                ))
        elif full_bars:
            readiness.append((
                tr("mu_daily.full_bars_title", count=len(full_bars)),
                self._name_list([f"{row['name']} ({', '.join(bars)})" for row, bars in full_bars], tr),
                False,
            ))
        quiet = [tr("mu_daily.quiet_offline", name=row["name"], days=(now - row["last_seen_at"]).days) for row in offline]
        quiet += [tr("mu_daily.quiet_no_damage", name=row["name"]) for row in no_damage]
        if quiet:
            readiness.append((tr("mu_daily.quiet_title", count=len(quiet)), self._name_list(quiet, tr), False))

        days = (now - _week_start(now)).days + 1
        # the game day is the UTC date; its reset is shown in local time
        next_reset = to_local(day_start + timedelta(days=1))
        description = tr(
            "mu_daily.description_day",
            day=tr.strftime(now, tr("mu_daily.date_format")),
            reset=f"{next_reset:%H:%M}",
            tz=tz_name,
        ) + "\n" + tr("mu_daily.description_week", damage=_fmt_short(weekly_damage))
        if weekly.get("rank"):
            description += " · " + tr("mu_daily.description_rank", rank=weekly["rank"])
        description += (
            " · " + tr("mu_daily.description_per_day", damage=_fmt_short(weekly_damage / days)) + "\n"
            + tr(
                "mu_daily.description_members",
                fighters=len(fighters),
                economy=len(rows) - len(fighters),
                members=len(members),
            )
        )
        footer = tr("mu_daily.footer")
        if missing:
            footer = tr("mu_daily.footer_missing", count=missing) + " · " + footer

        author = tr("mu_daily.author", mu=mu_name)
        icon_url = military_unit.get("avatarUrl") or None
        pages = self._paginate(
            [pills, damage, levels, orders_and_skills, advice, readiness, wealth], author, description, footer
        )
        embeds = []
        for index, fields in enumerate(pages):
            embed = discord.Embed(
                description=description if index == 0 else None,
                color=discord.Color.blue(),
                timestamp=now if index == len(pages) - 1 else None,
            )
            embed.set_author(name=author + (f" ({index + 1}/{len(pages)})" if len(pages) > 1 else ""), icon_url=icon_url)
            for name, value, inline in fields:
                embed.add_field(name=name, value=_truncate(value) or "—", inline=inline)
            if index == len(pages) - 1:
                embed.set_footer(text=footer)
            embeds.append(embed)
        if len(embeds) > 1:
            logger.info("Daily report for MU %s split into %d embeds", mu_name, len(embeds))
        await self._save_history(mu_id, fighters, {str(member.get("user")) for member in members}, now)
        return embeds

    async def _read_state(self, namespace: str, mu_id: str) -> dict | None:
        """The MU's bot_state record in `namespace`, or None when it is missing or could not be read (logged)."""
        try:
            return await asyncio.to_thread(get_state, namespace, mu_id)
        except Exception:
            logger.exception("Could not read the %s state of MU %s", namespace, mu_id)
            return None

    async def _save_history(self, mu_id: str, fighters: list[dict], member_ids: set[str], now: datetime) -> None:
        """Merge this report's pill and level per fighter into ``mu_daily/<mu_id>`` and stamp the report time.

        The record is read again under the lock, so a report run next to another loses nothing: a day's pill
        stays True once any run saw it. Players no longer among `member_ids` (every MU member, including
        those whose user failed to load) and days older than HISTORY_DAYS are dropped. A failed read or
        write is logged and leaves the stored record as it was.
        """
        day_key = now.date().isoformat()
        oldest = (now.date() - timedelta(days=HISTORY_DAYS - 1)).isoformat()
        async with self._state_lock:
            try:
                state = await asyncio.to_thread(get_state, STATE_NAMESPACE, mu_id) or {}
                players = state.get("players") or {}
                for row in fighters:
                    days = players.setdefault(row["user_id"], {})
                    pilled = row["pilled"] or bool((days.get(day_key) or {}).get("pill"))
                    days[day_key] = {"pill": pilled, "level": row["level"]}
                players = {
                    user_id: {day: record for day, record in days.items() if day >= oldest}
                    for user_id, days in players.items()
                    if user_id in member_ids
                }
                record = {
                    "v": STATE_VERSION,
                    "last_report_at": now.isoformat(),
                    "players": {user_id: days for user_id, days in players.items() if days},
                }
                await asyncio.to_thread(save_state, STATE_NAMESPACE, mu_id, record)
            except Exception:
                logger.exception("Could not save the daily report history of MU %s", mu_id)

    def _damage_text(
        self,
        fighters: list[dict],
        known_today: list[dict],
        today_damage: dict[str, float | None],
        trend_days: list[str],
        tr: Translator,
    ) -> str:
        """Build the damage-today field of the report.

        Shows the fighters' total today vs yesterday and over the last TREND_DAYS days, the highest and
        lowest non-zero hitter, how many dealt 0 and how many have no known damage today. A day total
        that misses some fighters (no snapshot for them that day) is marked ``~``, one with no known
        value ``?``.
        """
        if not known_today:
            return tr("common.unavailable")

        def day_total(day: str) -> tuple[float | None, bool]:
            values = [row["damages"].get(day) for row in fighters]
            known = [value for value in values if value is not None]
            return (sum(known) if known else None), len(known) < len(values)

        def shown(total: float | None, partial: bool) -> str:
            if total is None:
                return "?"
            return ("~" if partial else "") + _fmt_short(total)

        totals = [day_total(day) for day in trend_days]
        (today_total, today_partial), (yesterday_total, yesterday_partial) = totals[-1], totals[-2]
        # no % change against a partial yesterday: its smaller base would inflate the change
        if yesterday_total and not yesterday_partial:
            change = (today_total - yesterday_total) / yesterday_total * 100
            lines = [tr(
                "mu_daily.damage_total",
                today=shown(today_total, today_partial),
                yesterday=shown(yesterday_total, yesterday_partial),
                change=f"{'▲' if change >= 0 else '▼'}{abs(change):.0f}%",
            )]
        else:
            lines = [tr("mu_daily.damage_total_today", today=shown(today_total, today_partial))]
        trend = [shown(total, partial) for total, partial in totals]
        trend[-1] = f"**{trend[-1]}**"
        lines.append(tr("mu_daily.damage_trend", days=len(trend_days), trend=" · ".join(trend)))
        hitters = sorted(
            (row for row in known_today if today_damage[row["user_id"]] > 0),
            key=lambda row: today_damage[row["user_id"]],
            reverse=True,
        )
        if hitters:
            top = hitters[0]
            lines.append(tr("mu_daily.damage_highest", name=top["name"], damage=_fmt_short(today_damage[top["user_id"]])))
        if len(hitters) > 1:
            low = hitters[-1]
            lines.append(tr("mu_daily.damage_lowest", name=low["name"], damage=_fmt_short(today_damage[low["user_id"]])))
        lines.append(tr("mu_daily.damage_zero", count=len(known_today) - len(hitters)))
        if len(known_today) < len(fighters):
            lines.append(tr("mu_daily.damage_unknown", count=len(fighters) - len(known_today)))
        return "\n".join(lines)

    def _paginate(
        self,
        topics: list[list[tuple[str, str, bool]]],
        author: str,
        description: str,
        footer: str,
    ) -> list[list[tuple[str, str, bool]]]:
        """Split the topics' fields into pages that each fit in EMBED_TOTAL_LIMIT characters.

        A topic moves to a new page when it does not fit on the current one; only a topic too big for a
        page of its own is split between pages.
        """

        def fits(fields: list[tuple[str, str, bool]], first: bool) -> bool:
            # measured with the description on the first page, and the footer and a page counter on every page
            embed = discord.Embed(description=description if first else None)
            embed.set_author(name=author + " (10/10)")
            for name, value, inline in fields:
                embed.add_field(name=name, value=_truncate(value) or "—", inline=inline)
            embed.set_footer(text=footer)
            return len(embed) <= EMBED_TOTAL_LIMIT

        pages: list[list[tuple[str, str, bool]]] = [[]]
        for topic in topics:
            if not topic:
                continue
            if fits(pages[-1] + topic, first=len(pages) == 1):
                pages[-1] += topic
            elif pages[-1] and fits(topic, first=False):
                pages.append(list(topic))
            else:
                for field in topic:
                    if pages[-1] and not fits(pages[-1] + [field], first=len(pages) == 1):
                        pages.append([])
                    pages[-1].append(field)
        return pages

    def _messages(self, embeds: list[discord.Embed]) -> list[list[discord.Embed]]:
        """Group the embeds into as few messages as Discord's per-message limits allow."""
        messages: list[list[discord.Embed]] = []
        for embed in embeds:
            if (
                messages
                and len(messages[-1]) < MESSAGE_EMBED_LIMIT
                and sum(len(item) for item in messages[-1]) + len(embed) <= MESSAGE_TOTAL_LIMIT
            ):
                messages[-1].append(embed)
            else:
                messages.append([embed])
        return messages

    def _name_list(self, entries: list[str], tr: Translator, separator: str = ", ", limit: int = NAMES_SHOWN) -> str:
        """The first `limit` entries joined by `separator`, plus "and N more" for the rest."""
        shown = separator.join(entries[:limit])
        if len(entries) > limit:
            shown += separator + tr("mu_daily.and_more", count=len(entries) - limit)
        return shown

    def _orders_text(
        self, orders: list[tuple[dict, str]], battles: list[dict] | None, country_names: dict[str, str], tr: Translator
    ) -> str:
        if battles is None:
            return tr("common.unavailable")
        if not orders:
            return tr("mu_daily.no_order")
        unknown = tr("common.unknown")
        lines = []
        for battle, side in orders[:ORDERS_SHOWN]:
            attacker = str((battle.get("attacker") or {}).get("country") or "")
            defender = str((battle.get("defender") or {}).get("country") or "")
            # tournament battles have no side country
            if attacker and defender:
                title = (
                    f"{country_with_flag(country_names.get(attacker), left=True, unknown=unknown)} vs "
                    f"{country_with_flag(country_names.get(defender), left=False, unknown=unknown)}"
                )
                fighting_for = country_with_flag(
                    country_names.get(attacker if side == "attacker" else defender), left=True, unknown=unknown
                )
            else:
                title, fighting_for = tr("common.tournament_battle"), tr(f"common.side.{side}")
            lines.append(tr("mu_daily.order_line", title=title, link=BATTLE_LINK.format(battle.get("_id")), side=fighting_for))
        if len(orders) > ORDERS_SHOWN:
            lines.append(tr("mu_daily.and_more", count=len(orders) - ORDERS_SHOWN))
        return "\n".join(lines)

    def _insights(
        self,
        fighters: list[dict],
        no_pill: list[dict],
        pilled_today: list[dict],
        reskilled: list[dict],
        orders: list[tuple[dict, str]],
        battles: list[dict] | None,
        no_help: list[dict],
        poor_fighters: list[dict],
        now: datetime,
        settings: dict,
        tr: Translator,
    ) -> list[str]:
        """Short advice for tomorrow; `poor_fighters` are fighters in the lowest fight wealth tier."""
        tips = []
        if battles is not None and not orders:
            tips.append(tr("mu_daily.tip_no_order"))
        elif orders and no_pill:
            tips.append(tr("mu_daily.tip_no_pill", count=len(no_pill)))
        if len(fighters) >= 3:
            # earliest time by which most fighters can pill: a natural shared pill window
            ready = sorted(row["pill"]["ready_at"] for row in fighters)
            needed = math.ceil(len(ready) * SHARED_WINDOW_PERCENT / 100)
            ready_at = ready[needed - 1]
            if ready_at > now:
                ready_at = to_local(ready_at)
                start = ready_at.replace(minute=0, second=0, microsecond=0)
                if start < ready_at:
                    start += timedelta(hours=1)
                tips.append(
                    tr("mu_daily.tip_shared_window", needed=needed, total=len(ready), hour=f"{start:%H}", tz=start.tzname())
                )
            spread = {row["pill"]["pilled_at"].hour for row in pilled_today}
            if len(spread) >= 4:
                tips.append(tr("mu_daily.tip_spread", hours=len(spread)))
        to_economy = [row for row in reskilled if row["economy"]]
        if to_economy:
            back_at = min(row["last_reset_at"] for row in to_economy) + settings["reset_cooldown"]
            tips.append(
                tr("mu_daily.tip_to_economy", count=len(to_economy), date=tr.strftime(to_local(back_at), tr("mu_daily.date_short_format")))
            )
        if no_help:
            tips.append(tr("mu_daily.tip_no_help", count=len(no_help)))
        if poor_fighters:
            tips.append(tr(
                "mu_daily.tip_poor_fighters",
                count=len(poor_fighters),
                tier=tr(f"fight_wealth.tier.{FIGHT_WEALTH_TIERS[-1][0]}"),
                threshold=_fmt_threshold(FIGHT_WEALTH_TIERS[-2][1]),
            ))
        return tips


async def setup(bot: commands.Bot):
    await bot.add_cog(MilitaryUnitDailyReportJob(bot))
