"""/pill_summary: what the caller's last Pill buff cost and brought back, plus their other income per day.

User spec (2026-12-17). The command works only during the caller's own Pill debuff, for the buff before it,
whose window is the one /pill_dismantles uses: pilled at `debuffEndAt - debuff - buff`, buff over `buff`
later (`pill_state`). It posts the automatic part publicly with an "Add ammo & food" button. The form's
answers are not stored: the bot recomputes the report and posts a new embed that mentions the player.

Read automatically:

- Fights: every battle that ran during the buff (the active ones plus those ended since it began, created at
  most BATTLE_LOOKBACK before it) and the player's loot record in each (battleLootSummary): hits, green
  (`case1`) and red (`case2`) cases, toolboxes, bounty and contract money. A record covers the whole battle,
  so a battle with hits before or after the buff is counted whole and flagged.
- Pool loot: the `battleLoot` transactions from the pill until now, because pool items arrive when a round
  or battle ends, often after the buff; never past that pill's debuff end, so a button pressed after the
  next pill doesn't count the next buff's loot.

Known limit: when a later page of the active-battle listing fails, `get_active` returns the battles read so
far, so a battle can be missing with no warning.
- Gear: the /pill_dismantles valuation of the items dismantled during the buff (item value minus scrap).
- The Pill itself (one `cocain`), and the number of meals: a full Hunger bar at the pill plus its regen over
  the buff (each meal costs 1 Hunger).

Entered by the player in the form: the bullets used per ammo type, the food type, and the manager job (a
company link, checked with manager.getByCompanyId, or the daily pay).

Other income per day, estimated: the owned companies' rosters (hourly production valued at the money per
production point of the product, minus wages and manager pay, times 24, as the government's company top
does), self-work (all Energy regen spent on work in the best-valued company) and the daily missions' money
and case once today's were claimed.

Every price is the average unit price of the item's last SALES_SAMPLE market sales, stats ignored.
"""
import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands

from cogs.commands.pill_dismantles import (
    SALES_SAMPLE,
    _reply_private,
    api_time,
    buff_window,
    group_dismantles,
    in_window,
    parse_time,
    unit_price,
    value_groups,
)
from cogs.commands.progression import resolve_player_id
from cogs.tasks.military_unit_daily_report import PILL_CODE, _pill_settings, pill_state
from utils.api import warera
from utils.common import to_local
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

AMMO_CODES = ("lightAmmo", "ammo", "heavyAmmo")
FOOD_CODES = ("bread", "steak", "cookedFish")
# case1 = green, case2 = red (user-confirmed 2026-12-17)
CASE_CODES = ("case1", "case2")
# battles last up to ~22 h [observed 2026-12-17], so one created 2 days before the pill is the oldest that
# can still have been running during the buff
BATTLE_LOOKBACK = timedelta(days=2)
# a report is reused for this long, so a form sent soon after the command reads nothing again
REPORT_TTL = 600
MAX_COUNT = 1_000_000
MAX_MANAGER_PAY = 1_000_000
EMBED_LIMIT = 4000
EMBED_COLOR = discord.Color.purple()
LABEL_WIDTH = 16
QTY_WIDTH = 7
MONEY_WIDTH = 9
TIME_FORMAT = "%d.%m %H:%M"
# Discord limits: modal title and field label 45 characters, field description 100
TITLE_LIMIT = 45
LABEL_LIMIT = 45
DESCRIPTION_LIMIT = 100
OBJECT_ID = re.compile(r"[a-f\d]{24}")


def _number(value) -> float:
    """`value` as a float when it is a real number, else 0."""
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _value(value) -> float | None:
    """`value` as a float when it is a real number, else None."""
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def candidate_battles(battles, start: datetime, end: datetime) -> list[str]:
    """Ids of the battles that may have been fought during [start, end): created before the end, not ended before the start."""
    ids = []
    for battle in battles or []:
        battle_id = battle.get("_id")
        created = parse_time(battle.get("createdAt"))
        ended = parse_time(battle.get("endedAt"))
        if not battle_id or created is None or created >= end or (ended is not None and ended < start):
            continue
        ids.append(str(battle_id))
    return list(dict.fromkeys(ids))


def battle_totals(summaries, start: datetime, end: datetime) -> dict:
    """The player's loot records summed over the battles they hit during [start, end).

    A record's `createdAt` is the player's first hit in the battle and `updatedAt` the last [observed
    2026-12-17]. Records with every hit outside the window are skipped; the others count whole, and the
    ones with hits outside it are counted in `partial`.
    """
    totals = {"battles": 0, "partial": 0, "hits": 0, "damage": 0, "case1": 0, "case2": 0, "toolboxes": 0,
              "bounty": 0.0, "contract": 0.0}
    for summary in summaries:
        first = parse_time(summary.get("createdAt"))
        last = parse_time(summary.get("updatedAt")) or first
        if first is None or first >= end or last < start:
            continue
        totals["battles"] += 1
        totals["partial"] += first < start or last >= end
        totals["hits"] += int(_number(summary.get("hits")))
        totals["damage"] += int(_number(summary.get("totalDmg")))
        totals["case1"] += int(_number(summary.get("case1Count")))
        totals["case2"] += int(_number(summary.get("case2Count")))
        totals["toolboxes"] += int(_number(summary.get("toolboxCount")))
        totals["bounty"] += _number(summary.get("totalMoneyFromBounty"))
        totals["contract"] += _number(summary.get("totalMoneyFromContract"))
    return totals


def loot_counts(transactions) -> dict[str, int]:
    """Pool items received, {item code: quantity}, from `battleLoot` transactions."""
    counts: dict[str, int] = {}
    for transaction in transactions:
        code = transaction.get("itemCode")
        if code:
            counts[code] = counts.get(code, 0) + int(_number(transaction.get("quantity")) or 1)
    return counts


def priced_sum(counts: dict[str, int], prices: dict) -> tuple[float, bool]:
    """(Σ count × price over the priced codes, whether any code had no price)."""
    total, unknown = 0.0, False
    for code, count in counts.items():
        price = prices.get(code)
        if price is None:
            unknown = True
        else:
            total += count * price
    return total, unknown


def _regen(bar: dict, regen_divisor: float) -> float:
    """A bar's hourly regen: the API's `hourlyBarRegen`, else its total divided by gameConfig `regenDividedBy`."""
    regen = _value(bar.get("hourlyBarRegen"))
    return regen if regen is not None else _number(bar.get("total")) / regen_divisor


def food_estimate(user: dict, buff: timedelta, game_config: dict) -> int:
    """Meals a player can eat during a buff: a full Hunger bar at the pill plus its regen over the buff.

    Every meal costs 1 Hunger whatever the food, so this is the most they can eat (user's rule, 2026-12-17).
    """
    hunger = (user.get("skills") or {}).get("hunger") or {}
    regen_divisor = _number((game_config.get("user") or {}).get("regenDividedBy")) or 10
    hours = buff.total_seconds() / 3600
    return int(_number(hunger.get("total")) + _regen(hunger, regen_divisor) * hours)


def company_income(rosters: dict, pp_values: dict) -> tuple[float, int]:
    """(money per day of the companies whose product has a value, how many those are).

    Per company: 24 × (hourly production × money per production point of its product − wages − manager pay),
    losses included. The owner's own work and the toolboxes employees find are not counted.
    """
    total, valued = 0.0, 0
    for roster in rosters.values():
        hourly = roster.get("hourly") or {}
        value = _value(pp_values.get(hourly.get("itemCode")))
        if value is None:
            continue
        total += 24 * (_number(hourly.get("production")) * value - _number(hourly.get("wageCost"))
                       - _number(hourly.get("managerCost")))
        valued += 1
    return total, valued


def best_product(rosters: dict, pp_values: dict) -> tuple[str, float] | None:
    """(item code, money per production point) of the best-valued product among the companies, or None."""
    best = None
    for roster in rosters.values():
        code = (roster.get("hourly") or {}).get("itemCode")
        value = _value(pp_values.get(code))
        if value is not None and (best is None or value > best[1]):
            best = (code, value)
    return best


def self_work_income(user: dict, game_config: dict, point_value: float) -> float:
    """Money per day if all of the player's Energy regen goes into self-work valued at `point_value` per point.

    Actions per day = Energy regen × 24 / energy per action; each action makes the Production skill total
    in production points.
    """
    skills = user.get("skills") or {}
    rules = game_config.get("user") or {}
    regen_divisor = _number(rules.get("regenDividedBy")) or 10
    cost = _number(rules.get("energyCostPerAction")) or 10
    actions = _regen(skills.get("energy") or {}, regen_divisor) * 24 / cost
    return actions * _number((skills.get("production") or {}).get("total")) * point_value


def daily_mission_reward(user: dict, game_config: dict, now: datetime) -> tuple[float, int] | None:
    """(money, cases) of the daily missions when the player claimed them today (UTC), else None.

    The reward is gameConfig `mission.reward.daily`; a lifetime `claimedAt.daily` since 00:00 UTC means
    today's were claimed. How the reward splits over several missions isn't in the config.
    """
    claimed = parse_time((((user.get("missions") or {}).get("claimedAt")) or {}).get("daily"))
    if claimed is None or claimed < now.replace(hour=0, minute=0, second=0, microsecond=0):
        return None
    reward = (((game_config.get("mission") or {}).get("reward")) or {}).get("daily") or {}
    return _number(reward.get("money")), int(_number(reward.get("cases")))


def parse_count(text: str | None) -> int | None:
    """A typed count: empty is 0; digits with optional thousands separators; None when invalid or over MAX_COUNT."""
    cleaned = re.sub(r"[\s,._']", "", text or "")
    if not cleaned:
        return 0
    if not (cleaned.isascii() and cleaned.isdigit()):
        return None
    value = int(cleaned)
    return value if value <= MAX_COUNT else None


def parse_manager(text: str | None) -> tuple[str, object] | None:
    """The manager field: ("none", None), ("company", company id), ("pay", money per day), or None when invalid."""
    text = (text or "").strip()
    if not text:
        return ("none", None)
    match = OBJECT_ID.search(text.lower())
    if match:
        return ("company", match.group(0))
    try:
        pay = float(text.replace(" ", "").replace(",", "."))
    except ValueError:
        return None
    return ("pay", pay) if 0 <= pay <= MAX_MANAGER_PAY else None


def money_text(value, signed: bool = False) -> str:
    """A whole-number amount with thousands separators, or "—" when unknown."""
    if value is None:
        return "—"
    return f"{value:+,.0f}" if signed else f"{value:,.0f}"


def _row(label: str, qty: str = "", value: str = "") -> str:
    """One table line: label, quantity and money columns."""
    return f"{label[:LABEL_WIDTH]:<{LABEL_WIDTH}}{qty:>{QTY_WIDTH}}{value:>{MONEY_WIDTH}}"


def _table(rows: list[tuple[str, str, str]], total: float, tr: Translator) -> str:
    """A code-block table of `rows` with a total line."""
    lines = [_row(tr("pill_summary.col.item"), tr("pill_summary.col.qty"), tr("pill_summary.col.value"))]
    lines += [_row(*row) for row in rows]
    lines.append(_row(tr("pill_summary.row.total"), "", money_text(total)))
    return "```\n" + "\n".join(lines) + "\n```"


def _item_name(code: str, tr: Translator) -> str:
    """The translated name of a product (ammo, food, the Pill), else the code."""
    key = f"damage.products.{code}"
    name = tr(key)
    return code if name == key else name


def cost_rows(report: dict, inputs: dict | None, tr: Translator) -> tuple[list[tuple[str, str, str]], float]:
    """Rows and known total of the buff's costs: the Pill, gear, ammo and food."""
    prices = report["prices"]
    rows, total = [], 0.0

    def add(label, qty, value):
        nonlocal total
        rows.append((label, qty, money_text(value)))
        total += value or 0

    add(tr("pill_summary.row.pill"), "1", prices.get(PILL_CODE))
    gear = report["gear"]
    add(tr("pill_summary.row.gear"), str(gear["count"]), gear["spent"] - gear["back"])
    if inputs is None:
        rows.append((tr("pill_summary.row.ammo"), "—", "—"))
        rows.append((tr("pill_summary.row.food"), f"~{report['food_count']}", "—"))
        return rows, total
    for code in AMMO_CODES:
        count = inputs["ammo"].get(code, 0)
        if count:
            price = prices.get(code)
            add(_item_name(code, tr), f"{count:,}", count * price if price is not None else None)
    food = inputs["food"]
    price = prices.get(food)
    add(_item_name(food, tr), f"{report['food_count']:,}", report["food_count"] * price if price is not None else None)
    return rows, total


def income_rows(report: dict, tr: Translator) -> tuple[list[tuple[str, str, str]], float]:
    """Rows and known total of the fight income: cases, pool loot, bounty and contract money."""
    prices, fight, loot = report["prices"], report["fight"], report["loot"]
    rows, total = [], 0.0
    for code, label in (("case1", "pill_summary.row.case1"), ("case2", "pill_summary.row.case2")):
        price = prices.get(code)
        value = fight[code] * price if price is not None else None
        rows.append((tr(label), f"{fight[code]:,}", money_text(value)))
        total += value or 0
    rows.append((tr("pill_summary.row.loot"), f"{loot['count']:,}", money_text(loot["value"])))
    total += loot["value"]
    rows.append((tr("pill_summary.row.bounty"), "", money_text(fight["bounty"])))
    rows.append((tr("pill_summary.row.contract"), "", money_text(fight["contract"])))
    total += fight["bounty"] + fight["contract"]
    return rows, total


def other_rows(report: dict, inputs: dict | None, tr: Translator) -> tuple[list[tuple[str, str, str]], float]:
    """Rows and known total of the other income per day: companies, self-work, daily missions and manager pay."""
    companies, rows, total = report["companies"], [], 0.0

    def add(label, qty, value):
        nonlocal total
        rows.append((label, qty, money_text(value)))
        total += value or 0

    add(tr("pill_summary.row.companies"), str(companies["count"]), companies["daily"])
    add(tr("pill_summary.row.self_work"), "", report["self_work"])
    missions = report["missions"]
    add(tr("pill_summary.row.missions"), "✓" if missions is not None else "✗", missions or 0)
    manager = inputs.get("manager") if inputs else None
    add(tr("pill_summary.row.manager"), "", manager)
    return rows, total


def report_sections(report: dict, inputs: dict | None, tr: Translator) -> list[str]:
    """The report's text blocks in order: intro, costs, fight income and balance, other income, notes."""
    fight = report["fight"]
    start, end = (to_local(moment) for moment in report["window"])
    intro = [tr("pill_summary.window", start=start.strftime(TIME_FORMAT), end=end.strftime(TIME_FORMAT),
                tz=end.tzname(), battles=fight["battles"], hits=f"{fight['hits']:,}")]
    if inputs is not None:
        intro.append(tr("pill_summary.bullets", bullets=f"{sum(inputs['ammo'].values()):,}", hits=f"{fight['hits']:,}"))
    costs, cost_total = cost_rows(report, inputs, tr)
    income, income_total = income_rows(report, tr)
    other, other_total = other_rows(report, inputs, tr)
    balance_key = "pill_summary.balance" if inputs is not None else "pill_summary.balance_partial"
    sections = [
        "\n".join(intro),
        f"**{tr('pill_summary.section.costs')}**\n{_table(costs, cost_total, tr)}",
        f"**{tr('pill_summary.section.income')}**\n{_table(income, income_total, tr)}\n"
        + tr(balance_key, value=money_text(income_total - cost_total, signed=True)),
        f"**{tr('pill_summary.section.other')}**\n{_table(other, other_total, tr)}",
    ]
    notes = []
    if inputs is None:
        notes.append(tr("pill_summary.note.add_inputs", button=tr("pill_summary.button")))
    notes.append(tr("pill_summary.note.food", count=report["food_count"]))
    if fight["partial"]:
        notes.append(tr("pill_summary.note.partial", count=fight["partial"]))
    if report["unread"]:
        notes.append(tr("pill_summary.note.unread", count=report["unread"]))
    if fight["toolboxes"]:
        notes.append(tr("pill_summary.note.toolboxes", count=fight["toolboxes"]))
    if report["product"]:
        notes.append(tr("pill_summary.note.self_work", item=_item_name(report["product"], tr)))
    if report["gear"]["unknown"] or report["loot"]["unknown"]:
        notes.append(tr("pill_summary.note.unpriced"))
    if report["companies"]["daily"] is None and report["companies"]["count"]:
        notes.append(tr("pill_summary.note.companies_unknown"))
    reward = report["mission_reward"]
    if reward is not None:
        notes.append(tr("pill_summary.note.missions", money=money_text(reward[0]), cases=reward[1]))
    if inputs and inputs.get("manager_hourly") is not None:
        notes.append(tr("pill_summary.note.manager_checked", pay=f"{inputs['manager_hourly']:.3f}"))
    notes.append(tr("pill_summary.note.unknown"))
    sections.append("\n".join(notes))
    return sections


def build_embeds(report: dict, inputs: dict | None, tr: Translator) -> list[discord.Embed]:
    """The report as embeds of at most EMBED_LIMIT characters; sections are never split."""
    title = tr("pill_summary.title", player=report["player"])
    footer = tr("pill_summary.footer", sample=SALES_SAMPLE)
    budget = EMBED_LIMIT - len(title) - len(footer) - 10  # 10 covers a "(i/N)" title suffix
    pages: list[list[str]] = [[]]
    for section in report_sections(report, inputs, tr):
        used = sum(len(part) + 2 for part in pages[-1])
        if pages[-1] and used + len(section) > budget:
            pages.append([])
        pages[-1].append(section)
    embeds = []
    for index, parts in enumerate(pages, 1):
        page_title = title if len(pages) == 1 else f"{title} ({index}/{len(pages)})"
        embed = discord.Embed(title=page_title, description="\n\n".join(parts), color=EMBED_COLOR)
        embed.set_footer(text=footer)
        embeds.append(embed)
    return embeds


def client_translator(interaction: discord.Interaction) -> Translator:
    """A translator in the member's Discord language, made without a database read (for answers before a form)."""
    return Translator("ro" if interaction.locale == discord.Locale.romanian else "en")


async def _no_rosters() -> dict:
    """An empty roster map, for players who own no company."""
    return {}


async def fight_activity(player_id: str, window: tuple[datetime, datetime]) -> tuple[dict, int] | None:
    """(`battle_totals` of the player's battles during `window`, battles whose loot record couldn't be read).

    None when a battle listing failed. About 3–4 requests: both listings together, then the loot records
    in shared batches.
    """
    start, end = window
    active, ended = await asyncio.gather(
        warera.battles.get_active(), warera.battles.get_ended_since(api_time(start - BATTLE_LOOKBACK)))
    if active is None or ended is None:
        return None
    pairs = [(battle_id, player_id) for battle_id in candidate_battles(list(active) + list(ended), start, end)]
    summaries = await warera.battles.get_loot_summaries_many(pairs)
    totals = battle_totals([summary for summary in summaries.values() if summary], start, end)
    return totals, sum(1 for pair in pairs if pair not in summaries)


class AddInputsButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"pill_sum:(?P<owner>\d{15,20}):(?P<player>[a-f\d]{24}):(?P<pilled>\d{9,11}):(?P<hits>\d{1,9})",
):
    """The "Add ammo & food" button of a report.

    Its custom id holds who may press it and the report's buff, so presses on reports posted before a
    restart still work.
    """

    def __init__(self, owner_id: int, player_id: str, pilled: int, hits: int, label: str | None = None):
        """Build the button of `owner_id`'s report on `player_id`'s buff that began at epoch `pilled`."""
        super().__init__(discord.ui.Button(
            custom_id=f"pill_sum:{owner_id}:{player_id}:{pilled}:{hits}", label=label, emoji="🔫",
            style=discord.ButtonStyle.primary,
        ))
        self.owner_id = owner_id
        self.player_id = player_id
        self.pilled = pilled
        self.hits = hits

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match):
        """Rebuild the button from a pressed component's custom id."""
        return cls(int(match["owner"]), match["player"], int(match["pilled"]), int(match["hits"]))

    async def callback(self, interaction: discord.Interaction):
        """Open the form for the report's owner; anyone else gets a private refusal."""
        tr = client_translator(interaction)
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(tr("pill_summary.not_yours", owner=f"<@{self.owner_id}>"),
                                                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            return
        await interaction.response.send_modal(InputsModal(tr, self.player_id, self.pilled, self.hits))


class InputsModal(discord.ui.Modal):
    """The form: bullets per ammo type, the food eaten and the manager job."""

    def __init__(self, tr: Translator, player_id: str, pilled: int, hits: int):
        """Build the form for `player_id`'s buff that began at epoch `pilled`; `hits` is shown as a hint."""
        super().__init__(title=tr("pill_summary.modal.title")[:TITLE_LIMIT], timeout=600)
        self.player_id = player_id
        self.pilled = pilled
        self.ammo: dict[str, discord.ui.TextInput] = {}
        for index, code in enumerate(AMMO_CODES):
            field = discord.ui.TextInput(required=False, max_length=9, placeholder="0")
            description = tr("pill_summary.modal.hits", hits=f"{hits:,}") if index == 0 else None
            self.add_item(discord.ui.Label(
                text=tr("pill_summary.modal.ammo", item=_item_name(code, tr))[:LABEL_LIMIT],
                description=description[:DESCRIPTION_LIMIT] if description else None, component=field,
            ))
            self.ammo[code] = field
        self.food = discord.ui.Select(
            options=[discord.SelectOption(label=_item_name(code, tr)[:100], value=code) for code in FOOD_CODES],
            min_values=1, max_values=1,
        )
        self.add_item(discord.ui.Label(text=tr("pill_summary.modal.food")[:LABEL_LIMIT],
                                       description=tr("pill_summary.modal.food_desc")[:DESCRIPTION_LIMIT],
                                       component=self.food))
        self.manager = discord.ui.TextInput(required=False, max_length=120)
        self.add_item(discord.ui.Label(text=tr("pill_summary.modal.manager")[:LABEL_LIMIT],
                                       description=tr("pill_summary.modal.manager_desc")[:DESCRIPTION_LIMIT],
                                       component=self.manager))

    async def on_submit(self, interaction: discord.Interaction):
        """Check the answers locally, then hand them to the cog, which posts the full report."""
        tr = client_translator(interaction)
        ammo = {}
        for code, field in self.ammo.items():
            count = parse_count(field.value)
            if count is None:
                await interaction.response.send_message(
                    tr("pill_summary.bad_count", field=_item_name(code, tr), max=f"{MAX_COUNT:,}"), ephemeral=True)
                return
            ammo[code] = count
        manager = parse_manager(self.manager.value)
        if manager is None:
            await interaction.response.send_message(tr("pill_summary.bad_manager"), ephemeral=True)
            return
        cog = interaction.client.get_cog(PillSummary.__cog_name__)
        if cog is None:
            await interaction.response.send_message(tr("pill_summary.unavailable"), ephemeral=True)
            return
        await cog.post_full_report(interaction, self.player_id, self.pilled,
                                   {"ammo": ammo, "food": self.food.values[0], "manager_field": manager})


class PillSummary(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # (player id, pill epoch) -> (monotonic time, report)
        self._reports: dict[tuple[str, int], tuple[float, dict]] = {}

    async def cog_load(self):
        """Route presses of the button, including on reports posted before a restart."""
        if self.bot is not None:
            self.bot.add_dynamic_items(AddInputsButton)

    async def cog_unload(self):
        """Stop routing the button to this cog."""
        if self.bot is not None:
            self.bot.remove_dynamic_items(AddInputsButton)

    @app_commands.command(
        name="pill_summary",
        description="What your last Pill buff cost and brought back, plus your other income per day (in your debuff).",
    )
    async def pill_summary_command(self, interaction: discord.Interaction):
        # the report is public; every other answer is private (`_reply_private`)
        await interaction.response.defer()
        await self._guarded(interaction, self._command_body, keep_original=False)

    async def post_full_report(self, interaction: discord.Interaction, player_id: str, pilled: int, answers: dict):
        """Post the report with the form's answers as a new public message that mentions the player.

        `answers` holds `ammo` ({ammo code: bullets}), `food` (a food code) and `manager_field` (from
        `parse_manager`). A company link is checked against the company's manager contract.
        """
        # a form sent from a message button is deferred as an update of that message: no "thinking"
        # placeholder, and every followup is a new message (so the mention pings). The original response is
        # the report holding the button, so it must never be deleted (keep_original).
        await interaction.response.defer()
        await self._guarded(interaction, self._full_report_body, player_id, pilled, answers, keep_original=True)

    async def _guarded(self, interaction: discord.Interaction, body, *args, keep_original: bool) -> None:
        """Run `body(interaction, progress, *args)` after a public defer, answering privately if it raises.

        `progress["private"](text)` is how a body answers only the member. After the command's public
        "thinking…" placeholder it deletes the placeholder first (`_reply_private`), unless part of the report
        was posted already (`progress["sent"]`), which deleting would remove. With `keep_original` (the form,
        whose original response is the report itself) it never deletes. Without the catch-all an unexpected
        error would leave the placeholder forever.
        """
        progress = {"sent": False}

        async def private(text: str) -> None:
            if keep_original or progress["sent"]:
                await interaction.followup.send(text, ephemeral=True)
            else:
                await _reply_private(interaction, text)

        progress["private"] = private
        try:
            await body(interaction, progress, *args)
        except Exception:
            logger.exception("/pill_summary failed")
            try:
                await private(client_translator(interaction)("pill_summary.unavailable"))
            except discord.HTTPException:
                logger.warning("Could not tell %s that /pill_summary failed", interaction.user.id)

    async def _command_body(self, interaction: discord.Interaction, progress: dict) -> None:
        """/pill_summary after its public defer: the automatic report with the "Add ammo & food" button."""
        tr = await get_translator(interaction.guild_id)
        private = progress["private"]
        player_id = await resolve_player_id(interaction, None)
        if not player_id:
            await private(tr("pill_summary.self_not_found"))
            return
        users, game_config = await asyncio.gather(warera.users.get_full_many([player_id]), warera.game.get_config())
        user = users.get(player_id)
        if not user or not game_config:
            await private(tr("pill_summary.unavailable"))
            return
        settings = _pill_settings(game_config)
        now = datetime.now(timezone.utc)
        pill = pill_state(user, now, settings)
        window = buff_window(pill, settings)
        if window is None:
            if pill["phase"] == "buff":
                buff_end = to_local(pill["pilled_at"] + settings["buff"])
                text = tr("pill_summary.in_buff", at=buff_end.strftime(TIME_FORMAT), tz=buff_end.tzname())
            else:
                text = tr("pill_summary.no_debuff")
            await private(text)
            return

        report = await self._report(player_id, user, window, pill["ready_at"], game_config)
        if report is None:
            await private(tr("pill_summary.unavailable"))
            return
        embeds = build_embeds(report, None, tr)
        view = discord.ui.View(timeout=None)
        view.add_item(AddInputsButton(interaction.user.id, player_id, int(window[0].timestamp()),
                                      report["fight"]["hits"], label=tr("pill_summary.button")))
        # one embed per message: Discord caps a message's embeds at 6000 characters together
        for index, embed in enumerate(embeds):
            await interaction.followup.send(embed=embed, view=view if index == len(embeds) - 1 else discord.utils.MISSING)
            progress["sent"] = True

    async def _full_report_body(self, interaction: discord.Interaction, progress: dict, player_id: str, pilled: int,
                                answers: dict) -> None:
        """The form's answer after its public defer: the full report, mentioning the player (see `post_full_report`)."""
        tr = await get_translator(interaction.guild_id)
        private = progress["private"]
        users, game_config = await asyncio.gather(warera.users.get_full_many([player_id]), warera.game.get_config())
        user = users.get(player_id)
        if not user or not game_config:
            await private(tr("pill_summary.unavailable"))
            return
        settings = _pill_settings(game_config)
        # the button's pill, not the current one; once its debuff is over the report is closed, which also
        # keeps an old button from scanning days of transactions and battles
        start = datetime.fromtimestamp(pilled, timezone.utc)
        window = (start, start + settings["buff"])
        debuff_end = window[1] + settings["debuff"]
        if datetime.now(timezone.utc) >= debuff_end:
            await private(tr("pill_summary.expired"))
            return
        inputs = {"ammo": answers["ammo"], "food": answers["food"], "manager": None, "manager_hourly": None}
        kind, value = answers["manager_field"]
        if kind == "pay":
            inputs["manager"] = value
        elif kind == "company":
            contract = await warera.companies.get_manager_contract(value)
            if contract is None:
                await private(tr("pill_summary.manager_unavailable"))
                return
            if str(contract.get("user")) != player_id:
                await private(tr("pill_summary.manager_not_you"))
                return
            hourly = _number(contract.get("hourlyWage"))
            inputs["manager"], inputs["manager_hourly"] = 24 * hourly, hourly

        report = await self._report(player_id, user, window, debuff_end, game_config)
        if report is None:
            await private(tr("pill_summary.unavailable"))
            return
        mention = interaction.user.mention
        for index, embed in enumerate(build_embeds(report, inputs, tr)):
            await interaction.followup.send(
                content=tr("pill_summary.mention", mention=mention) if index == 0 else None, embed=embed,
                allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[interaction.user]),
            )
            progress["sent"] = True

    async def _report(self, player_id: str, user: dict, window: tuple[datetime, datetime], debuff_end: datetime,
                      game_config: dict) -> dict | None:
        """The automatic part of the report (cached for REPORT_TTL), or None when the game data couldn't be read.

        Pool loot is counted from the pill until now, but never past `debuff_end` (the end of that pill's debuff).
        """
        key = (player_id, int(window[0].timestamp()))
        cached = self._reports.get(key)
        if cached and time.monotonic() - cached[0] < REPORT_TTL:
            return cached[1]
        report = await self._read(player_id, user, window, debuff_end, game_config)
        if report is not None:
            now = time.monotonic()
            self._reports = {k: v for k, v in self._reports.items() if now - v[0] < REPORT_TTL}
            self._reports[key] = (now, report)
        return report

    async def _read(self, player_id: str, user: dict, window: tuple[datetime, datetime], debuff_end: datetime,
                    game_config: dict) -> dict | None:
        """Read and value everything the report shows automatically; None when a required read failed.

        About 7 requests: the battle scan (`fight_activity`), transactions and company ids together, then
        the rosters and production values together, then one batch of market sales.
        """
        start, end = window
        now = datetime.now(timezone.utc)
        activity, dismantles, loot, owned = await asyncio.gather(
            fight_activity(player_id, window),
            warera.market.get_user_transactions_since(player_id, "dismantleItem", api_time(start)),
            warera.market.get_user_transactions_since(player_id, "battleLoot", api_time(start)),
            warera.companies.get_ids_owned_by_many([player_id]),
        )
        if activity is None or dismantles is None or loot is None or player_id not in owned:
            return None
        fight, unread = activity
        company_ids = owned[player_id]
        rosters, pp_values = await asyncio.gather(
            warera.companies.get_rosters(company_ids) if company_ids else _no_rosters(),
            warera.game.get_pp_money_values(),
        )
        groups = group_dismantles(in_window(dismantles, start, end))
        # pool items arrive when a round or battle ends, so everything received since the pill counts, up to
        # that pill's debuff end (a later buff's loot belongs to the next pill)
        received = loot_counts(in_window(loot, start, min(now + timedelta(seconds=1), debuff_end)))

        codes = list(dict.fromkeys(
            [PILL_CODE, *AMMO_CODES, *FOOD_CODES, *CASE_CODES, *received]
            + [group["code"] for group in groups] + [scrap for group in groups for scrap in group["scraps"]]
        ))
        sales = await warera.market.get_recent_sales_many(codes, limit=SALES_SAMPLE)
        if any(code not in sales for code in codes):
            return None
        prices = {code: unit_price(sales[code]) for code in codes}
        _, gear = value_groups(groups, prices)
        loot_value, loot_unknown = priced_sum(received, prices)

        pp_values = pp_values or {}
        companies_daily, valued = company_income(rosters, pp_values)
        product = best_product(rosters, pp_values)
        reward = daily_mission_reward(user, game_config, now)
        case_price = prices.get("case1")
        return {
            "player": str(user.get("username") or player_id),
            "window": window,
            "fight": fight,
            "unread": unread,
            "loot": {"count": sum(received.values()), "value": loot_value, "unknown": loot_unknown},
            "gear": gear,
            "prices": prices,
            "food_count": food_estimate(user, end - start, game_config),
            # unknown when a company's roster or product value couldn't be read
            "companies": {"count": len(company_ids),
                          "daily": companies_daily if valued == len(company_ids) else None},
            "product": product[0] if product else None,
            # self-work needs a company to work in: none owned = 0, owned but not valued = unknown
            "self_work": (self_work_income(user, game_config, product[1]) if product
                          else (None if company_ids else 0.0)),
            "mission_reward": reward,
            # the case is a regular (green) one [assumption: gameConfig only says "cases"]
            "missions": reward[0] + reward[1] * (case_price or 0) if reward else None,
        }


async def setup(bot: commands.Bot):
    """Extension entry point for bot.load_extension."""
    await bot.add_cog(PillSummary(bot))
