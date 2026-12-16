"""Government rankings: the Romanian government's weekly and monthly top articles, built from the API.

Shortly before the weekly reset (Sunday) and the monthly reset (the last day of the month), a job posts
ready-to-paste articles as .html files (utils.htmlify, WarEra's article format) in the government rankings thread (config.json channels.government_rankings), in the layout of
the government's articles of 2026-10-05 (weekly) and 2026-10-06 ("TOP LUNA SEPTEMBRIE", monthly; the monthly report
has no diaspora article, user decision 2026-11-04):

- the Romania top (Romanian citizens only, players only since 2026-12-14): the top DAMAGE_TOP damage dealers and
  the top DONATION_TOP donors to Romania per level bracket (brackets back since 2026-12-14, extended to level 70
  for Mastery; user decisions), the "Built Different" fighter who donated the most, the period's top bounty
  earners, the richest citizens, the most profitable companies of the citizens and, weekly only, the players on a
  league podium (1st-3rd of their weekly damage league group). Top Prestige was dropped when Mastery replaced
  Prestige (2026-12-06), and its replacement, a list of every player past level 50, was dropped as too long (user
  decision 2026-12-14);
- the diaspora top: Romanians who are not Romanian citizens, i.e. the server's Citizen/Newbie members and the
  members of the configured MUs with another citizenship, with the same sections except Built Different, each
  player's citizenship next to their name;
- the MU top (weekly only): the configured MUs (config.json military_units; other MUs are left out, user decision
  2026-12-14), Romanian and diaspora together: their league division and members, the week's damage, bounty and
  mercenary contract earnings, their league standing (promotion or demotion) and the league money of their best
  paid members.

Weekly damage and wealth come from Romania's pages of the weeklyUserDamages and userWealth rankings
(ranking.getRankingPage), the diaspora's from their users' `rankings`, read before the battle sync, like every
league and MU value (the reset at Monday 00:00 UTC clears them). The API has no monthly damage or bounty ranking, so
the monthly article sums every battle that ended in the month (battleRanking damage per player; user decision
2026-11-04), and both reports read bounty per ended battle (money ranking, then the earners' loot summaries).
A tracker reads newly ended battles every 15 minutes into an in-memory cache, so a report only fetches what is
left; after a restart the tracker catches up, or the report reads the rest itself.

Since 2026-12-16 the articles follow the government's illustrated layout (its articles of 2026-12-14): no text
title, a banner on top of each article, an image heading each section, each level bracket, podium place, MU league
tier and MU division between its banner and a closing image, colored badges for the MU league moves and a footer
image. Every image URL comes from config.json gov_article_images (user decision); a missing one falls back to the
earlier text heading. The old titles only name the .html files, in ASCII (article_filename; user decision).
"""
import asyncio
import io
import logging
import re
import time
import unicodedata
from datetime import datetime, time as dt_time, timedelta, timezone

import discord
from discord.ext import commands, tasks

from cogs.commands.mu_positions import _unicode_flag
from config import config, task_interval
from utils.api import warera
from utils.common import get_government_rankings_channel, to_local
from utils.computational import fight_percent, is_economy_build
from utils.db import get_api_ids_by_discord_id
from utils.htmlify import RULE, badge, bold, convert as htmlify, image, numbered
from utils.i18n import Translator

logger = logging.getLogger(__name__)

# the weekly rankings reset on Monday 00:00 UTC (gameConfig.getDates().weeklyMissionRegenAt) and the monthly missions
# on the 1st 00:00 UTC (monthlyMissionRegenAt), so each article is built REPORT_LEAD before its reset; battles that
# end in those last minutes count in the next period
REPORT_LEAD = timedelta(minutes=12)
REPORT_TIME = dt_time(hour=23, minute=48, tzinfo=timezone.utc)
SUNDAY = 6
COUNTRY_NAME = "Romania"
# the article is Romanian government content pasted into the game, whatever the server language
ARTICLE_LANGUAGE = "ro"
USER_URL = "https://app.warera.io/user/{}"
MU_URL = "https://app.warera.io/mu/{}"
# damage and donations: the top DAMAGE_TOP / DONATION_TOP of each level bracket, as in the 2026-10-05 article
DAMAGE_TOP = 5
DONATION_TOP = 3
BOUNTY_TOP = 10
WEALTH_TOP = 10
COMPANY_TOP = 10
# the MU article's league money shows this many best-paid members of each MU
MU_LEAGUE_MEMBERS_TOP = 3
# (first level, last level or None for no cap, bracket label key): the 2026-10-05 article's brackets (it wrote "45+"
# after "41-45", read as 46+ so that no level is in two brackets), with the last one split into 46-50, 51-60 and
# 61-70 for the Mastery levels (user decision 2026-12-14; 70 is the maximum level since v0.28.6)
DAMAGE_BRACKETS = (
    (6, 15, "wannabes"),
    (16, 20, "sweaty_beginners"),
    (21, 25, "tryhards"),
    (26, 30, "damage_addicts"),
    (31, 35, "certified_menaces"),
    (36, 40, "no_grass_touched"),
    (41, 45, "war_machines"),
    (46, 50, "nuclear_arsenal"),
    (51, 60, "mastery_grinders"),
    (61, 70, "final_bosses"),
)
DONATION_BRACKETS = (
    (1, 15, "pocket_money"),
    (16, 30, "tax_evaders"),
    (31, 40, "big_spenders"),
    (41, 50, "sugar_daddies"),
    (51, 60, "central_bankers"),
    (61, 70, "oligarchs"),
)
# one bracket holding every level, for the tops without level brackets (missing_that_matter takes brackets)
ALL_LEVELS = ((0, None, None),)
# podium places of a weekly league group shown in the articles, and their label keys (gov_weekly_ranking.podium_places)
PODIUM_PLACES = 3
PODIUM_PLACE_KEYS = ("first", "second", "third")
# MU league divisions, 0-based from the lowest (muLeague.getMuLeague rows[].division, mu.leagueDivision)
MU_DIVISIONS = tuple(
    f"{tier} {step}" for tier in ("Bronze", "Silver", "Gold", "Platinum", "Diamond") for step in ("III", "II", "I")
) + ("Master",)
# the MU league tiers, highest first: the first word of a MU_DIVISIONS name, and the keys of
# config.json gov_article_images.mu_leagues
MU_TIERS = ("Master", "Diamond", "Platinum", "Gold", "Silver", "Bronze")
# the badge color (utils.htmlify.badge) of each MU league move (muLeague row `move`)
MOVE_BADGES = {"up": "green", "stay": "gray", "down": "red"}
# rankingSnapshot.getHistory range read for the MU article's weekly deltas: the base day is up to 7 days back,
# the edge of "7d", so a longer range costs nothing more and can't miss it
HISTORY_RANGE = "30d"

BATTLES_PER_STEP = 30
# battles last at most ~1 day and are listed newest-created first, so a battle that ended in a window was
# created at most this long before the window started
BATTLE_MAX_AGE = timedelta(days=2)
# the tracker stops retrying a battle whose money ranking failed this many times; the Sunday report retries it once
MAX_BATTLE_ATTEMPTS = 4
# Romanian and diaspora ids are re-read this often by the tracker; the report always reads them fresh
PLAYER_SETS_TTL = 3600.0
# loot summaries are read in chunks of this many (battle, player) pairs, so a cancelled sync keeps the chunks
# already read; a tracker run reads at most TRACKER_MAX_PAIRS of them, the report all that are left
SUMMARY_CHUNK = 200
TRACKER_MAX_PAIRS = 1000
# the Sunday report waits at most this long for the remaining battles, then posts with a warning
BOUNTY_SYNC_TIMEOUT = 480.0
# a cold month (after a restart) is ~1,250 battles, read in ~3 minutes [observed 2026-11-04]; nothing the monthly
# report reads is reset-sensitive (battles count by end time, donations from the window start), so it waits longer
MONTH_SYNC_TIMEOUT = 900.0
# tracker steps per run: 2 x 30 battles every 15 minutes (~41 battles end per day) catch up a month in ~5 hours
TRACKER_STEPS = 2
# locale namespaces: shared strings always come from WEEKLY_TEXTS, the period-specific ones (PERIOD_KEYS) from the
# article's own namespace
WEEKLY_TEXTS = "gov_weekly_ranking"
MONTHLY_TEXTS = "gov_monthly_ranking"
MU_TEXTS = "gov_mu_ranking"


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def week_start(now: datetime) -> datetime:
    """Monday 00:00 UTC of the game week that contains `now`."""
    now = now.astimezone(timezone.utc)
    monday = now - timedelta(days=now.weekday())
    return monday.replace(hour=0, minute=0, second=0, microsecond=0)


def bounty_window_start(now: datetime) -> datetime:
    """Start of the bounty window that contains `now`: the previous Sunday report's cut-off (Monday - REPORT_LEAD).

    A battle's bounty counts in the week the battle ends (user decision, 2026-11-03), and each report counts the
    battles that ended up to its own cut-off, so a battle ending between 23:48 and 00:00 goes to the next week.
    """
    return week_start(now + REPORT_LEAD) - REPORT_LEAD


def month_start(now: datetime) -> datetime:
    """The 1st 00:00 UTC of the month that contains `now`."""
    return now.astimezone(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def next_month(start: datetime) -> datetime:
    """The 1st 00:00 UTC of the month after the one that starts at `start`."""
    return (start + timedelta(days=32)).replace(day=1)


def month_window_start(now: datetime) -> datetime:
    """Start of the monthly battle window that contains `now`: the previous monthly report's cut-off.

    Like bounty_window_start, a battle counts in the month it ends, up to each report's cut-off (1st - REPORT_LEAD).
    """
    return month_start(now + REPORT_LEAD) - REPORT_LEAD


def battles_in_window(battles: list[dict], start: datetime, end: datetime) -> list[dict]:
    """The ended battles whose endedAt is in [start, end)."""
    start_iso, end_iso = _iso(start), _iso(end)
    return [
        battle for battle in battles
        if battle.get("_id") and isinstance(battle.get("endedAt"), str) and start_iso <= battle["endedAt"] < end_iso
    ]


def user_level(user: dict | None) -> int | None:
    """The user's current level, or None when it is unknown."""
    level = ((user or {}).get("leveling") or {}).get("level")
    return level if isinstance(level, int) and not isinstance(level, bool) else None


def country_flag(country: dict | None) -> str:
    """The Unicode flag of a country object, or "" when its code is unknown.

    United Korea ("kp") gets the South Korean flag, the project's choice in utils.common.COUNTRY_FLAGS.
    """
    code = (country or {}).get("code")
    return _unicode_flag("kr" if code == "kp" else code) or ""


def bracket_top(
    values: dict[str, float],
    users: dict[str, dict],
    start: int,
    end: int | None,
    limit: int | None,
) -> list[tuple[str, int, float]]:
    """The `limit` highest positive values (all with None) of players whose level is in [start, end] (end None = no cap).

    Returns (user id, level, value) tuples, highest first; ties are ordered by user id so the article is stable.
    Players missing from `users` (failed to load) are skipped, since their level is unknown.
    """
    entries = []
    for user_id, value in values.items():
        level = user_level(users.get(user_id))
        if level is None or value <= 0 or level < start or (end is not None and level > end):
            continue
        entries.append((user_id, level, value))
    entries.sort(key=lambda entry: (-entry[2], entry[0]))
    return entries[:limit]


def missing_that_matter(
    values: dict[str, float] | None,
    users: dict[str, dict],
    brackets: tuple,
    limit: int,
) -> set[str]:
    """Players missing from `users` whose value could have put them in a shown top.

    Their level is unknown, so a missing player counts when some bracket has a free place or a lowest
    shown value they reach; a missing player who couldn't beat any bracket doesn't change the article.
    """
    if not values:
        return set()
    floors = []
    for start, end, _ in brackets:
        top = bracket_top(values, users, start, end, limit)
        floors.append(top[-1][2] if len(top) == limit else 0)
    lowest = min(floors)
    return {
        user_id for user_id, value in values.items()
        if user_id not in users and value > 0 and value >= lowest
    }


def citizens_only(values: dict[str, float] | None, users: dict[str, dict], country_id: str) -> dict[str, float] | None:
    """`values` without the players whose loaded profile shows another citizenship (user.country).

    Players who failed to load are kept: they never reach a top (their level is unknown), but
    missing_that_matter still has to see them.
    """
    if values is None:
        return None
    return {
        user_id: value for user_id, value in values.items()
        if user_id not in users or users[user_id].get("country") == country_id
    }


def active_since(values: dict[str, float] | None, users: dict[str, dict], since: datetime) -> dict[str, float] | None:
    """`values` without the loaded players whose last connection (dates.lastConnectionAt) is before `since`.

    A player who fought in a period connected during it, and lastConnectionAt only moves forward, so this never
    drops a real value. It drops the stale ones: an inactive player's `rankings.weeklyUserDamages` is never reset
    (Solomonis, last seen 2026-06-06, still showed 37,259 on 2026-11-30 while the official weekly ranking had no
    entry for him). Players who failed to load or have no lastConnectionAt are kept, as in citizens_only.
    """
    if values is None:
        return None
    since_iso = _iso(since)
    return {
        user_id: value for user_id, value in values.items()
        if user_id not in users
        or not isinstance(((users[user_id].get("dates") or {}).get("lastConnectionAt")), str)
        or users[user_id]["dates"]["lastConnectionAt"] >= since_iso
    }


def _active_damages(
    damages: dict[str, float] | None, users: dict[str, dict], since: datetime | None, article: str,
) -> dict[str, float] | None:
    """active_since on an article's damages, logging the players it left out; `since` None keeps every value.

    Drops are expected in the diaspora article (profile values); the Romania one reads the official ranking,
    where the filter is only a safety net.
    """
    if since is None:
        return damages
    active = active_since(damages, users, since)
    if damages is not None and len(active) < len(damages):
        dropped = sorted(
            (users[user_id].get("username") or user_id for user_id in set(damages) - set(active)), key=str.lower,
        )
        logger.info("Government ranking (%s): damage of %d players not connected since %s left out: %s",
                    article, len(dropped), _iso(since), ", ".join(dropped))
    return active


def restrict(values: dict[str, float] | None, people: set[str]) -> dict[str, float] | None:
    """`values` limited to the user ids in `people` (None stays None)."""
    if values is None:
        return None
    return {user_id: value for user_id, value in values.items() if user_id in people}


def country_values(ranking: dict, country_id: str) -> dict[str, float]:
    """{user id: value} of a user ranking's items (weeklyUserDamages, userWealth, ...) whose country is `country_id`."""
    return {
        item["user"]: item.get("value") or 0
        for item in ranking.get("items") or []
        if item.get("country") == country_id and item.get("user")
    }


def as_ranking(items: list[dict] | None) -> dict | None:
    """Ranking entries (warera.game.get_ranking_entries) in the {"items": [...]} shape country_values reads."""
    return {"items": items} if items is not None else None


def user_ranking_values(users: dict[str, dict], ranking_type: str) -> dict[str, float]:
    """{user id: value} of each loaded user's `rankings[ranking_type]` (0 when the user has no such entry)."""
    return {
        user_id: ((user.get("rankings") or {}).get(ranking_type) or {}).get("value") or 0
        for user_id, user in users.items()
    }


def donation_totals(transactions: list[dict], country_id: str, since: datetime) -> dict[str, float]:
    """{donor user id: total donated} for the donations to `country_id` created at or after `since`."""
    since_iso = _iso(since)
    totals: dict[str, float] = {}
    for transaction in transactions:
        money = transaction.get("money")
        donor = transaction.get("buyerId")
        if (
            transaction.get("transactionType") != "donation"
            or transaction.get("sellerCountryId") != country_id
            or not donor
            or not isinstance(money, (int, float))
            or isinstance(money, bool)
            or (transaction.get("createdAt") or "") < since_iso
        ):
            continue
        totals[donor] = totals.get(donor, 0) + money
    return totals


def built_different(donations: dict[str, float], users: dict[str, dict]) -> tuple[str, int, float, float] | None:
    """The fight-build donor (is_economy_build is False) who donated the most this week, or None.

    Returns (user id, level, fight percent, total donated); ties go to the higher fight percent, then the user id.
    """
    candidates = []
    for user_id, total in donations.items():
        user = users.get(user_id)
        level = user_level(user)
        if total <= 0 or level is None or is_economy_build(user) is not False:
            continue
        candidates.append((user_id, level, fight_percent(user), total))
    candidates.sort(key=lambda entry: (-entry[3], -entry[2], entry[0]))
    return candidates[0] if candidates else None


def league_podium(boards: dict[str, dict], people: set[str]) -> dict[int, list[tuple[str, float, float]]]:
    """{place: [(user id, points, prize money)]} of the players in `people` on a weekly league podium.

    `boards` are league.getUserLeague boards (any keys). A player counts once, from any board that lists them,
    when their rank is 1 to PODIUM_PLACES, they are eligible and they scored points; the prize is the place's
    placeRewards money (0 when unknown). Every place is present, each listing the most points first.
    """
    found: dict[str, tuple[int, float, float]] = {}
    for board in boards.values():
        rewards = board.get("placeRewards") or []
        for row in board.get("rows") or []:
            user_id, rank, points = row.get("user"), row.get("rank"), row.get("points") or 0
            if (
                user_id not in people or not isinstance(rank, int) or not 1 <= rank <= PODIUM_PLACES
                or not row.get("isEligible") or points <= 0
            ):
                continue
            reward = rewards[rank - 1] if rank <= len(rewards) else None
            found[user_id] = (rank, points, (reward or {}).get("money") or 0)
    podium: dict[int, list[tuple[str, float, float]]] = {place: [] for place in range(1, PODIUM_PLACES + 1)}
    for user_id, (rank, points, money) in found.items():
        podium[rank].append((user_id, points, money))
    for entries in podium.values():
        entries.sort(key=lambda entry: (-entry[1], entry[0]))
    return podium


def unread_league_players(boards: dict[str, dict], candidates: set[str]) -> int:
    """How many `candidates` have no board in `boards` (keyed by user id) and appear in no loaded board's rows."""
    listed = {row.get("user") for board in boards.values() for row in board.get("rows") or []}
    return sum(1 for user_id in candidates if user_id not in boards and user_id not in listed)


def company_profits(
    rosters: dict[str, dict],
    owners: dict[str, str],
    pp_values: dict[str, float],
) -> list[tuple[str, str, str, float]]:
    """(company id, owner id, item code, estimated profit per day) of the companies with a profit, best first.

    The profit is the roster's hourly production valued at the game's money per production point of its item
    (gameStat.getPpMoneyValueByItem, which already nets out the inputs of processed goods: within a few % of
    (price - inputs) / production points [observed 2026-12-14]), minus the employees' wages and the manager's pay,
    times 24. The owner's own work and the toolboxes employees find are not counted. Companies without an owner in
    `owners` or whose item has no value are left out; ties are ordered by company id.
    """
    entries = []
    for company_id, roster in rosters.items():
        hourly = roster.get("hourly") or {}
        item = hourly.get("itemCode")
        value = pp_values.get(item)
        owner = owners.get(company_id)
        if not owner or not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        hourly_profit = (
            (hourly.get("production") or 0) * value - (hourly.get("wageCost") or 0) - (hourly.get("managerCost") or 0)
        )
        if hourly_profit > 0:
            entries.append((company_id, owner, item, 24 * hourly_profit))
    entries.sort(key=lambda entry: (-entry[3], entry[0]))
    return entries


def division_name(division) -> str | None:
    """The MU league division's name (MU_DIVISIONS) of a 0-based division, or None when it is unknown."""
    if isinstance(division, int) and not isinstance(division, bool) and 0 <= division < len(MU_DIVISIONS):
        return MU_DIVISIONS[division]
    return None


def history_value(history: list[dict] | None, day: str) -> float | None:
    """The `value` of `day` (YYYY-MM-DD) in a rankingSnapshot.getHistory list, or None when that day is missing."""
    for entry in history or []:
        value = entry.get("value")
        if entry.get("day") == day and isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
    return None


def mu_gain(mu: dict, history: list[dict] | None, ranking_type: str, base_day: str) -> float | None:
    """How much the MU's all-time `ranking_type` value (mu.rankings) grew since the end of `base_day`, or None.

    A day's snapshot is the total at its end, so the base day of a week is the Sunday before it. An MU that wasn't
    in the ranking at the base day (an empty history, or one that starts after it) counted 0 then: rankings leave
    out entities at 0, so 6 of 16 configured MUs that never earned contract money had no muMercenaryEarnings entry
    and no history, and one that first earned this week had a live value but no history yet [observed 2026-12-14].
    None when the history could not be read (`history` None), the base day is missing inside the history, or the
    live value is missing while the MU was ranked, so the all-time total is never shown as the week's.
    """
    if history is None:
        return None
    live = ((mu.get("rankings") or {}).get(ranking_type) or {}).get("value")
    if live is None and not history:
        return 0.0
    if not isinstance(live, (int, float)) or isinstance(live, bool):
        return None
    base = history_value(history, base_day)
    if base is None:
        if history and history[0].get("day", "") <= base_day:
            return None
        base = 0
    return max(0.0, live - base)


def mu_league_row(board: dict | None, mu_id: str) -> dict | None:
    """The MU's own row of its muLeague.getMuLeague board, or None when it isn't in the league this week."""
    return next((row for row in (board or {}).get("rows") or [] if row.get("mu") == mu_id), None)


def league_earners(board: dict | None, limit: int) -> list[tuple[str, float]]:
    """(user id, league money) of the `limit` members of an MU league board paid the most (shares), best first."""
    earners = [
        (share["user"], (share.get("reward") or {}).get("money") or 0)
        for share in (board or {}).get("shares") or [] if share.get("user")
    ]
    earners = [entry for entry in earners if entry[1] > 0]
    earners.sort(key=lambda entry: (-entry[1], entry[0]))
    return earners[:limit]


def bounty_totals(
    cache: dict[str, dict],
    battle_ids: list[str],
    people: set[str],
) -> tuple[dict[str, float], int, int]:
    """({user id: bounty}, bounty records, unread battles) for the players in `people` over `battle_ids`.

    `cache` maps a battle id to {"earners": everyone the money ranking paid, "bounty": {user id: bounty}}. A battle
    is unread when its money ranking was never read, or when one of its earners in `people` has no bounty yet.
    """
    totals: dict[str, float] = {}
    records = 0
    for battle_id in battle_ids:
        entry = cache.get(battle_id)
        if entry is None:
            continue
        for user_id in entry["earners"] & people:
            bounty = entry["bounty"].get(user_id) or 0
            if bounty > 0:
                totals[user_id] = totals.get(user_id, 0) + bounty
                records += 1
    return totals, records, len(unread_battles(cache, battle_ids, people))


def unread_battles(cache: dict[str, dict], battle_ids: list[str], people: set[str]) -> set[str]:
    """The battles of `battle_ids` whose bounty is not fully read for `people` (see bounty_totals)."""
    return {
        battle_id for battle_id in battle_ids
        if battle_id not in cache
        or any(user_id not in cache[battle_id]["bounty"] for user_id in cache[battle_id]["earners"] & people)
    }


def bounty_data(
    snapshot: dict | None,
    bounty_span: tuple[datetime, datetime],
    people: set[str],
) -> tuple[dict[str, float] | None, tuple | None, int]:
    """(bounty per player in `people`, the bounty note's (battles, records, start, end), unread battles).

    `snapshot` is a report's copy of the battle cache (GovRankingsJob._snapshot) or None when the battle list could
    not be loaded; `bounty_span` is the (start, end) of its window. Unread battles count a battle once, whether its
    bounty or (monthly) its damage is missing.
    """
    if snapshot is None:
        return None, None, 0
    bounty, records, _ = bounty_totals(snapshot["bounty"], snapshot["ids"], people)
    unread = unread_battles(snapshot["bounty"], snapshot["ids"], people) | snapshot["damage_unread"]
    start, end = bounty_span
    return bounty, (len(snapshot["ids"]), records, start, end), len(unread)


def format_number(value: float) -> str:
    """Thousands-separated number, with up to 2 decimals when it is not whole (1,234 / 12.5)."""
    if float(value).is_integer():
        return f"{int(value):,}"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def article_image(*path: str) -> str | None:
    """The image URL at `path` in config.json gov_article_images (e.g. "sections", "damage"), or None when unset."""
    node = config.get("gov_article_images")
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
    return node if isinstance(node, str) and node else None


def article_filename(title: str, fallback: str) -> str:
    """The ASCII .html file name of an article titled `title` (the titles only name the files since 2026-12-16).

    Diacritics are dropped (Ș → S, Ă → A), characters other than letters, digits, ".", "_" and "-" removed, " - "
    joined to "-" and spaces made "_": "[RO-GOV] TOPUL SĂPTĂMÂNII 14.12 - 20.12" becomes
    "RO-GOV_TOPUL_SAPTAMANII_14.12-20.12.html". `fallback` (no extension) names the file when nothing is left.
    """
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    name = re.sub(r"[^A-Za-z0-9 ._-]", "", ascii_title)
    name = re.sub(r"\s*-\s*", "-", name.strip())
    name = re.sub(r"\s+", "_", name).strip("._-")
    return f"{name or fallback}.html"


def _header_lines(key: str) -> list[str]:
    """An article's top banner (gov_article_images.headers[`key`]) and a blank line, or nothing when it is unset."""
    url = article_image("headers", key)
    return [image(url), ""] if url else []


def _section_lines(tr: Translator, image_key: str, title_key: str) -> list[str]:
    """A section's opening: a rule and its image (gov_article_images.sections[`image_key`]).

    Without the image, the section's text title `title_key`, which utils.htmlify turns into a rule and a heading.
    """
    url = article_image("sections", image_key)
    return [RULE, image(url)] if url else [tr(title_key)]


def _group_lines(banner: str | None, fallback: list[str], body: list[str]) -> list[str]:
    """One group of a section (level bracket, podium place, MU league tier or MU), then a blank line.

    With a `banner` URL the `body` lines go between the banner and the closing image (gov_article_images.group_end,
    left out when unset); without one they follow the `fallback` lines, the group's earlier text heading.
    """
    if banner is None:
        return fallback + body + [""]
    end = article_image("group_end")
    return [image(banner)] + body + ([image(end)] if end else []) + [""]


def _positions(lines: list[str]) -> list[str]:
    """Player entry lines (`- …`, best first) as numbered list items (utils.htmlify.numbered; user decision 2026-12-16).

    The article then shows each player's position instead of a bullet. Only real entries are passed here: the
    nobody and unavailable lines stay bullets.
    """
    return [numbered(line[2:]) if line.startswith("- ") else line for line in lines]


def _entry(tr: Translator, key: str, places: dict[str, str] | None, user_id: str, **values) -> str:
    """A player line: `key`, or `key_abroad` with the player's citizenship when `places` is given."""
    if places is None:
        return tr(f"gov_weekly_ranking.{key}", url=USER_URL.format(user_id), **values)
    return tr(f"gov_weekly_ranking.{key}_abroad", url=USER_URL.format(user_id), place=places.get(user_id, ""), **values)


def _shown_value(value: float) -> str:
    """A top's value as shown: whole like the government's article, but with 2 decimals below 10 (0.46, not 0)."""
    return format_number(round(value) if value >= 10 else round(value, 2))


def _simple_top(
    tr: Translator,
    values: dict[str, float] | None,
    users: dict[str, dict],
    limit: int,
    places: dict[str, str] | None = None,
) -> list[str]:
    """Numbered `url → value` lines of the `limit` highest values (_shown_value), or the nobody/unavailable line."""
    if values is None:
        return [tr("gov_weekly_ranking.unavailable")]
    top = bracket_top(values, users, 0, None, limit)
    return _positions([
        _entry(tr, "top_entry", places, user_id, value=_shown_value(value))
        for user_id, _, value in top
    ]) or [tr("gov_weekly_ranking.nobody")]


def _bracket_header(tr: Translator, start: int, end: int | None, label: str) -> str:
    """The `- Level 6-15 [label]:` header of a level bracket without a banner (utils.htmlify makes it a subheading)."""
    levels = f"{start}-{end}" if end is not None else f"{start}+"
    return tr("gov_weekly_ranking.bracket", levels=levels, label=tr(f"gov_weekly_ranking.brackets.{label}"))


def _bracket_lines(
    tr: Translator,
    brackets: tuple,
    values: dict[str, float] | None,
    users: dict[str, dict],
    limit: int,
    places: dict[str, str] | None = None,
) -> list[str]:
    """Each bracket's group (_group_lines) of numbered `url (level) → value` lines of its `limit` highest values.

    A bracket (damage or donations) opens with its banner (gov_article_images.brackets[label]), else with its
    `- Level …` header. It shows the nobody line when nobody in it has a positive value, and every bracket the
    unavailable line when the values could not be loaded. Players missing from `users` are left out, since their
    level is unknown (missing_that_matter warns about them).
    """
    lines = []
    for start, end, label in brackets:
        if values is None:
            body = [tr("gov_weekly_ranking.unavailable")]
        else:
            top = bracket_top(values, users, start, end, limit)
            body = _positions([
                _entry(tr, "entry", places, user_id, level=level, value=_shown_value(value))
                for user_id, level, value in top
            ]) or [tr("gov_weekly_ranking.nobody")]
        lines += _group_lines(article_image("brackets", label), [_bracket_header(tr, start, end, label)], body)
    return lines


def _warning_lines(tr: Translator, texts: str, warnings: dict[str, int]) -> list[str]:
    """The delete-before-publishing warnings (from the `texts` namespace) for the positive counts, plus a blank line."""
    lines = [
        tr(f"{texts}.incomplete_{name}", count=count)
        for name, count in warnings.items() if count
    ]
    return lines + [""] if lines else []


def _bounty_lines(
    tr: Translator,
    texts: str,
    data: dict,
    users: dict[str, dict],
    places: dict[str, str] | None,
) -> list[str]:
    lines = _simple_top(tr, data["bounty"], users, BOUNTY_TOP, places)
    if data["bounty_span"] is not None:
        battles, records, start, end = data["bounty_span"]
        span_format = tr("gov_weekly_ranking.span_format")
        lines.append(tr(
            f"{texts}.bounty_note", battles=battles, records=records,
            start=tr.strftime(to_local(start), span_format), end=tr.strftime(to_local(end), span_format),
        ))
    return lines


def _podium_lines(
    tr: Translator,
    podium: dict[int, list[tuple[str, float, float]]] | None,
    places: dict[str, str] | None,
) -> list[str]:
    """Each podium place's group of numbered `url → points, prize` lines (league_podium), or the unavailable line.

    A place opens with its banner (gov_article_images.podium[first/second/third]), else with its text label.
    """
    if podium is None:
        return [tr("gov_weekly_ranking.unavailable"), ""]
    lines = []
    for place in range(1, PODIUM_PLACES + 1):
        key = PODIUM_PLACE_KEYS[place - 1]
        # numbered by league damage within the place (user decision 2026-12-16)
        body = _positions([
            _entry(tr, "podium_entry", places, user_id, points=_shown_value(points), money=_shown_value(money))
            for user_id, points, money in podium.get(place, [])
        ]) or [tr("gov_weekly_ranking.nobody")]
        lines += _group_lines(article_image("podium", key), [tr(f"gov_weekly_ranking.podium_places.{key}")], body)
    return lines


def _company_lines(
    tr: Translator,
    companies: list[tuple[str, str, str, str, float]] | None,
    places: dict[str, str] | None,
) -> list[str]:
    """Numbered `owner url → company (good) → profit/day` lines of _company_top entries, or nobody/unavailable."""
    if companies is None:
        return [tr("gov_weekly_ranking.unavailable")]
    return _positions([
        _entry(
            tr, "company_entry", places, owner, company=name,
            item=tr(f"damage.products.{item}"), value=_shown_value(profit),
        )
        for _, owner, name, item, profit in companies
    ]) or [tr("gov_weekly_ranking.nobody")]


def _footer_lines(tr: Translator, texts: str, now: datetime, span: dict) -> list[str]:
    """An article's ending: the compiled-on note, a rule, the signature and date, then a rule and the footer image.

    The footer image is gov_article_images.footer; the last rule is left out with it when it is unset.
    """
    date_format = tr("gov_weekly_ranking.date_format")
    lines = [
        tr(f"{texts}.compiled", date=tr.strftime(to_local(now), date_format), **span),
        "",
        RULE,
        tr("gov_weekly_ranking.signature"),
        tr.strftime(to_local(now), date_format),
    ]
    footer = article_image("footer")
    return lines + ["", RULE, image(footer)] if footer else lines


def _week_span(week: datetime) -> dict:
    """The weekly article's title and footer placeholders: the week's first and last day (dd.mm)."""
    return {"start": f"{week:%d.%m}", "end": f"{week + timedelta(days=6):%d.%m}"}


def month_span(tr: Translator, month: datetime) -> dict:
    """The monthly article's title and footer placeholders for the month starting at `month`.

    "month" is the localized month name ("octombrie"), "month_upper" the same in capitals for the title, "year"
    the year, and "start"/"end" the month's first (dd.mm) and last (dd.mm.yyyy) day.
    """
    last = next_month(month) - timedelta(days=1)
    name = tr.strftime(month, "%B")
    return {
        "month": name, "month_upper": name.upper(), "year": month.year,
        "start": f"{month:%d.%m}", "end": f"{last:%d.%m.%Y}",
    }


def build_article(
    tr: Translator,
    texts: str,
    span: dict,
    now: datetime,
    data: dict,
    users: dict[str, dict],
    warnings: dict[str, int],
) -> str:
    """The Romania article text of one period, compiled at `now`.

    The article opens with the period's banner (gov_article_images.headers "romania" or "monthly"), not a title.
    `texts` is the period's locale namespace (WEEKLY_TEXTS or MONTHLY_TEXTS) for the section titles used without
    an image, subtitles, notes, warnings and footer, and `span` its placeholders (_week_span or month_span).
    `data` holds the period's
    values, each None when it could not be loaded (its section then says so):
    "damages", "donations", "wealth", "bounty" ({user id: value}), "companies" (_company_top entries),
    "bounty_span" ((battles, records, start, end) or None) and, weekly only, "podium" (league_podium; the section
    is left out when the key is absent). `warnings` maps a warning name ("players":
    failed to load but could have made a top; "battles": bounty or damage not read completely; "leagues": players
    whose league could not be read; "companies": players whose companies could not be read) to a count; each
    positive count puts a delete-before-publishing warning at the top.
    """
    lines = _warning_lines(tr, texts, warnings)
    lines += _header_lines("monthly" if texts == MONTHLY_TEXTS else "romania")

    lines += _section_lines(tr, "damage", "gov_weekly_ranking.damage_title")
    lines += _bracket_lines(tr, DAMAGE_BRACKETS, data["damages"], users, DAMAGE_TOP)

    donations = data["donations"]
    lines += _section_lines(tr, "donations", "gov_weekly_ranking.donations_title")
    lines += _bracket_lines(tr, DONATION_BRACKETS, donations, users, DONATION_TOP)
    lines.append(tr("gov_weekly_ranking.built_different"))
    best = built_different(donations, users) if donations is not None else None
    if donations is None:
        lines.append(tr("gov_weekly_ranking.unavailable"))
    elif best is None:
        lines.append(tr("gov_weekly_ranking.nobody"))
    else:
        user_id, level, percent, total = best
        lines.append(tr(
            "gov_weekly_ranking.built_different_entry",
            url=USER_URL.format(user_id), level=level, percent=round(percent), value=format_number(total),
        ))
    lines.append("")

    lines += _section_lines(tr, "bounty", f"{texts}.bounty_title") + [tr(f"{texts}.bounty_subtitle")]
    lines += _bounty_lines(tr, texts, data, users, None) + [""]
    lines += _player_tail_lines(tr, texts, data, users, None, "")
    lines += _footer_lines(tr, texts, now, span)
    return "\n".join(lines)


def _player_tail_lines(
    tr: Translator,
    texts: str,
    data: dict,
    users: dict[str, dict],
    places: dict[str, str] | None,
    suffix: str,
) -> list[str]:
    """The sections both player articles end with: league podium (when `data` has one), wealth and companies.

    `suffix` picks the subtitle variant ("" for Romania, "_diaspora" for the diaspora article); `places` shows each
    player's citizenship (diaspora).
    """
    lines = []
    if "podium" in data:
        lines += _section_lines(tr, "leagues", "gov_weekly_ranking.podium_title")
        lines += [tr(f"gov_weekly_ranking.podium_subtitle{suffix}")]
        lines += _podium_lines(tr, data["podium"], places)
        lines[-1:-1] = [tr("gov_weekly_ranking.podium_note")]
    lines += _section_lines(tr, "wealth", "gov_weekly_ranking.wealth_title")
    lines += [tr(f"gov_weekly_ranking.wealth_subtitle{suffix}")]
    lines += _simple_top(tr, data["wealth"], users, WEALTH_TOP, places) + [""]
    lines += _section_lines(tr, "companies", "gov_weekly_ranking.companies_title")
    lines += [tr(f"gov_weekly_ranking.companies_subtitle{suffix}", count=COMPANY_TOP)]
    lines += _company_lines(tr, data["companies"], places) + [tr("gov_weekly_ranking.companies_note"), ""]
    return lines


def build_diaspora_article(
    tr: Translator,
    texts: str,
    span: dict,
    now: datetime,
    data: dict,
    users: dict[str, dict],
    places: dict[str, str],
    warnings: dict[str, int],
) -> str:
    """The diaspora article text: like build_article without Built Different, each player shown with `places[user id]`.

    It opens with the diaspora banner (gov_article_images.headers "diaspora") and the intro. `data` holds the same
    keys as build_article's, each None when unavailable; donations are the diaspora's donations to Romania.
    `warnings` may also hold "discord" (the server's member list could not be read) and "mus" (configured MUs that
    failed to load).
    """
    lines = _warning_lines(tr, texts, warnings)
    lines += _header_lines("diaspora") + [tr("gov_weekly_ranking.diaspora_intro"), ""]

    lines += _section_lines(tr, "damage", "gov_weekly_ranking.damage_title")
    lines += _bracket_lines(tr, DAMAGE_BRACKETS, data["damages"], users, DAMAGE_TOP, places)
    lines += _section_lines(tr, "donations", "gov_weekly_ranking.donations_title")
    lines += _bracket_lines(tr, DONATION_BRACKETS, data["donations"], users, DONATION_TOP, places)
    lines += _section_lines(tr, "bounty", f"{texts}.bounty_title") + [tr(f"{texts}.bounty_subtitle_diaspora")]
    lines += _bounty_lines(tr, texts, data, users, places) + [""]
    lines += _player_tail_lines(tr, texts, data, users, places, "_diaspora")
    lines += _footer_lines(tr, texts, now, span)
    return "\n".join(lines)


def build_mu_article(
    tr: Translator,
    span: dict,
    now: datetime,
    week: dict,
    warnings: dict[str, int],
) -> str:
    """The MU article text: the configured MUs' week (situation, damage, bounty, contracts, league), compiled at `now`.

    `week` is _read_mu_week's {"ids": configured MU ids, "mus": {MU id: mu}, "leagues": {MU id: league board},
    "bounty"/"contracts": {MU id: muBounty/muMercenaryEarnings history}, "base_day": the day whose end the week's
    gains count from}; an MU missing from a map is left out of that section (its gain is unknown, its league
    unread). `warnings` counts "mus" (configured MUs that failed to load), "leagues" (loaded MUs whose league could
    not be read) and "history" (loaded MUs whose bounty or contract gain is unknown). MUs are shown by their URL,
    which the game renders with the MU's in-game name.

    The article opens with the MU banner (gov_article_images.headers "mu") and the bold intro. The situation is
    grouped by league tier under the tier banners (mu_leagues; MUs with an unknown division last, without one),
    league moves are colored badges (MOVE_BADGES), and each MU's league money sits under its division banner
    (mu_divisions).
    """
    mus, leagues = week["mus"], week["leagues"]
    nobody = [tr("gov_weekly_ranking.nobody")]
    lines = _warning_lines(tr, MU_TEXTS, warnings)
    lines += _header_lines("mu") + [bold(tr(f"{MU_TEXTS}.intro")), ""]

    def url(mu_id: str) -> str:
        return MU_URL.format(mu_id)

    def league_row(mu_id: str) -> dict | None:
        return mu_league_row(leagues.get(mu_id), mu_id)

    def division_of(mu_id: str) -> int:
        """The MU's division this week (its league row, else mu.leagueDivision), -1 when unknown."""
        row = league_row(mu_id)
        division = row.get("division") if row else mus[mu_id].get("leagueDivision")
        return division if division_name(division) else -1

    def members_of(mu_id: str) -> int:
        return len(mus[mu_id].get("members") or [])

    def tier_of(mu_id: str) -> str | None:
        """The MU's league tier (MU_TIERS), None when its division is unknown."""
        name = division_name(division_of(mu_id))
        return name.split()[0] if name else None

    def situation_entry(mu_id: str) -> str:
        return tr(
            f"{MU_TEXTS}.situation_entry", url=url(mu_id),
            division=division_name(division_of(mu_id)) or tr(f"{MU_TEXTS}.no_division"),
            members=tr.plural("gov_weekly_ranking.members", members_of(mu_id)),
        )

    # situation: highest division first, then the most members, grouped by league tier
    order = sorted(mus, key=lambda mu_id: (-division_of(mu_id), -members_of(mu_id), mu_id))
    lines += _section_lines(tr, "mu_situation", f"{MU_TEXTS}.situation_title")
    lines += [tr(f"{MU_TEXTS}.situation_subtitle")]
    for tier in MU_TIERS:
        group = [situation_entry(mu_id) for mu_id in order if tier_of(mu_id) == tier]
        if group:
            lines += _group_lines(article_image("mu_leagues", tier), [bold(tier)], group)
    unplaced = [situation_entry(mu_id) for mu_id in order if tier_of(mu_id) is None]
    if unplaced or not order:
        lines += (unplaced or nobody) + [""]

    def ranked(values: dict[str, float | None]) -> list[str]:
        shown = sorted(((mu_id, value) for mu_id, value in values.items() if value and value > 0),
                       key=lambda entry: (-entry[1], entry[0]))
        return [
            tr(f"{MU_TEXTS}.ranked_entry", rank=rank, url=url(mu_id), value=_shown_value(value))
            for rank, (mu_id, value) in enumerate(shown, 1)
        ] or nobody

    damages = {
        mu_id: ((mu.get("rankings") or {}).get("muWeeklyDamages") or {}).get("value") for mu_id, mu in mus.items()
    }
    lines += _section_lines(tr, "mu_damage", f"{MU_TEXTS}.damage_title")
    lines += [tr(f"{MU_TEXTS}.damage_subtitle")] + ranked(damages) + [""]
    # the MU bounty section shares the players' bounty image
    for kind, ranking_type, image_key in (
        ("bounty", "muBounty", "bounty"), ("contracts", "muMercenaryEarnings", "mu_contracts"),
    ):
        lines += _section_lines(tr, image_key, f"{MU_TEXTS}.{kind}_title") + [tr(f"{MU_TEXTS}.{kind}_subtitle")]
        gains = {
            mu_id: mu_gain(mu, week[kind].get(mu_id), ranking_type, week["base_day"]) for mu_id, mu in mus.items()
        }
        lines += ranked(gains) + [""]

    lines += _section_lines(tr, "mu_league", f"{MU_TEXTS}.league_title") + [tr(f"{MU_TEXTS}.league_subtitle")]
    money_lines = []
    # highest division first, then the best place
    in_league = sorted(
        (mu_id for mu_id in mus if league_row(mu_id)),
        key=lambda mu_id: (-division_of(mu_id), league_row(mu_id).get("rank") or 0, mu_id),
    )
    for mu_id in in_league:
        row, board = league_row(mu_id), leagues[mu_id]
        move = row.get("move")
        division = division_name(row.get("division"))
        lines.append(tr(
            f"{MU_TEXTS}.league_entry", url=url(mu_id), rank=row.get("rank"),
            size=(board.get("league") or {}).get("membersCount") or len(board.get("rows") or []),
            division=division or tr(f"{MU_TEXTS}.no_division"),
            move=badge(MOVE_BADGES[move], tr(f"{MU_TEXTS}.move_{move}")) if move in MOVE_BADGES else "?",
        ))
        header = bold(tr(
            f"{MU_TEXTS}.money_header", url=url(mu_id), value=_shown_value((row.get("pot") or {}).get("money") or 0),
        ))
        earners = _positions([
            tr(f"{MU_TEXTS}.money_entry", url=USER_URL.format(user_id), value=_shown_value(money))
            for user_id, money in league_earners(board, MU_LEAGUE_MEMBERS_TOP)
        ]) or nobody
        banner = article_image("mu_divisions", division) if division else None
        money_lines += _group_lines(banner, [], [header] + earners)
    # MUs whose league couldn't be read are counted by the "leagues" warning, not shown as outside the league
    outside = sorted(mu_id for mu_id in mus if mu_id in leagues and not league_row(mu_id))
    lines += [tr(f"{MU_TEXTS}.league_outside", url=url(mu_id)) for mu_id in outside]
    if not in_league and not outside:
        lines += nobody
    money_lines = money_lines or nobody
    lines += [""]
    lines += _section_lines(tr, "mu_money", f"{MU_TEXTS}.money_title")
    lines += [tr(f"{MU_TEXTS}.money_subtitle", count=MU_LEAGUE_MEMBERS_TOP)]
    lines += money_lines + [tr(f"{MU_TEXTS}.league_note"), ""]
    lines += _footer_lines(tr, WEEKLY_TEXTS, now, span)
    return "\n".join(lines)


async def send_message(destination, content: str, filename: str) -> None:
    """Send the article text `content` to `destination` as a UTF-8 HTML attachment (utils.htmlify) named `filename`.

    The HTML has no title and no logo: the article's own banner and footer image replace them.
    """
    file = discord.File(
        io.BytesIO(htmlify(content, title=False, logo=False).encode("utf-8")),
        filename=filename,
    )

    await destination.send(file=file)


class GovRankingsJob(commands.Cog):
    """The government's weekly and monthly articles, and the battle tracker that prefetches their battles."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._country_id: str | None = None
        self._countries: dict[str, dict] = {}
        # Romania's citizens in its userWealth/userLevel/userDamages rankings and the diaspora candidates, with
        # when each was read; -inf, not 0: time.monotonic() counts from boot, so 0 would look fresh at first
        self._romanians: set[str] = set()
        self._romanians_at = float("-inf")
        self._diaspora: set[str] = set()
        self._diaspora_at = float("-inf")
        # battle id -> {"ended": its endedAt, "earners": user ids paid in its money ranking (None until read),
        # "bounty": {user id: bounty}, "damage": whether its damage ranking was added to its month's totals}
        self._battles: dict[str, dict] = {}
        # month window start -> {user id: damage summed over the window's battles with "damage" True}, every player
        self._damage: dict[datetime, dict[str, float]] = {}
        # window start -> (time.monotonic() of the last listing, its battle ids), so a report whose sync timed out
        # can still count when that listing was made by the report's own sync
        self._window_battles: dict[datetime, tuple[float, list[str]]] = {}
        # battle id -> failed ranking reads
        self._attempts: dict[str, int] = {}
        # every read or write of the battle caches holds this; a report takes it before its sync timeout starts,
        # so a weekly report queued behind the monthly sync (a month-end Sunday) still gets its full timeout
        self._battle_lock = asyncio.Lock()
        self.gov_weekly_ranking.start()
        self.gov_monthly_ranking.start()
        self.gov_battle_tracker.start()

    def cog_unload(self):
        """Stop the three loops when the cog is unloaded."""
        self.gov_weekly_ranking.cancel()
        self.gov_monthly_ranking.cancel()
        self.gov_battle_tracker.cancel()

    async def _load_country_id(self) -> str | None:
        """Romania's country id (the country list is read once), or None while it can't be loaded."""
        if self._country_id is None:
            countries = await warera.countries.get_all()
            self._countries = {c["_id"]: c for c in countries or [] if c.get("_id")}
            country = next((c for c in self._countries.values() if c.get("name") == COUNTRY_NAME), None)
            self._country_id = country["_id"] if country else None
        return self._country_id

    async def _load_romanians(self, country_id: str, refresh: bool = False) -> set[str]:
        """Romania's citizens in its userWealth/userLevel/userDamages rankings, re-read hourly or now with `refresh`.

        The last good set is kept when the read fails.
        """
        if refresh or time.monotonic() - self._romanians_at >= PLAYER_SETS_TTL:
            citizens = await warera.game.get_ranked_citizen_ids(country_id)
            if citizens is not None:
                self._romanians = citizens
                self._romanians_at = time.monotonic()
        return self._romanians

    async def _discord_romanians(self) -> tuple[set[str], bool]:
        """Player ids of the server's Citizen and Newbie members, and whether the member list could be read.

        Members are matched by their database link, else by nickname (exact username). The list counts as
        unreadable when the guild is missing or its members aren't fully cached (no member would be found).
        """
        guild = self.bot.get_guild(config["guild"])
        if guild is None or not guild.chunked:
            return set(), False
        members = set()
        for role_id in (config["roles"].get("citizen"), config["roles"].get("newbie")):
            role = guild.get_role(role_id) if role_id else None
            if role:
                members.update(role.members)
        try:
            links = await asyncio.to_thread(get_api_ids_by_discord_id)
        except Exception:
            logger.exception("Government ranking: could not read the linked players; matching by nickname")
            links = {}
        ids, names = set(), []
        for member in members:
            api_id = links.get(str(member.id))
            if api_id:
                ids.add(str(api_id))
            else:
                names.append(member.display_name)
        if names:
            found = await warera.users.ids_by_name(names)
            if not found:
                # ids_by_name answers {} when the search failed, so this is a failure, not "nobody matched"
                logger.warning("Government ranking: none of %d unlinked members could be found by name", len(names))
                return ids, False
            ids.update(str(user_id) for user_id in found.values() if user_id)
            if len(found) < len(names):
                # nicknames that aren't a username are the unidentified_members job's concern, not a report warning
                logger.info("Government ranking: %d unlinked members match no username", len(names) - len(found))
        return ids, bool(members)

    async def _load_diaspora(self) -> tuple[set[str], dict[str, dict], dict[str, int]]:
        """Diaspora candidates (Citizen/Newbie members plus configured MU members), the configured MUs, warnings.

        The candidates aren't filtered by citizenship yet. `warnings` counts an unreadable Discord member list
        ("discord") and configured MUs that failed to load ("mus"). Only a complete set refreshes the tracker's copy.
        """
        unit_ids = [str(unit["id"]) for unit in config.get("military_units", []) if unit.get("id")]
        (discord_ids, discord_ok), mus = await asyncio.gather(self._discord_romanians(), warera.mus.get_many(unit_ids))
        candidates = discord_ids | {str(member) for mu in mus.values() for member in mu.get("members") or []}
        warnings = {"discord": 0 if discord_ok else 1, "mus": len(set(unit_ids) - set(mus))}
        # a lasting problem (a deleted MU in config.json) must not make the tracker reload every run
        self._diaspora_at = time.monotonic()
        if not any(warnings.values()):
            self._diaspora = candidates
        else:
            # keep tracking whoever was found before, so a bad read doesn't stop their bounty being prefetched
            self._diaspora |= candidates
        return candidates, mus, warnings

    async def _check_reset(self, key: str, expected: datetime) -> None:
        """Warn when the game's `key` reset (gameConfig.getDates) is not at `expected`, as REPORT_TIME assumes."""
        dates = await warera.game.get_dates()
        regen_at = (dates or {}).get(key)
        if isinstance(regen_at, str) and not regen_at.startswith(expected.strftime("%Y-%m-%dT%H:%M:%S")):
            logger.warning("%s is %s, not %s as REPORT_TIME assumes", key, regen_at, _iso(expected))

    def _prune(self, now: datetime) -> None:
        """Drop the battles and windows older than the previous week and month windows.

        The previous windows are kept because a report starts at its own cut-off, the moment the current windows
        (bounty_window_start, month_window_start) switch to the next period, and still reads the finished one. A
        kept battle whose month totals were dropped is marked unread, so its damage could never go missing silently.
        """
        week = bounty_window_start(now)
        month = month_window_start(now)
        cut = min(week - timedelta(days=7), month_window_start(month - timedelta(seconds=1)))
        cut_iso = _iso(cut)
        self._battles = {battle_id: entry for battle_id, entry in self._battles.items() if entry["ended"] >= cut_iso}
        for cache in (self._damage, self._window_battles):
            for start in [start for start in cache if start < cut]:
                cache.pop(start, None)
        oldest_totals = _iso(min(self._damage)) if self._damage else None
        for entry in self._battles.values():
            if entry["damage"] and (oldest_totals is None or entry["ended"] < oldest_totals):
                entry["damage"] = False

    async def _read_battles(self, battle_ids: list[str], damage_windows: dict[str, datetime]) -> None:
        """Read the missing money rankings of `battle_ids`, and the user damage rankings in `damage_windows`.

        `damage_windows` maps a battle id to the month window its damage counts in. A battle's damage is added to
        that window's totals only after the whole ranking came back (get_ranking answers None when any page
        fails), with no await in between, so a cancelled or failed read never counts a battle partly or twice.
        """
        money_ids = [battle_id for battle_id in battle_ids if self._battles[battle_id]["earners"] is None]
        damage_ids = [
            battle_id for battle_id in battle_ids
            if battle_id in damage_windows and not self._battles[battle_id]["damage"]
        ]
        rankings = await asyncio.gather(
            *(warera.battles.get_ranking(battle_id, "money", "user", "merged") for battle_id in money_ids),
            *(warera.battles.get_ranking(battle_id, "damage", "user", "merged") for battle_id in damage_ids),
        )
        failed = set()
        for battle_id, items in zip(money_ids, rankings[:len(money_ids)]):
            if items is None:
                failed.add(battle_id)
                continue
            self._battles[battle_id]["earners"] = {
                item["user"] for item in items if item.get("user") and (item.get("value") or 0) > 0
            }
        for battle_id, items in zip(damage_ids, rankings[len(money_ids):]):
            if items is None:
                failed.add(battle_id)
                continue
            totals = self._damage.setdefault(damage_windows[battle_id], {})
            for item in items:
                value = item.get("value") or 0
                if item.get("user") and value > 0:
                    totals[item["user"]] = totals.get(item["user"], 0) + value
            self._battles[battle_id]["damage"] = True
        for battle_id in battle_ids:
            if battle_id in failed:
                self._attempts[battle_id] = self._attempts.get(battle_id, 0) + 1
            else:
                self._attempts.pop(battle_id, None)

    async def _fill_bounty(self, battle_ids: list[str], people: set[str], max_pairs: int | None = None) -> None:
        """Read the bounty of the earners in `people` that the read battles don't have yet (at most `max_pairs`).

        The money ranking mixes bounty with contract pay; the loot summary splits them. A summary of None is a 404
        (no hits in that battle, so no bounty); a failed summary stays missing and is retried by the next call.
        Results are saved per SUMMARY_CHUNK, so a cancelled call keeps the chunks already read.
        """
        pairs = [
            (battle_id, user_id)
            for battle_id in battle_ids if (self._battles.get(battle_id) or {}).get("earners")
            for user_id in self._battles[battle_id]["earners"] & people
            if user_id not in self._battles[battle_id]["bounty"]
        ][:max_pairs]
        for start in range(0, len(pairs), SUMMARY_CHUNK):
            summaries = await warera.battles.get_loot_summaries_many(pairs[start:start + SUMMARY_CHUNK])
            for (battle_id, user_id), summary in summaries.items():
                self._battles[battle_id]["bounty"][user_id] = (summary or {}).get("totalMoneyFromBounty") or 0

    async def _sync_battles(
        self,
        ranges: list[tuple[datetime, datetime, bool]],
        people: set[str],
        max_steps: int | None = None,
        retry_failed: bool = False,
    ) -> dict[datetime, list[str]] | None:
        """Read the battles that ended in each (start, end, with damage) range and the bounty of their earners.

        The caller holds `_battle_lock`. Every battle's money ranking is read; the damage ranking only for ranges
        with damage (the month). Reads at most `max_steps` steps of BATTLES_PER_STEP battles (all with None),
        saving each step's results, so a cancelled sync keeps its progress; each range's battle list is saved in
        `_window_battles` first. Battles whose rankings failed MAX_BATTLE_ATTEMPTS times are skipped unless
        `retry_failed`. Returns {range start: ids of the battles in that range}, or None when the battle list
        could not be loaded.
        """
        self._prune(datetime.now(timezone.utc))
        oldest = min(start for start, _, _ in ranges)
        ended = await warera.battles.get_ended_since(_iso(oldest - BATTLE_MAX_AGE))
        if ended is None:
            return None
        listed: dict[datetime, list[str]] = {}
        damage_windows: dict[str, datetime] = {}
        for start, end, with_damage in ranges:
            battles = battles_in_window(ended, start, end)
            for battle in battles:
                self._battles.setdefault(
                    battle["_id"], {"ended": battle["endedAt"], "earners": None, "bounty": {}, "damage": False},
                )
                if with_damage:
                    damage_windows[battle["_id"]] = start
            if with_damage:
                self._damage.setdefault(start, {})
            listed[start] = [battle["_id"] for battle in battles]
            self._window_battles[start] = (time.monotonic(), listed[start])
        battle_ids = list(dict.fromkeys(battle_id for ids in listed.values() for battle_id in ids))
        # failure counts of battles outside the current listing can't be used again
        self._attempts = {b: n for b, n in self._attempts.items() if b in set(battle_ids)}
        todo = [
            battle_id for battle_id in battle_ids
            if (
                self._battles[battle_id]["earners"] is None
                or (battle_id in damage_windows and not self._battles[battle_id]["damage"])
            )
            and (retry_failed or self._attempts.get(battle_id, 0) < MAX_BATTLE_ATTEMPTS)
        ]
        steps = 0
        while todo and (max_steps is None or steps < max_steps):
            step, todo = todo[:BATTLES_PER_STEP], todo[BATTLES_PER_STEP:]
            await self._read_battles(step, damage_windows)
            await self._fill_bounty(step, people)
            steps += 1
        # earners added to `people` since a battle was read (new members, a late member list) are read now
        await self._fill_bounty(battle_ids, people, None if max_steps is None else TRACKER_MAX_PAIRS)
        return listed

    def _snapshot(self, start: datetime, battle_ids: list[str], with_damage: bool) -> dict:
        """A report's copy of the battle cache for one window, so later tracker runs can't change it.

        {"ids": the window's battle ids, "bounty": {battle id: {"earners", "bounty"}} of the battles whose money
        ranking was read (the bounty_totals cache shape), "damage": the window's {user id: damage} (None without
        damage), "damage_unread": the battles whose damage ranking was not read (empty without damage)}.
        """
        entries = [(battle_id, self._battles.get(battle_id)) for battle_id in battle_ids]
        return {
            "ids": list(battle_ids),
            "bounty": {
                battle_id: {"earners": set(entry["earners"]), "bounty": dict(entry["bounty"])}
                for battle_id, entry in entries if entry and entry["earners"] is not None
            },
            "damage": dict(self._damage.get(start, {})) if with_damage else None,
            "damage_unread": (
                {battle_id for battle_id, entry in entries if not (entry and entry["damage"])} if with_damage else set()
            ),
        }

    async def _battle_snapshot(
        self,
        start: datetime,
        end: datetime,
        people: set[str],
        with_damage: bool,
        timeout: float,
    ) -> dict | None:
        """Sync the battles that ended in [start, end) (at most `timeout` seconds) and return their _snapshot.

        The timeout starts once the lock is held. When the sync times out, the battles not read yet count as unread;
        a listing older than this sync (it timed out before relisting) could miss battles, so the result is then
        None, like a battle list that could not be loaded.
        """
        async with self._battle_lock:
            sync_started = time.monotonic()
            try:
                listed = await asyncio.wait_for(
                    self._sync_battles([(start, end, with_damage)], people, retry_failed=True), timeout,
                )
                battle_ids = listed[start] if listed is not None else None
            except asyncio.TimeoutError:
                listed_at, battle_ids = self._window_battles.get(start, (float("-inf"), None))
                if listed_at < sync_started:
                    battle_ids = None
                logger.warning("Government ranking: battle sync timed out (%s)",
                               "posting with what was read" if battle_ids is not None else "no fresh battle list")
            if battle_ids is None:
                return None
            return self._snapshot(start, battle_ids, with_damage)

    @tasks.loop(**task_interval("gov_battle_tracker"))
    async def gov_battle_tracker(self):
        """Read a few newly ended battles of the current week and month, so the reports have little left."""
        try:
            now = datetime.now(timezone.utc)
            country_id = await self._load_country_id()
            if country_id is None:
                return
            romanians = await self._load_romanians(country_id)
            if time.monotonic() - self._diaspora_at >= PLAYER_SETS_TTL:
                await self._load_diaspora()
            ranges = [(bounty_window_start(now), now, False), (month_window_start(now), now, True)]
            async with self._battle_lock:
                await self._sync_battles(ranges, romanians | self._diaspora, max_steps=TRACKER_STEPS)
        except Exception:
            # an uncaught error would stop the loop until the next restart
            logger.exception("Government battle tracker failed")
            if asyncio.current_task() is not self.gov_battle_tracker.get_task():
                raise  # /run_job reports the error to whoever forced the run

    @tasks.loop(time=REPORT_TIME)
    async def gov_weekly_ranking(self):
        """Build the week's Romania and diaspora articles and post them as .html files in the government rankings thread."""
        now = datetime.now(timezone.utc)
        # the loop fires daily but only Sunday's run posts; /run_job calls it from another task and always posts
        if now.weekday() != SUNDAY and asyncio.current_task() is self.gov_weekly_ranking.get_task():
            return
        try:
            await self._post_weekly(now)
        except Exception:
            # an uncaught error would stop the loop until the next restart, skipping every later Sunday
            logger.exception("Government weekly ranking failed")
            if asyncio.current_task() is not self.gov_weekly_ranking.get_task():
                raise  # /run_job reports the error to whoever forced the run

    @tasks.loop(time=REPORT_TIME)
    async def gov_monthly_ranking(self):
        """Build the month's Romania article and post it as an .html file in the government rankings thread (no diaspora)."""
        now = datetime.now(timezone.utc)
        # the loop fires daily but only the month's last day posts; /run_job always posts (the month so far)
        if (now + timedelta(days=1)).day != 1 and asyncio.current_task() is self.gov_monthly_ranking.get_task():
            return
        try:
            await self._post_monthly(now)
        except Exception:
            logger.exception("Government monthly ranking failed")
            if asyncio.current_task() is not self.gov_monthly_ranking.get_task():
                raise  # /run_job reports the error to whoever forced the run

    async def _load_users(self, user_ids: list[str], users: dict[str, dict] | None = None) -> dict[str, dict]:
        """Batched users by id, added to `users` (whose ids aren't fetched again); failed ids are retried once.

        Full users (user.getUserById): the build split reads `skills`, which getUserLite stopped
        returning in v0.28.1 (2026-11-07).
        """
        users = users if users is not None else {}
        wanted = [user_id for user_id in dict.fromkeys(user_ids) if user_id not in users]
        users.update(await warera.users.get_full_many(wanted))
        missing = [user_id for user_id in wanted if user_id not in users]
        if missing:
            users.update(await warera.users.get_full_many(missing))
            still = sum(1 for user_id in missing if user_id not in users)
            if still:
                logger.warning("Government ranking: %d players could not be loaded", still)
        return users

    async def _government_channel(self):
        """The government rankings thread (utils.common.get_government_rankings_channel), or None with a warning."""
        channel = await get_government_rankings_channel(self.bot.get_guild(config["guild"]))
        if channel is None:
            logger.warning("Government rankings channel %s not found; government ranking not posted",
                           config.get("channels", {}).get("government_rankings"))
        return channel

    async def _read_diaspora(self) -> tuple[set[str], dict[str, dict], dict[str, int]] | None:
        """_load_diaspora, or None (logged) when it fails, so the Romania article is posted anyway."""
        try:
            return await self._load_diaspora()
        except Exception:
            logger.exception("Government ranking: diaspora members could not be read")
            return None

    async def _read_mu_week(self, week: datetime) -> dict:
        """The configured MUs' week for the MU article, read before the battle sync (the reset clears it).

        {"ids": the configured MU ids (config.json military_units), "mus": {MU id: mu}, "leagues": {MU id: league
        board}, "bounty"/"contracts": {MU id: muBounty/muMercenaryEarnings history}, "base_day": the Sunday before
        `week` (YYYY-MM-DD), whose end the week's gains count from}; MUs whose read failed are missing from a map.
        Independent of the diaspora read, so the MU article is posted when that one fails.
        """
        unit_ids = list(dict.fromkeys(str(unit["id"]) for unit in config.get("military_units", []) if unit.get("id")))
        mus, leagues, bounty, contracts = await asyncio.gather(
            warera.mus.get_many(unit_ids),
            warera.mus.get_leagues(unit_ids),
            warera.game.get_ranking_histories(unit_ids, "muBounty", HISTORY_RANGE),
            warera.game.get_ranking_histories(unit_ids, "muMercenaryEarnings", HISTORY_RANGE),
        )
        return {
            "ids": unit_ids, "mus": mus, "leagues": leagues, "bounty": bounty, "contracts": contracts,
            "base_day": f"{week - timedelta(days=1):%Y-%m-%d}",
        }

    async def _post_weekly(self, now: datetime) -> None:
        """Fetch the week's data, build the three articles and send them to the government rankings thread.

        The week is fixed from `now` at the start; the weekly rankings, donations, league boards and the MUs' week
        are read first, before the battle sync that may take minutes, so they still describe this week if the sync
        runs past the reset.
        """
        channel = await self._government_channel()
        if channel is None:
            return
        week = week_start(now)
        country_id = await self._load_country_id()
        if country_id is None:
            logger.warning("Country %s not found; weekly ranking not posted", COUNTRY_NAME)
            return
        damage_items, wealth_items, transactions, mu_week, _ = await asyncio.gather(
            warera.game.get_ranking_entries("weeklyUserDamages", country_id=country_id),
            warera.game.get_ranking_entries("userWealth", country_id=country_id),
            warera.market.get_country_transactions(country_id, "donation", _iso(week)),
            self._read_mu_week(week),
            self._check_reset("weeklyMissionRegenAt", week + timedelta(days=7)),
        )
        # Romania's entries only (ranking.getRanking lists just the global top 100)
        damage_ranking, wealth_ranking = as_ranking(damage_items), as_ranking(wealth_items)
        for name, value in (("damage ranking", damage_ranking), ("wealth ranking", wealth_ranking),
                            ("donations", transactions)):
            if value is None:
                logger.warning("Government ranking: %s unavailable", name)
        romanians = await self._load_romanians(country_id, refresh=True)
        diaspora = await self._read_diaspora()
        # the diaspora's weekly damage and wealth come from their users' `rankings`, so they are read now: the
        # battle sync below can run past the reset, after which the weekly damage reads 0
        diaspora_users: dict[str, dict] = {}
        if diaspora is not None:
            await self._load_users(list(diaspora[0]), diaspora_users)
        damages = country_values(damage_ranking, country_id) if damage_ranking is not None else None
        # the league boards of everyone with damage this week, for the podiums; also before the sync, since the
        # leagues are drawn again at the reset (only players with damage can be on a podium). A diaspora profile's
        # weekly damage is stale for a player who stopped playing (active_since), so only players connected this
        # week count: an inactive one has no league to read and would show as unread every week
        abroad_damages = active_since(user_ranking_values(diaspora_users, "weeklyUserDamages"), diaspora_users, week)
        candidates = {user_id for user_id, value in (damages or {}).items() if value > 0} | {
            user_id for user_id, value in abroad_damages.items()
            if value > 0 and diaspora_users[user_id].get("country") != country_id
        }
        boards = await warera.users.get_leagues(sorted(candidates))

        # this report counts the battles that ended since the previous report's cut-off, up to its own
        window = week - REPORT_LEAD
        bounty_end = min(now, week + timedelta(days=7) - REPORT_LEAD)
        snapshot = await self._battle_snapshot(
            window, bounty_end, romanians | (diaspora[0] if diaspora else set()), False, BOUNTY_SYNC_TIMEOUT,
        )
        await self._post_articles(
            channel, f"{week + timedelta(days=6):%Y-%m-%d}", WEEKLY_TEXTS, _week_span(week), now, country_id,
            damages=damages, wealth_ranking=wealth_ranking, diaspora_users=diaspora_users,
            donations=donation_totals(transactions, country_id, week) if transactions is not None else None,
            romanians=romanians, diaspora=diaspora, snapshot=snapshot, bounty_span=(window, bounty_end),
            # the weekly damage ranking resets at Monday 00:00 UTC
            period_start=week, leagues=(boards, candidates), mu_week=mu_week,
        )

    async def _post_monthly(self, now: datetime) -> None:
        """Fetch the month's data, build the Romania article and send it to the government rankings thread.

        Damage and bounty come from every battle that ended in the month window [previous cut-off, this cut-off),
        donations from the window start, wealth and companies as they are now. There is no diaspora article
        (user decision 2026-11-04), no league podium (leagues are weekly) and no MU article (user decision
        2026-12-14).
        """
        channel = await self._government_channel()
        if channel is None:
            return
        month = month_start(now)
        country_id = await self._load_country_id()
        if country_id is None:
            logger.warning("Country %s not found; monthly ranking not posted", COUNTRY_NAME)
            return
        window = month - REPORT_LEAD
        end = min(now, next_month(month) - REPORT_LEAD)
        wealth_items, transactions, _ = await asyncio.gather(
            warera.game.get_ranking_entries("userWealth", country_id=country_id),
            warera.market.get_country_transactions(country_id, "donation", _iso(window)),
            self._check_reset("monthlyMissionRegenAt", next_month(month)),
        )
        wealth_ranking = as_ranking(wealth_items)
        for name, value in (("wealth ranking", wealth_ranking), ("donations", transactions)):
            if value is None:
                logger.warning("Government ranking: %s unavailable", name)
        romanians = await self._load_romanians(country_id, refresh=True)
        snapshot = await self._battle_snapshot(window, end, romanians, True, MONTH_SYNC_TIMEOUT)
        totals = snapshot["damage"] if snapshot is not None else None
        await self._post_articles(
            channel, f"{month:%Y-%m}", MONTHLY_TEXTS, month_span(Translator(ARTICLE_LANGUAGE), month), now,
            country_id,
            # the totals hold every player; Romania's ranked citizens are the ones to load and check
            damages=restrict(totals, romanians),
            wealth_ranking=wealth_ranking,
            donations=donation_totals(transactions, country_id, window) if transactions is not None else None,
            romanians=romanians, diaspora=None, snapshot=snapshot, bounty_span=(window, end),
            # damage summed from the month's battles is real, so no activity filter (it could only drop someone)
            period_start=None,
        )

    async def _post_articles(
        self, channel, label: str, texts: str, span: dict, now: datetime, country_id: str, *,
        damages, wealth_ranking, donations, romanians, diaspora, snapshot, bounty_span,
        period_start: datetime | None, diaspora_users=None, leagues=None, mu_week=None,
    ) -> None:
        """Build and send the Romania article, then the diaspora and MU ones.

        Each file is named after the article's title (article_filename, e.g. "RO-GOV_TOPUL_SAPTAMANII_14.12-20.12.html").
        `label` (the period, e.g. "2026-12-20") identifies the run in the logs; it is also the fallback file name
        (with "-diaspora" / "-mu" for those articles) when a title leaves no usable characters.

        `diaspora` (_load_diaspora's result) None skips the diaspora article, and `mu_week` (_read_mu_week's
        result, weekly) None the MU article. `leagues` (weekly) is (league boards by user id, the players whose
        boards were asked for) for the league podiums; None leaves the podium section out (monthly).

        `damages` are the period's damages of the Romanian candidates (None when unavailable).
        `diaspora_users` are the diaspora candidates loaded before the battle sync, whose `rankings` give their
        weekly damage and wealth. The diaspora and MU articles' failures never affect the articles before them.
        `period_start` (weekly: the week's Monday 00:00 UTC) is when the period's damage started counting: players
        last connected before it are left out of the damage values, so of the damage tops (active_since); None
        (monthly, damage summed from battles) keeps every value.
        """
        users: dict[str, dict] = {}
        tr = Translator(ARTICLE_LANGUAGE)
        try:
            content = await self._romania_article(
                tr, texts, span, now, country_id, damages, wealth_ranking, donations, romanians,
                snapshot, bounty_span, users, period_start, leagues,
            )
        except Exception:
            # the diaspora and MU articles don't depend on it (the diaspora one loads the players it lacks)
            logger.exception("Failed to build the government ranking %s", label)
            content = None
        if content is not None:
            try:
                await send_message(channel, content, article_filename(tr(f"{texts}.title", **span), label))
            except discord.HTTPException:
                logger.exception("Failed to post the government ranking %s in channel %s", label, channel.id)

        if diaspora is not None:
            try:
                content = await self._diaspora_article(
                    tr, texts, span, now, country_id, diaspora, diaspora_users or {}, donations, snapshot,
                    bounty_span, users, period_start, leagues,
                )
                filename = article_filename(tr(f"{texts}.diaspora_title", **span), f"{label}-diaspora")
                await send_message(channel, content, filename)
            except Exception:
                logger.exception("Failed to build or post the government diaspora ranking %s", label)

        if mu_week is not None:
            try:
                filename = article_filename(tr(f"{MU_TEXTS}.title", **span), f"{label}-mu")
                await send_message(channel, self._mu_article(tr, span, now, mu_week), filename)
            except Exception:
                logger.exception("Failed to build or post the government MU ranking %s", label)

    @staticmethod
    def _mu_article(tr: Translator, span: dict, now: datetime, mu_week: dict) -> str:
        """The MU article of `mu_week` (_read_mu_week), with warnings for the MUs, leagues and histories it lacks."""
        mus, base_day = mu_week["mus"], mu_week["base_day"]
        no_history = sum(
            1 for mu_id, mu in mus.items()
            if any(
                mu_gain(mu, mu_week[kind].get(mu_id), ranking_type, base_day) is None
                for kind, ranking_type in (("bounty", "muBounty"), ("contracts", "muMercenaryEarnings"))
            )
        )
        warnings = {
            "mus": len(set(mu_week["ids"]) - set(mus)),
            "leagues": sum(1 for mu_id in mus if mu_id not in mu_week["leagues"]),
            "history": no_history,
        }
        return build_mu_article(tr, span, now, mu_week, warnings)

    async def _company_top(self, owners: set[str]) -> tuple[list[tuple[str, str, str, str, float]] | None, int]:
        """(The COMPANY_TOP most profitable companies of `owners`, how many owners' companies could not be read).

        Entries are (company id, owner id, company name, item code, profit per day) as company_profits estimates
        them; None when the money values of production could not be read. Requests: the owners' company listings
        (50 per request), every company's roster (employee.getCompanyRoster, 50 per request: ~2,000 Romanian
        companies took 48 requests and 2.3 s [observed 2026-12-14]) and the shown companies' names.
        """
        if not owners:
            return [], 0
        listings, pp_values = await asyncio.gather(
            warera.companies.get_ids_owned_by_many(sorted(owners)), warera.game.get_pp_money_values(),
        )
        if not pp_values:
            logger.warning("Government ranking: production money values unavailable; no company top")
            return None, 0
        company_owners = {company_id: owner for owner, ids in listings.items() for company_id in ids}
        rosters = await warera.companies.get_rosters(list(company_owners))
        unread = (owners - set(listings)) | {
            owner for company_id, owner in company_owners.items() if company_id not in rosters
        }
        top = company_profits(rosters, company_owners, pp_values)[:COMPANY_TOP]
        names = await warera.companies.get_many([company_id for company_id, *_ in top])
        return [
            (company_id, owner, (names.get(company_id) or {}).get("name") or "?", item, profit)
            for company_id, owner, item, profit in top
        ], len(unread)

    async def _romania_article(
        self, tr, texts, span, now, country_id, damages, wealth_ranking, donations, romanians,
        snapshot, bounty_span, users, period_start, leagues=None,
    ) -> str:
        """The Romania article; loads its players into `users` for the diaspora article to reuse.

        Players last connected before `period_start` (None: no filter) are left out of the damage values.
        `leagues` (weekly; see _post_articles) adds the league podium of the citizens, None leaves it out.
        """
        wealth = country_values(wealth_ranking, country_id) if wealth_ranking is not None else None
        bounty, span_note, unread = bounty_data(snapshot, bounty_span, romanians)

        # only players with something to rank can appear (all of them, for their level bracket), plus every ranked
        # Romanian citizen for the company top
        await self._load_users([
            *(user_id for values in (damages, donations, bounty) for user_id, value in (values or {}).items() if value > 0),
            *(wealth or {}),
            *romanians,
        ], users)
        # the Romania top is for Romanian citizens only: donors from other countries are dropped, and so is a
        # ranked player whose citizenship changed after the ranking recorded their country
        damages = _active_damages(citizens_only(damages, users, country_id), users, period_start, "Romania")
        donations = citizens_only(donations, users, country_id)
        wealth = citizens_only(wealth, users, country_id)
        bounty = citizens_only(bounty, users, country_id)

        citizens = {user_id for user_id, user in users.items() if user.get("country") == country_id}
        companies, unread_companies = await self._company_top(citizens)
        missing = (
            missing_that_matter(damages, users, DAMAGE_BRACKETS, DAMAGE_TOP)
            | missing_that_matter(donations, users, DONATION_BRACKETS, DONATION_TOP)
            | missing_that_matter(bounty, users, ALL_LEVELS, BOUNTY_TOP)
            | missing_that_matter(wealth, users, ALL_LEVELS, WEALTH_TOP)
            # any Romanian who failed to load could be missing from the company top
            | {user_id for user_id in romanians if user_id not in users}
        )
        data = {
            "damages": damages,
            "donations": donations,
            "wealth": wealth,
            "bounty": bounty,
            "companies": companies,
            "bounty_span": span_note,
        }
        warnings = {"players": len(missing), "battles": unread, "companies": unread_companies}
        if leagues is not None:
            boards, candidates = leagues
            # without the damage ranking the candidates are unknown, so the podium is too
            data["podium"] = league_podium(boards, citizens) if damages is not None else None
            warnings["leagues"] = unread_league_players(boards, candidates & citizens)
        return build_article(tr, texts, span, now, data, users, warnings)

    async def _diaspora_article(
        self, tr, texts, span, now, country_id, diaspora, diaspora_users, donations, snapshot, bounty_span, users,
        period_start, leagues,
    ) -> str:
        """The diaspora article: candidates who aren't Romanian citizens, with their citizenship on each line.

        Weekly damage and wealth are the `rankings` values of `diaspora_users` (the candidates loaded before
        the battle sync); a candidate missing there has no value and counts as possibly missing. A profile's
        weekly damage is stale for a player who stopped playing, so players last connected before
        `period_start` are left out of the damage values. `donations` are every donation to Romania this week
        ({donor id: total}, None when unavailable), of which the article keeps the diaspora's; `leagues` is as in
        _post_articles.
        """
        candidates, _, warnings = diaspora
        for user_id, user in diaspora_users.items():
            users.setdefault(user_id, user)
        await self._load_users(list(candidates), users)
        abroad = {
            user_id for user_id in candidates
            if user_id in users and users[user_id].get("country") != country_id
        }
        # players who failed to load can't be placed or ranked; they count as possibly missing below
        unknown = {user_id for user_id in candidates if user_id not in users}
        damages = _active_damages(
            restrict(user_ranking_values(diaspora_users, "weeklyUserDamages"), abroad), users, period_start, "diaspora",
        )
        wealth = restrict(user_ranking_values(diaspora_users, "userWealth"), abroad)
        donations = restrict(donations, abroad)
        bounty, span_note, unread = bounty_data(snapshot, bounty_span, abroad | unknown)
        companies, unread_companies = await self._company_top(abroad)

        places = {}
        for user_id in abroad:
            country = self._countries.get(users[user_id].get("country"))
            if country is None:
                places[user_id] = tr("gov_weekly_ranking.no_citizenship")
            else:
                places[user_id] = f"{country_flag(country)} {country.get('name', '')}".strip()

        missing = (
            missing_that_matter(damages, users, DAMAGE_BRACKETS, DAMAGE_TOP)
            | missing_that_matter(bounty, users, ALL_LEVELS, BOUNTY_TOP)
            | missing_that_matter(wealth, users, ALL_LEVELS, WEALTH_TOP)
            # any candidate without a weekly value (not loaded before the sync, which includes every candidate who
            # failed to load) could be missing from a top
            | {user_id for user_id in candidates if user_id not in diaspora_users}
        )
        data = {
            "damages": damages,
            "donations": donations,
            "wealth": wealth,
            "bounty": bounty,
            "companies": companies,
            "bounty_span": span_note,
        }
        warnings = {**warnings, "players": len(missing), "battles": unread, "companies": unread_companies}
        if leagues is not None:
            boards, league_candidates = leagues
            data["podium"] = league_podium(boards, abroad)
            warnings["leagues"] = unread_league_players(boards, league_candidates & abroad)
        return build_diaspora_article(tr, texts, span, now, data, users, places, warnings)

    @gov_weekly_ranking.before_loop
    async def before_gov_weekly_ranking(self):
        """Wait until the bot is ready before the first weekly run."""
        await self.bot.wait_until_ready()

    @gov_monthly_ranking.before_loop
    async def before_gov_monthly_ranking(self):
        """Wait until the bot is ready before the first monthly run."""
        await self.bot.wait_until_ready()

    @gov_battle_tracker.before_loop
    async def before_gov_battle_tracker(self):
        """Wait until the bot is ready before the first tracker run."""
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    """Load the government rankings cog (discord.py extension entry point)."""
    await bot.add_cog(GovRankingsJob(bot))
