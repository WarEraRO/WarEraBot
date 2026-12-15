"""/battle_spend: both sides' treasury cash flow around one battle's bounty.

For one battle (link or id) the command shows, for the attacker and the defender side by side (two inline columns):

- the side's totals: bounty rate, transfers received and donations to the side's country's treasury while the
  battle ran, bounty collected by the side's fighters, the balance (transfers + donations - bounty) and the
  side's contract pay (mercenary money, not treasury money);
- the transfers each treasury received (``countryMoneyTransfer``), per sender country;
- the bounty collected on each side, grouped by the fighters' **current** citizenship, with how many fighters each
  country had; countries under ``SMALL_COUNTRY_BOUNTY`` (50), and those that don't fit, are summed on one last line.

The API records no bounty-spend transaction and no funder for a side's bounty: a country's ledger holds only
``donation``, ``trading`` and ``countryMoneyTransfer`` items [observed 2026-12-14]. So the spend is rebuilt from
what the fighters collected, and each side's bounty is assumed to be paid by that side's own country. The balance
compares cash flows over the battle's duration (``createdAt`` to ``endedAt``, or now while it is active); it is
not a profit for that battle, because money sent before the battle or bounties of other battles in the same
window are not matched. A side without a country (never observed outside tournaments) is shown without a ledger.

Bounty per fighter: each side's ``battleRanking`` money ranking (bounty + contract pay) lists everyone paid on it,
and ``battleLootSummary`` gives the fighter's bounty (``totalMoneyFromBounty``) for the whole battle. A fighter
paid on one side gets min(side money, bounty); a fighter paid on both sides has the bounty split between the sides
in proportion to their money on each (each share capped at that side's money), so it is never counted twice. The
rest of a side's money is contract pay.

Layout: Discord puts up to three inline fields on a row, and two take half the width each, so every attacker /
defender pair is followed, before the next pair, by a full-width zero-width "breaker" field. On phones inline fields
stack, so every column field is named after its country. The reply is a single embed with one field per column
per list (user requests, 2026-12-15): each side lists as many of its top countries as fit in one field and sums
the rest on its last line ("(i/n)" names appear only in the multi-embed fallback).

A run costs about one request per 100 paid fighters per side for the rankings, plus one per 50 fighters for the
loot summaries and one per 50 for their citizenship, plus each side's ledger pages (at most ``MAX_LEDGER_ITEMS``
items each). The WarEra client waits when the shared rate-limit window runs out. Runs are serialized, a run in
progress for the same battle is shared, and results are cached (ended battles 1 h, active ones 2 min, errors
1 min). The reply is public and nobody is pinged; errors go only to the caller.
"""
import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from cogs.commands.fight_wealth import _messages
from cogs.commands.loot_targets import BATTLE_ID_RE, battle_title
from cogs.commands.mu_order_alignment import TOURNAMENT_BATTLE_TYPE
from cogs.commands.mu_positions import _unicode_flag
from utils.api import warera
from utils.common import country_with_flag
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

SIDES = ("attacker", "defender")
SIDE_ICONS = {"attacker": "⚔️", "defender": "🛡️"}
LEDGER_TYPES = ["donation", "countryMoneyTransfer"]
# Romania's donations + transfers run at ~55 items a day [observed 2026-12-14], so 5,000 items reach back about
# three months at 50 requests; an older battle (or a busier country's ledger) gets a warning instead of an
# unbounded read
MAX_LEDGER_ITEMS = 5000
COUNTRIES_TTL = 3600
ENDED_RESULT_TTL = 3600
ACTIVE_RESULT_TTL = 120
# an error is kept briefly too, so retries during an API outage don't repeat a ~90-request run each time
ERROR_RESULT_TTL = 60
EMBED_TOTAL_LIMIT = 4000
EMBED_FIELD_LIMIT = 25
EMBED_FIELD_VALUE_LIMIT = 1024
# countries whose fighters collected less than this are not listed one by one, only counted (user request)
SMALL_COUNTRY_BOUNTY = 50
BLANK = "​"
EMBED_COLOR = discord.Color.gold()


def _number(value) -> float:
    """`value` as a float; 0.0 when it is missing or not a number."""
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _parse_time(value) -> datetime | None:
    """An API ISO timestamp ("2026-12-01T10:15:08.233Z") as an aware UTC datetime, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def format_money(value: float) -> str:
    """Money with thousands separators and at most 2 decimals ("1,250.5", "-300", "0"); "<0.01" for a positive dust amount."""
    if 0 < value < 0.005:
        return "<0.01"
    text = f"{value:,.2f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def format_whole(value: float) -> str:
    """Money rounded to a whole number with thousands separators ("19,988", "-27,723"), for the narrow columns."""
    rounded = round(value)
    return f"{rounded:,}" if rounded else "0"


def format_rate(value: float) -> str:
    """A bounty rate per 1k damage with up to 4 decimals ("0.03", "0.025")."""
    return f"{value:.4f}".rstrip("0").rstrip(".")


def side_country(battle: dict, side: str) -> str:
    """The id of the country fighting on `side`, or "" when the battle doesn't name one."""
    return str((battle.get(side) or {}).get("country") or "")


def battle_window(battle: dict, now: datetime) -> tuple[datetime | None, datetime, bool]:
    """(start, end, active): the battle's createdAt, its endedAt (now while it is active), and whether it is active.

    start is None when the battle has no readable createdAt. An ended battle without endedAt falls back to
    updatedAt, which the API sets a few seconds after the end [observed 2026-12-14].
    """
    start = _parse_time(battle.get("createdAt"))
    active = bool(battle.get("isActive"))
    end = None if active else _parse_time(battle.get("endedAt") or battle.get("updatedAt"))
    return start, end or now, active


@dataclass
class SideBounty:
    """One side's bounty per fighter, its contract pay, and the fighters whose loot summary could not be read."""

    bounty: dict[str, float] = field(default_factory=dict)
    contract: float = 0.0
    unread: set[str] = field(default_factory=set)


def bounty_by_side(rankings: dict[str, list[dict]], summaries: dict,
                   battle_id: str) -> tuple[dict[str, SideBounty], set[str]]:
    """Each side's bounty per paid fighter and contract pay, and the fighters paid on both sides.

    Args:
        rankings: {side: the side's money ranking items} (``user``, ``value`` = bounty + contract pay on that side).
        summaries: ``warera.battles.get_loot_summaries_many`` result: {(battle id, user id): summary or None};
            None means no hits (404), a missing pair a failed read.
        battle_id: The battle the rankings belong to.

    Returns:
        ({side: SideBounty}, user ids paid on both sides). The summary's ``totalMoneyFromBounty`` covers the
        whole battle: a fighter on one side gets min(side money, bounty); a fighter on both sides gets the
        bounty split in proportion to their money on each side, each share capped at that side's money, so the
        bounty is counted once. A fighter whose summary is unread is listed as unread on every side they were
        paid on and left out of the totals.
    """
    money: dict[str, dict[str, float]] = {side: {} for side in rankings}
    for side, ranking in rankings.items():
        for entry in ranking:
            user_id = str(entry.get("user") or "")
            amount = _number(entry.get("value"))
            if user_id and amount > 0:
                money[side][user_id] = money[side].get(user_id, 0.0) + amount

    result = {side: SideBounty() for side in rankings}
    both: set[str] = set()
    for user_id in set().union(*(set(paid) for paid in money.values())):
        sides = [side for side in money if user_id in money[side]]
        key = (battle_id, user_id)
        if key not in summaries:
            for side in sides:
                result[side].unread.add(user_id)
            continue
        bounty = _number((summaries[key] or {}).get("totalMoneyFromBounty"))
        total = sum(money[side][user_id] for side in sides)
        if len(sides) > 1:
            both.add(user_id)
        for side in sides:
            side_money = money[side][user_id]
            paid = min(side_money, bounty * side_money / total) if len(sides) > 1 else min(side_money, bounty)
            if paid > 0:
                result[side].bounty[user_id] = paid
            result[side].contract += side_money - paid
    return result, both


def country_totals(bounty: dict[str, float], users: dict[str, dict]) -> list[tuple[str | None, float, int]]:
    """(country id or None, bounty, fighters) per citizenship, most bounty first.

    None groups fighters with no citizenship and fighters whose user could not be loaded.
    """
    totals: dict[str | None, tuple[float, int]] = {}
    for user_id, amount in bounty.items():
        country = (users.get(user_id) or {}).get("country")
        key = str(country) if country else None
        total, fighters = totals.get(key, (0.0, 0))
        totals[key] = (total + amount, fighters + 1)
    return sorted(((key, total, fighters) for key, (total, fighters) in totals.items()),
                  key=lambda row: (-row[1], -row[2]))


@dataclass
class Ledger:
    """Treasury money that came in during the window: transfers from other countries and donations."""

    transfers: float = 0.0
    transfer_count: int = 0
    senders: dict[str, float] = field(default_factory=dict)
    donations: float = 0.0
    donation_count: int = 0
    donors: set[str] = field(default_factory=set)


def ledger_totals(transactions: list[dict], country_id: str, start: datetime, end: datetime) -> Ledger:
    """Transfers received by and donations made to `country_id` created between `start` and `end` (both included).

    A ``countryMoneyTransfer`` goes from ``sellerCountryId`` to ``buyerCountryId``, and the country filter lists
    both directions, so only those received count. A ``donation`` to the country has it in ``sellerCountryId``
    and the donor in ``buyerId`` [observed 2026-11-02 / 2026-11-04].
    """
    ledger = Ledger()
    country_id = str(country_id)
    for item in transactions:
        created_at = _parse_time(item.get("createdAt"))
        if created_at is None or created_at < start or created_at > end:
            continue
        money = _number(item.get("money"))
        kind = item.get("transactionType")
        if kind == "countryMoneyTransfer" and str(item.get("buyerCountryId") or "") == country_id:
            sender = str(item.get("sellerCountryId") or "")
            ledger.transfers += money
            ledger.transfer_count += 1
            ledger.senders[sender] = ledger.senders.get(sender, 0.0) + money
        elif kind == "donation" and str(item.get("sellerCountryId") or "") == country_id:
            ledger.donations += money
            ledger.donation_count += 1
            if item.get("buyerId"):
                ledger.donors.add(str(item["buyerId"]))
    return ledger


@dataclass
class SideReport:
    """One side's column: its country, bounty per citizenship, contract pay and its country's ledger.

    `ledger` is None when the side has no country, so there is no treasury to read.
    """

    side: str
    country_id: str
    countries: list[tuple[str | None, float, int]]
    contract_total: float
    ledger: Ledger | None
    unread_fighters: int = 0
    unloaded_fighters: int = 0
    ledger_truncated: bool = False

    @property
    def bounty_total(self) -> float:
        """Bounty collected on the side by every fighter that could be read."""
        return sum(total for _, total, _ in self.countries)

    @property
    def fighters(self) -> int:
        """Fighters who collected bounty on the side."""
        return sum(fighters for _, _, fighters in self.countries)

    @property
    def balance(self) -> float | None:
        """Transfers received + donations - bounty paid; None without a ledger."""
        if self.ledger is None:
            return None
        return self.ledger.transfers + self.ledger.donations - self.bounty_total


@dataclass
class SpendReport:
    """Everything one /battle_spend reply shows; built by `BattleSpend._read`, rendered by `build_embeds`."""

    battle: dict
    start: datetime
    end: datetime
    active: bool
    sides: dict[str, SideReport]
    split_fighters: int = 0


# A layout row: ("full", name, value) is one full-width field; ("pair", (name, value), (name, value)) is an
# attacker / defender pair of inline fields
Row = tuple


def _chunks(lines: list[str]) -> list[str]:
    """Whole lines joined into values of at most EMBED_FIELD_VALUE_LIMIT characters (at least one value)."""
    values: list[str] = []
    value = ""
    for line in lines:
        if value and len(value) + 1 + len(line) > EMBED_FIELD_VALUE_LIMIT:
            values.append(value)
            value = line
        else:
            value = f"{value}\n{line}" if value else line
    values.append(value or BLANK)
    return values


def _pair_rows(label: dict[str, str], lines: dict[str, list[str]]) -> list[Row]:
    """Pair rows of the attacker's and defender's lines, chunk i of each side next to each other.

    Every column field is named after its side's `label`, with "(i/n)" when the side needs several chunks, so the
    columns stay readable when phones stack them. A side with fewer chunks gets blank filler fields.
    """
    chunks = {side: _chunks(lines[side]) for side in SIDES}
    rows: list[Row] = []
    for index in range(max(len(values) for values in chunks.values())):
        pair = []
        for side in SIDES:
            values = chunks[side]
            if index >= len(values):
                pair.append((BLANK, BLANK))
                continue
            name = label[side] if len(values) == 1 else f"{label[side]} ({index + 1}/{len(values)})"
            pair.append((name, values[index]))
        rows.append(("pair", pair[0], pair[1]))
    return rows


def _row_fields(row: Row) -> list[tuple[str, str, bool]]:
    """The (name, value, inline) fields of one layout row."""
    if row[0] == "full":
        return [(row[1], row[2], False)]
    return [(row[1][0], row[1][1], True), (row[2][0], row[2][1], True)]


BREAKER = (BLANK, BLANK, False)


def paginate(title: str, description: str, units: list[list[Row]], footer: str) -> list[discord.Embed]:
    """The units in as many embeds as EMBED_TOTAL_LIMIT and EMBED_FIELD_LIMIT need, titled "(i/N)" when several.

    A unit (e.g. a section header with its first pair) is never split across embeds. Two pair rows in a row on
    one embed get a full-width BREAKER field between them, or Discord would put three inline fields on one row;
    an embed never starts with a breaker. The description goes on the first embed only; nothing is dropped.
    """
    base = len(title) + len(footer) + 8
    pages: list[list[tuple[str, str, bool]]] = [[]]
    size = base + len(description)
    last_pair = False
    for unit in units:
        fields: list[tuple[str, str, bool]] = []
        previous_pair = last_pair
        for row in unit:
            if row[0] == "pair" and previous_pair:
                fields.append(BREAKER)
            fields += _row_fields(row)
            previous_pair = row[0] == "pair"
        cost = sum(len(name) + len(value) for name, value, _ in fields)
        if pages[-1] and (size + cost > EMBED_TOTAL_LIMIT or len(pages[-1]) + len(fields) > EMBED_FIELD_LIMIT):
            pages.append([])
            size = base
            if fields[0] is BREAKER:
                fields = fields[1:]
                cost -= 2 * len(BLANK)
        pages[-1] += fields
        size += cost
        last_pair = previous_pair
    embeds = []
    for index, page in enumerate(pages):
        page_title = title if len(pages) == 1 else f"{title} ({index + 1}/{len(pages)})"
        embed = discord.Embed(title=page_title, description=description if index == 0 else None, color=EMBED_COLOR)
        for name, value, inline in page:
            embed.add_field(name=name, value=value, inline=inline)
        embed.set_footer(text=footer)
        embeds.append(embed)
    return embeds


def sender_lines(ledger: Ledger | None, keep: int, country, tr: Translator) -> list[str]:
    """A side's senders, largest first: the first `keep` listed, the rest summed on one "+N more" last line.

    `country` renders a country id with its flag. Without a ledger or senders: one "no transfers" line.
    """
    if ledger is None or not ledger.senders:
        return [tr("battle_spend.no_senders")]
    ordered = sorted(ledger.senders.items(), key=lambda item: -item[1])
    lines = [tr("battle_spend.sender_line", country=country(sender), amount=format_whole(amount))
             for sender, amount in ordered[:keep]]
    rest = ordered[keep:]
    if rest:
        lines.append(tr("battle_spend.senders_others", count=len(rest),
                        amount=format_whole(sum(amount for _, amount in rest))))
    return lines


def bounty_lines(countries: list[tuple[str | None, float, int]], keep: int, country, tr: Translator) -> list[str]:
    """A side's bounty per citizenship: up to `keep` countries of at least SMALL_COUNTRY_BOUNTY, the rest summed.

    `countries` is `country_totals` output (most bounty first), `country` renders a country id with its flag.
    Every country not listed (under SMALL_COUNTRY_BOUNTY, a user request, or past `keep`, to stay in one embed)
    goes into one last line with how many countries, their bounty and their fighters.
    """
    if not countries:
        return [tr("battle_spend.no_bounty_paid")]
    listed = [row for row in countries if row[1] >= SMALL_COUNTRY_BOUNTY][:keep]
    lines = [tr("battle_spend.country_line", country=country(country_id), amount=format_whole(total), fighters=fighters)
             for country_id, total, fighters in listed]
    # countries are sorted by bounty, so the listed ones are a prefix and the rest is everything after it
    rest = countries[len(listed):]
    if rest:
        lines.append(tr("battle_spend.countries_others", countries=len(rest),
                        amount=format_whole(sum(total for _, total, _ in rest)),
                        fighters=sum(fighters for _, _, fighters in rest)))
    return lines


def _largest_fitting(fits, high: int) -> int | None:
    """The largest n in 0..`high` with fits(n) true, assuming fits is true up to some n and false after; None if fits(0) is false."""
    if not fits(0):
        return None
    low = 0
    while low < high:
        middle = (low + high + 1) // 2
        if fits(middle):
            low = middle
        else:
            high = middle - 1
    return low


def build_embeds(report: SpendReport, country_names: dict[str, str], country_codes: dict[str, str],
                 tr: Translator) -> list[discord.Embed]:
    """The reply embed: the attacker in the left column and the defender in the right one.

    Battle, window, the funding assumption and the balance note go in the description. Then the per-side totals,
    the transfers per sender, any data warnings, and the bounty per citizenship last, because that list can be
    long. Field names carry Unicode flags (built from the country code) and values ``:flag_xx:`` shortcodes.

    The reply is one embed, and each list is one field per column, never "(2/2)" (user requests, 2026-12-15):
    each side lists as many of its top senders and countries as fit in one 1,024-character field (countries
    under SMALL_COUNTRY_BOUNTY never), and the rest of the list is summed on its last line; senders are cut
    further only if even no country lines would fit the embed. Only when the summary lines alone exceed the
    limits does `paginate` spread the reply over a second embed instead of dropping data.
    """
    unknown = tr("common.unknown")

    def country(country_id: str | None) -> str:
        return country_with_flag(country_names.get(country_id or ""), left=True, unknown=unknown)

    def stamp(moment: datetime) -> str:
        # Discord renders the timestamp in each reader's own timezone and language
        return f"<t:{int(moment.timestamp())}:f>"

    label: dict[str, str] = {}
    for side in SIDES:
        country_id = report.sides[side].country_id
        flag = _unicode_flag(country_codes.get(country_id))
        name = country_names.get(country_id) or unknown
        label[side] = f"{SIDE_ICONS[side]} {flag} {name}" if flag else f"{SIDE_ICONS[side]} {name}"

    description = [
        battle_title(report.battle, country_names, tr),
        tr("battle_spend.window_active", start=stamp(report.start)) if report.active
        else tr("battle_spend.window", start=stamp(report.start), end=stamp(report.end)),
        tr("battle_spend.assumption"),
        tr("battle_spend.balance_note"),
    ]

    totals: dict[str, list[str]] = {}
    warnings: list[str] = []
    for side in SIDES:
        data = report.sides[side]
        side_data = report.battle.get(side) or {}
        lines = []
        if side_data.get("bountyEffectiveAt"):
            lines.append(tr("battle_spend.bounty_rate", rate=format_rate(_number(side_data.get("moneyPer1kDamages")))))
            if report.active and _number(side_data.get("moneyPool")) > 0:
                lines.append(tr("battle_spend.bounty_pool", pool=format_whole(_number(side_data.get("moneyPool")))))
        elif not data.countries:
            # a side can show bounty payouts but no bountyEffectiveAt / rate (ended battle 6b1fc9e7…, attacker
            # [observed 2026-12-15], cause unknown), so "no bounty" is said only when nobody collected any either
            lines.append(tr("battle_spend.no_bounty"))
        ledger = data.ledger
        if ledger is None:
            lines.append(tr("battle_spend.no_treasury"))
        else:
            lines.append(tr("battle_spend.col_transfers", total=format_whole(ledger.transfers), count=ledger.transfer_count))
            lines.append(tr("battle_spend.col_donations", total=format_whole(ledger.donations), donors=len(ledger.donors)))
        lines.append(tr("battle_spend.col_bounty", total=format_whole(data.bounty_total), fighters=data.fighters))
        if data.balance is not None:
            marker = "🟢" if data.balance >= 0 else "🔴"
            lines.append(tr("battle_spend.col_balance", balance=f"{marker} {format_whole(data.balance)}"))
        # the side's money minus the bounty leaves float dust (~1e-10) when nobody had a contract
        if data.contract_total >= 0.5:
            lines.append(tr("battle_spend.col_contract", amount=format_whole(data.contract_total)))
        totals[side] = lines

        side_warnings = []
        if data.unread_fighters:
            side_warnings.append(tr("battle_spend.warning_unread", count=data.unread_fighters))
        if data.unloaded_fighters:
            side_warnings.append(tr("battle_spend.warning_unloaded", count=data.unloaded_fighters, unknown=unknown))
        if data.ledger_truncated:
            side_warnings.append(tr("battle_spend.warning_ledger"))
        warnings += [tr("battle_spend.warning_side", side=label[side], warning=text) for text in side_warnings]
    if report.split_fighters:
        warnings.append(tr("battle_spend.warning_split", count=report.split_fighters))

    def layout(keep_countries: int, keep_senders: int) -> list[discord.Embed]:
        senders = {side: sender_lines(report.sides[side].ledger, keep_senders, country, tr) for side in SIDES}
        bounty = {side: bounty_lines(report.sides[side].countries, keep_countries, country, tr) for side in SIDES}
        units: list[list[Row]] = [_pair_rows(label, totals)]
        sender_rows = _pair_rows(label, senders)
        units.append([("full", tr("battle_spend.transfers_title"), tr("battle_spend.transfers_note")), sender_rows[0]])
        units += [[row] for row in sender_rows[1:]]
        if warnings:
            units += [[("full", tr("battle_spend.warnings_title") if index == 0 else BLANK, value)]
                      for index, value in enumerate(_chunks(warnings))]
        bounty_rows = _pair_rows(label, bounty)
        units.append([("full", tr("battle_spend.bounty_title"),
                       tr("battle_spend.bounty_note", limit=format_money(SMALL_COUNTRY_BOUNTY))), bounty_rows[0]])
        units += [[row] for row in bounty_rows[1:]]
        return paginate(tr("battle_spend.title"), "\n".join(description), units, tr("battle_spend.footer"))

    def single(embeds: list[discord.Embed]) -> bool:
        return len(embeds) == 1 and len(embeds[0]) <= EMBED_TOTAL_LIMIT

    def one_field(lines: list[str]) -> bool:
        return len("\n".join(lines)) <= EMBED_FIELD_VALUE_LIMIT

    def countries_fit(keep: int) -> bool:
        return all(one_field(bounty_lines(report.sides[side].countries, keep, country, tr)) for side in SIDES)

    def senders_fit(keep: int) -> bool:
        return all(one_field(sender_lines(report.sides[side].ledger, keep, country, tr)) for side in SIDES)

    # user requests (2026-12-15): always one embed, and one field per column per list (no "Romania (2/2)"). Keep
    # as many of each side's top countries (then senders) as fit; the rest of a list is summed on its last line
    most_countries = max(len(report.sides[side].countries) for side in SIDES)
    most_senders = max(len((report.sides[side].ledger or Ledger()).senders) for side in SIDES)
    keep_senders = _largest_fitting(senders_fit, most_senders) or 0
    keep_countries = _largest_fitting(
        lambda keep: countries_fit(keep) and single(layout(keep, keep_senders)), most_countries)
    if keep_countries is None:
        keep_countries = 0
        keep_senders = _largest_fitting(
            lambda keep: senders_fit(keep) and single(layout(0, keep)), most_senders) or 0
    # only when even the summary lines can't fit does paginate fall back to a second embed, rather than lose data
    return layout(keep_countries, keep_senders)


class BattleSpend(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._country_names: dict[str, str] = {}
        self._country_codes: dict[str, str] = {}
        self._countries_at = 0.0
        # battle id -> (expiry on the monotonic clock, report or error key)
        self._results: dict[str, tuple[float, SpendReport | str]] = {}
        # a run in progress, shared by every request for the same battle
        self._inflight: dict[str, asyncio.Task] = {}
        # one run at a time: a big battle takes ~90 requests of the 100/min the background jobs share
        self._lock = asyncio.Lock()

    def cog_unload(self):
        """Cancel runs still in progress."""
        for task in self._inflight.values():
            task.cancel()

    async def _load_countries(self) -> bool:
        """Refresh the country names and codes when stale; False when no country list is known."""
        if self._country_names and time.monotonic() - self._countries_at < COUNTRIES_TTL:
            return True
        countries = await warera.countries.get_all()
        if not countries:
            # a failed refresh keeps the previous list
            return bool(self._country_names)
        for country in countries:
            country_id = str(country.get("_id") or country.get("id") or "")
            name = str(country.get("name") or "")
            if not country_id or not name:
                continue
            self._country_names[country_id] = name
            if country.get("code"):
                self._country_codes[country_id] = str(country["code"])
        self._countries_at = time.monotonic()
        return True

    async def _get_report(self, battle_id: str) -> SpendReport | str:
        """The cached report, the run already in progress for it, or a new run; an error key on failure."""
        now = time.monotonic()
        cached = self._results.get(battle_id)
        if cached and now < cached[0]:
            return cached[1]
        task = self._inflight.get(battle_id)
        if task is None:
            task = asyncio.create_task(self._compute(battle_id))
            self._inflight[battle_id] = task
            task.add_done_callback(lambda _task, done_key=battle_id: self._inflight.pop(done_key, None))
        # shielded: a caller whose interaction is cancelled must not cancel the run others wait for
        return await asyncio.shield(task)

    def _store(self, battle_id: str, result: SpendReport | str) -> None:
        """Cache `result`: a report for ACTIVE_RESULT_TTL or ENDED_RESULT_TTL, an error key for ERROR_RESULT_TTL."""
        if isinstance(result, SpendReport):
            ttl = ACTIVE_RESULT_TTL if result.active else ENDED_RESULT_TTL
        else:
            ttl = ERROR_RESULT_TTL
        now = time.monotonic()
        self._results = {k: v for k, v in self._results.items() if v[0] > now}
        self._results[battle_id] = (now + ttl, result)

    async def _compute(self, battle_id: str) -> SpendReport | str:
        """Read the battle, both sides' money rankings and loot summaries, the fighters and both countries' ledgers.

        Returns the report, or an error key under ``battle_spend.error``, and caches it here rather than in the
        caller, so a run whose every waiter was cancelled is still kept. Never raises except on cancellation.
        """
        try:
            async with self._lock:
                result = await self._read(battle_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("battle_spend failed for battle %s", battle_id)
            result = "fetch_failed"
        self._store(battle_id, result)
        return result

    async def _read(self, battle_id: str) -> SpendReport | str:
        """The body of `_compute`, run under the lock."""
        battle, countries_loaded = await asyncio.gather(warera.battles.get(battle_id), self._load_countries())
        if not isinstance(battle, dict) or not battle or not countries_loaded:
            return "fetch_failed"
        if battle.get("type") == TOURNAMENT_BATTLE_TYPE:
            return "tournament"
        start, end, active = battle_window(battle, datetime.now(timezone.utc))
        if start is None:
            return "fetch_failed"

        async def no_ledger():
            return None

        # each side's money flow is its own country's treasury; a side without a country has none to read.
        # The ledger is filtered against createdAt strings, so pass the battle's own string (same format)
        treasuries = {side: side_country(battle, side) for side in SIDES}
        results = await asyncio.gather(
            *(warera.battles.get_ranking(battle_id, "money", "user", side) for side in SIDES),
            *(warera.market.get_country_transactions(treasuries[side], LEDGER_TYPES, str(battle["createdAt"]),
                                                     max_items=MAX_LEDGER_ITEMS)
              if treasuries[side] else no_ledger() for side in SIDES),
        )
        rankings = dict(zip(SIDES, results[:len(SIDES)]))
        ledgers = dict(zip(SIDES, results[len(SIDES):]))
        if any(ranking is None for ranking in rankings.values()):
            return "fetch_failed"
        if any(ledgers[side] is None for side in SIDES if treasuries[side]):
            return "fetch_failed"

        paid = sorted({str(entry["user"]) for ranking in rankings.values() for entry in ranking
                       if entry.get("user") and _number(entry.get("value")) > 0})
        summaries = await warera.battles.get_loot_summaries_many([(battle_id, user_id) for user_id in paid]) if paid else {}
        by_side, both = bounty_by_side(rankings, summaries or {}, battle_id)
        unread = set().union(*(data.unread for data in by_side.values()))
        if paid and len(unread) == len(paid):
            return "fetch_failed"
        earners = sorted(set().union(*(set(data.bounty) for data in by_side.values())))
        users = (await warera.users.get_many(earners) or {}) if earners else {}

        sides = {}
        for side in SIDES:
            data = by_side[side]
            transactions = ledgers[side]
            sides[side] = SideReport(
                side=side,
                country_id=treasuries[side],
                countries=country_totals(data.bounty, users),
                contract_total=data.contract,
                ledger=ledger_totals(transactions, treasuries[side], start, end) if transactions is not None else None,
                unread_fighters=len(data.unread),
                unloaded_fighters=len(set(data.bounty) - set(users)),
                ledger_truncated=transactions is not None and len(transactions) >= MAX_LEDGER_ITEMS,
            )
        return SpendReport(battle=battle, start=start, end=end, active=active, sides=sides,
                           split_fighters=len(both - unread))

    @app_commands.command(
        name="battle_spend",
        description="Bounty paid on both sides of a battle, per fighters' country, with each side's treasury inflows.",
    )
    @app_commands.describe(battle="Battle link or id")
    async def battle_spend_command(self, interaction: discord.Interaction, battle: str):
        match = BATTLE_ID_RE.search((battle or "").strip())
        if not match:
            await interaction.response.defer(ephemeral=True)
            tr = await get_translator(interaction.guild_id)
            await interaction.followup.send(tr("battle_spend.invalid_battle"), ephemeral=True)
            return
        await interaction.response.defer()
        tr = await get_translator(interaction.guild_id)

        result = await self._get_report(match.group(1))
        if isinstance(result, str):
            # the first followup after a public defer would replace the public "thinking" message, ignoring
            # ephemeral; delete that message first so the error reaches only the caller
            try:
                await interaction.delete_original_response()
            except discord.HTTPException:
                logger.debug("battle_spend: could not delete the deferred response", exc_info=True)
            await interaction.followup.send(tr(f"battle_spend.error.{result}"), ephemeral=True)
            return
        for message_embeds in _messages(build_embeds(result, self._country_names, self._country_codes, tr)):
            await interaction.followup.send(embeds=message_embeds)


async def setup(bot: commands.Bot):
    """Extension entry point for bot.load_extension."""
    await bot.add_cog(BattleSpend(bot))
