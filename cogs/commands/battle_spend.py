"""/battle_spend: Romania's treasury cash flow around one battle's bounty.

For one battle (link or id) and one side (default: Romania's own side) the command shows:

- the bounty collected by the fighters of that side, grouped by their **current** citizenship, with how many
  fighters each country had; countries under ``SMALL_COUNTRY_BOUNTY`` (50) are only counted, with their
  fighters, on one line;
- the money Romania's treasury received from other countries' transfers (``countryMoneyTransfer``) while the
  battle ran, per sender country;
- the money donated to Romania's treasury in the same window (only citizens can donate to their own country,
  so these are Romanian players);
- the final balance: transfers received + donations - bounty paid.

The API records no bounty-spend transaction and no funder for a side's bounty: Romania's ledger holds only
``donation``, ``trading`` and ``countryMoneyTransfer`` items [observed 2026-12-14]. So the spend is rebuilt from
what the fighters collected, and the command assumes Romania's treasury funded the chosen side's bounty. The
balance compares cash flows over the battle's duration (``createdAt`` to ``endedAt``, or now while it is
active); it is not a profit for that battle, because money sent before the battle or bounties of other battles
in the same window are not matched.

Bounty per fighter: the side's ``battleRanking`` money ranking (bounty + contract pay) lists everyone paid, and
``battleLootSummary`` splits it (``totalMoneyFromBounty``), but per battle rather than per side. The bounty
counted for a fighter is min(side money, bounty from the summary), which is exact unless the player was paid
on both sides. The rest of the side's money is contract pay, shown apart because it is not treasury money.

A run costs about one request per 100 paid fighters for the ranking, plus one per 50 fighters for the loot
summaries and one per 50 for their citizenship, plus the ledger pages (about 1 per 2 days back to the battle's
start; at most ``MAX_LEDGER_ITEMS`` items). Runs are serialized, a run in progress for the same battle is
shared, and results are cached (ended battles 1 h, active ones 2 min, errors 1 min). The reply is public and
nobody is pinged; errors go only to the caller.
"""
import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from cogs.commands.fight_wealth import _messages, _pack
from cogs.commands.loot_targets import BATTLE_ID_RE, battle_title
from cogs.commands.mu_order_alignment import COUNTRY_NAME, TOURNAMENT_BATTLE_TYPE
from utils.api import warera
from utils.common import country_with_flag
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

SIDES = ("attacker", "defender")
LEDGER_TYPES = ["donation", "countryMoneyTransfer"]
# Romania's donations + transfers run at ~55 items a day [observed 2026-12-14], so 5,000 items reach back about
# three months at 50 requests; an older battle gets a warning instead of an unbounded read
MAX_LEDGER_ITEMS = 5000
COUNTRIES_TTL = 3600
ENDED_RESULT_TTL = 3600
ACTIVE_RESULT_TTL = 120
# an error is kept briefly too, so retries during an API outage don't repeat a ~45-request run each time
ERROR_RESULT_TTL = 60
EMBED_TOTAL_LIMIT = 4000
# countries whose fighters collected less than this are not listed one by one, only counted (user request)
SMALL_COUNTRY_BOUNTY = 50
EMBED_FIELD_LIMIT = 25
COLOR_SURPLUS = discord.Color.green()
COLOR_DEFICIT = discord.Color.red()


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


def format_rate(value: float) -> str:
    """A bounty rate per 1k damage with up to 4 decimals ("0.03", "0.025")."""
    return f"{value:.4f}".rstrip("0").rstrip(".")


def pick_side(battle: dict, country_id: str, requested: str | None) -> str | None:
    """`requested` when it is a side, else the side `country_id` fights on, else None."""
    if requested in SIDES:
        return requested
    for side in SIDES:
        if str((battle.get(side) or {}).get("country") or "") == str(country_id):
            return side
    return None


def battle_window(battle: dict, now: datetime) -> tuple[datetime | None, datetime, bool]:
    """(start, end, active): the battle's createdAt, its endedAt (now while it is active), and whether it is active.

    start is None when the battle has no readable createdAt. An ended battle without endedAt falls back to
    updatedAt, which the API sets a few seconds after the end [observed 2026-12-14].
    """
    start = _parse_time(battle.get("createdAt"))
    active = bool(battle.get("isActive"))
    end = None if active else _parse_time(battle.get("endedAt") or battle.get("updatedAt"))
    return start, end or now, active


def bounty_by_user(ranking: list[dict], summaries: dict, battle_id: str) -> tuple[dict[str, float], float, set[str]]:
    """Each paid fighter's bounty on the side, the side's contract pay, and the fighters whose summary is unread.

    Args:
        ranking: The side's money ranking items (``user``, ``value`` = bounty + contract pay on that side).
        summaries: ``warera.battles.get_loot_summaries_many`` result: {(battle id, user id): summary or None};
            None means no hits (404), a missing pair a failed read.
        battle_id: The battle the ranking belongs to.

    Returns:
        ({user id: bounty > 0}, contract pay total, user ids whose summary could not be read). A fighter's
        bounty is min(side money, ``totalMoneyFromBounty``), because the summary covers both sides.
    """
    bounty: dict[str, float] = {}
    contract = 0.0
    unread: set[str] = set()
    for entry in ranking:
        user_id = str(entry.get("user") or "")
        money = _number(entry.get("value"))
        if not user_id or money <= 0:
            continue
        key = (battle_id, user_id)
        if key not in summaries:
            unread.add(user_id)
            continue
        paid = min(money, _number((summaries[key] or {}).get("totalMoneyFromBounty")))
        if paid > 0:
            bounty[user_id] = bounty.get(user_id, 0.0) + paid
        contract += money - paid
    return bounty, contract, unread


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
class SpendReport:
    """Everything one /battle_spend reply shows; built by `BattleSpend._compute`, rendered by `build_embeds`."""

    battle: dict
    side: str
    start: datetime
    end: datetime
    active: bool
    countries: list[tuple[str | None, float, int]]
    contract_total: float
    ledger: Ledger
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
    def balance(self) -> float:
        """Transfers received + donations - bounty paid."""
        return self.ledger.transfers + self.ledger.donations - self.bounty_total


def _split(title: str, description: str, fields: list[tuple[str, str]], footer: str,
           color: discord.Color) -> list[discord.Embed]:
    """The fields in as many embeds as EMBED_TOTAL_LIMIT and EMBED_FIELD_LIMIT need, titled "(i/N)" when several.

    The description goes on the first embed only; no field is dropped.
    """
    base = len(title) + len(footer) + 8
    pages: list[list[tuple[str, str]]] = [[]]
    size = base + len(description)
    for name, value in fields:
        cost = len(name) + len(value)
        if pages[-1] and (size + cost > EMBED_TOTAL_LIMIT or len(pages[-1]) >= EMBED_FIELD_LIMIT):
            pages.append([])
            size = base
        pages[-1].append((name, value))
        size += cost
    embeds = []
    for index, page in enumerate(pages):
        page_title = title if len(pages) == 1 else f"{title} ({index + 1}/{len(pages)})"
        embed = discord.Embed(title=page_title, description=description if index == 0 else None, color=color)
        for name, value in page:
            embed.add_field(name=name, value=value, inline=False)
        embed.set_footer(text=footer)
        embeds.append(embed)
    return embeds


def build_embeds(report: SpendReport, country_names: dict[str, str], tr: Translator) -> list[discord.Embed]:
    """The reply embeds, split over several when the fields don't fit in one.

    Battle, side and window go in the description. The fields are transfers, donations, the balance and any
    data warnings first, then the bounty per country last, because that list can be long and would otherwise
    push the balance onto a later embed. Countries under SMALL_COUNTRY_BOUNTY are summed into one line that
    gives only how many countries and fighters they are.
    """
    unknown = tr("common.unknown")

    def country(country_id: str | None) -> str:
        return country_with_flag(country_names.get(country_id or ""), left=True, unknown=unknown)

    def stamp(moment: datetime) -> str:
        # Discord renders the timestamp in each reader's own timezone and language
        return f"<t:{int(moment.timestamp())}:f>"

    side_data = report.battle.get(report.side) or {}
    description = [
        battle_title(report.battle, country_names, tr),
        tr("battle_spend.side", side=tr(f"common.side.{report.side}"), country=country(str(side_data.get("country") or ""))),
        tr("battle_spend.window_active", start=stamp(report.start)) if report.active
        else tr("battle_spend.window", start=stamp(report.start), end=stamp(report.end)),
    ]
    if side_data.get("bountyEffectiveAt"):
        description.append(tr("battle_spend.bounty_rate", rate=format_rate(_number(side_data.get("moneyPer1kDamages")))))
        if report.active and _number(side_data.get("moneyPool")) > 0:
            description.append(tr("battle_spend.bounty_pool", pool=format_money(_number(side_data.get("moneyPool")))))
    else:
        description.append(tr("battle_spend.no_bounty"))
    description.append(tr("battle_spend.assumption"))

    fields: list[tuple[str, str]] = []
    ledger = report.ledger
    transfer_lines = [tr("battle_spend.transfers_total", total=format_money(ledger.transfers), count=ledger.transfer_count)]
    transfer_lines += [
        tr("battle_spend.sender_line", country=country(sender), amount=format_money(amount))
        for sender, amount in sorted(ledger.senders.items(), key=lambda item: -item[1])
    ]
    fields += _pack(tr("battle_spend.transfers_title"), transfer_lines)

    fields.append((tr("battle_spend.donations_title"), tr(
        "battle_spend.donations_total", total=format_money(ledger.donations), count=ledger.donation_count,
        donors=len(ledger.donors),
    )))

    marker = "🟢" if report.balance >= 0 else "🔴"
    fields.append((tr("battle_spend.balance_title"), "\n".join([
        tr("battle_spend.balance_line", transfers=format_money(ledger.transfers), donations=format_money(ledger.donations),
           bounty=format_money(report.bounty_total), balance=f"{marker} {format_money(report.balance)}"),
        tr("battle_spend.balance_note"),
    ])))

    warnings = []
    if report.unread_fighters:
        warnings.append(tr("battle_spend.warning_unread", count=report.unread_fighters))
    if report.unloaded_fighters:
        warnings.append(tr("battle_spend.warning_unloaded", count=report.unloaded_fighters, unknown=unknown))
    if report.ledger_truncated:
        warnings.append(tr("battle_spend.warning_ledger"))
    if warnings:
        fields += _pack(tr("battle_spend.warnings_title"), warnings)

    bounty_lines = [tr("battle_spend.bounty_total", total=format_money(report.bounty_total), fighters=report.fighters)]
    if report.countries:
        bounty_lines += [
            tr("battle_spend.country_line", country=country(country_id), amount=format_money(total), fighters=fighters)
            for country_id, total, fighters in report.countries if total >= SMALL_COUNTRY_BOUNTY
        ]
        # user request: countries that collected little are only counted, with their players, on one line
        small = [fighters for _, total, fighters in report.countries if total < SMALL_COUNTRY_BOUNTY]
        if small:
            bounty_lines.append(tr("battle_spend.small_countries", limit=format_money(SMALL_COUNTRY_BOUNTY),
                                   countries=len(small), fighters=sum(small)))
    else:
        bounty_lines.append(tr("battle_spend.no_bounty_paid"))
    # the side's money minus the bounty leaves float dust (~1e-10) when nobody had a contract
    if report.contract_total >= 0.005:
        bounty_lines.append(tr("battle_spend.contract_note", amount=format_money(report.contract_total)))
    fields += _pack(tr("battle_spend.bounty_title"), bounty_lines)

    color = COLOR_SURPLUS if report.balance >= 0 else COLOR_DEFICIT
    return _split(tr("battle_spend.title"), "\n".join(description), fields, tr("battle_spend.footer"), color)


class BattleSpend(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._country_names: dict[str, str] = {}
        self._country_id: str | None = None
        self._countries_at = 0.0
        # (battle id, requested side or "") -> (expiry on the monotonic clock, report)
        self._results: dict[tuple[str, str], tuple[float, SpendReport]] = {}
        # a run in progress, shared by every request for the same battle and side
        self._inflight: dict[tuple[str, str], asyncio.Task] = {}
        # one run at a time: a big battle takes ~45 requests of the 100/min the background jobs share
        self._lock = asyncio.Lock()

    def cog_unload(self):
        """Cancel runs still in progress."""
        for task in self._inflight.values():
            task.cancel()

    async def _load_countries(self) -> bool:
        """Refresh the country names and COUNTRY_NAME's id when stale; False when no country list is known."""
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
            if name.lower() == COUNTRY_NAME.lower():
                self._country_id = country_id
        self._countries_at = time.monotonic()
        return True

    async def _get_report(self, battle_id: str, side: str | None) -> SpendReport | str:
        """The cached report, the run already in progress for it, or a new run; an error key on failure."""
        key = (battle_id, side or "")
        now = time.monotonic()
        cached = self._results.get(key)
        if cached and now < cached[0]:
            return cached[1]
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._compute(key))
            self._inflight[key] = task
            task.add_done_callback(lambda _task, done_key=key: self._inflight.pop(done_key, None))
        # shielded: a caller whose interaction is cancelled must not cancel the run others wait for
        return await asyncio.shield(task)

    def _store(self, key: tuple[str, str], result: SpendReport | str) -> None:
        """Cache `result`: a report for ACTIVE_RESULT_TTL or ENDED_RESULT_TTL, an error key for ERROR_RESULT_TTL."""
        if isinstance(result, SpendReport):
            ttl = ACTIVE_RESULT_TTL if result.active else ENDED_RESULT_TTL
        else:
            ttl = ERROR_RESULT_TTL
        now = time.monotonic()
        self._results = {k: v for k, v in self._results.items() if v[0] > now}
        self._results[key] = (now + ttl, result)

    async def _compute(self, key: tuple[str, str]) -> SpendReport | str:
        """Read the battle, its side's money ranking and loot summaries, the fighters and Romania's ledger.

        `key` is (battle id, requested side or ""). Returns the report, or an error key under
        ``battle_spend.error``, and caches it here rather than in the caller, so a run whose every waiter was
        cancelled is still kept. Never raises except on cancellation.
        """
        battle_id, requested_side = key
        try:
            async with self._lock:
                result = await self._read(battle_id, requested_side or None)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("battle_spend failed for battle %s", battle_id)
            result = "fetch_failed"
        self._store(key, result)
        return result

    async def _read(self, battle_id: str, requested_side: str | None) -> SpendReport | str:
        """The body of `_compute`, run under the lock."""
        battle, countries_loaded = await asyncio.gather(warera.battles.get(battle_id), self._load_countries())
        if not isinstance(battle, dict) or not battle or not countries_loaded or not self._country_id:
            return "fetch_failed"
        if battle.get("type") == TOURNAMENT_BATTLE_TYPE:
            return "tournament"
        side = pick_side(battle, self._country_id, requested_side)
        if side is None:
            return "not_a_side"
        start, end, active = battle_window(battle, datetime.now(timezone.utc))
        if start is None:
            return "fetch_failed"

        # the ledger is filtered against createdAt strings, so pass the battle's own string (same format)
        ranking, transactions = await asyncio.gather(
            warera.battles.get_ranking(battle_id, "money", "user", side),
            warera.market.get_country_transactions(self._country_id, LEDGER_TYPES, str(battle["createdAt"]),
                                                   max_items=MAX_LEDGER_ITEMS),
        )
        if ranking is None or transactions is None:
            return "fetch_failed"

        paid = [str(entry["user"]) for entry in ranking if entry.get("user") and _number(entry.get("value")) > 0]
        summaries = await warera.battles.get_loot_summaries_many([(battle_id, user_id) for user_id in paid]) if paid else {}
        bounty, contract, unread = bounty_by_user(ranking, summaries or {}, battle_id)
        if paid and len(unread) == len(set(paid)):
            return "fetch_failed"
        users = (await warera.users.get_many(list(bounty)) or {}) if bounty else {}

        return SpendReport(
            battle=battle,
            side=side,
            start=start,
            end=end,
            active=active,
            countries=country_totals(bounty, users),
            contract_total=contract,
            ledger=ledger_totals(transactions, self._country_id, start, end),
            unread_fighters=len(unread),
            unloaded_fighters=len(set(bounty) - set(users)),
            ledger_truncated=len(transactions) >= MAX_LEDGER_ITEMS,
        )

    @app_commands.command(
        name="battle_spend",
        description="Bounty Romania paid in a battle, per fighters' country, with transfers, donations and balance.",
    )
    @app_commands.describe(
        battle="Battle link or id",
        side="Side whose bounty to count (default: Romania's side)",
    )
    @app_commands.choices(side=[
        app_commands.Choice(name="attacker", value="attacker"),
        app_commands.Choice(name="defender", value="defender"),
    ])
    async def battle_spend_command(self, interaction: discord.Interaction, battle: str,
                                   side: app_commands.Choice[str] | None = None):
        match = BATTLE_ID_RE.search((battle or "").strip())
        if not match:
            await interaction.response.defer(ephemeral=True)
            tr = await get_translator(interaction.guild_id)
            await interaction.followup.send(tr("battle_spend.invalid_battle"), ephemeral=True)
            return
        await interaction.response.defer()
        tr = await get_translator(interaction.guild_id)

        result = await self._get_report(match.group(1), side.value if side else None)
        if isinstance(result, str):
            # the first followup after a public defer would replace the public "thinking" message, ignoring
            # ephemeral; delete that message first so the error reaches only the caller
            try:
                await interaction.delete_original_response()
            except discord.HTTPException:
                logger.debug("battle_spend: could not delete the deferred response", exc_info=True)
            await interaction.followup.send(tr(f"battle_spend.error.{result}"), ephemeral=True)
            return
        for message_embeds in _messages(build_embeds(result, self._country_names, tr)):
            await interaction.followup.send(embeds=message_embeds)


async def setup(bot: commands.Bot):
    """Extension entry point for bot.load_extension."""
    await bot.add_cog(BattleSpend(bot))
