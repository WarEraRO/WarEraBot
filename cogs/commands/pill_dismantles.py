"""/pill_dismantles [player]: the items a player dismantled during their last Pill buff, valued at market prices.

The player is any WarEra username, or the caller (linked account, then nickname). The report is possible
only while that player's Pill debuff is on. The buff window is derived from the debuff end
(see `pill_state`): pilled at `debuffEndAt - debuff - buff`, buff over `buff` later. Every `dismantleItem`
transaction in that window is grouped by the dismantled item's code. Each item and each scrap type is
priced at the average unit price of its last `SALES_SAMPLE` market sales, so the table shows what the
dismantled items would cost to buy again ("spent") against what their scraps sell for ("back").
"""
import asyncio
import logging
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from cogs.commands.progression import resolve_player_id
from cogs.tasks.military_unit_daily_report import _pill_settings, pill_state
from utils.api import warera
from utils.common import to_local
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

SALES_SAMPLE = 5  # market sales averaged per item code (user spec: the last 5)
EMBED_LIMIT = 4000  # the user's cap per report embed
EMBED_COLOR = discord.Color.dark_orange()
WEAPON_CODES = ("knife", "gun", "rifle", "sniper", "tank", "jet")
EQUIPMENT_SLOTS = ("helmet", "gloves", "chest", "pants", "boots")
LABEL_WIDTH = 12
TIME_FORMAT = "%d.%m %H:%M"


def parse_time(value) -> datetime | None:
    """An API ISO timestamp as an aware UTC datetime; None when missing or malformed."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def api_time(moment: datetime) -> str:
    """`moment` in the API's ISO format (`2026-12-16T19:03:49.646Z`), which listings compare as strings."""
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def buff_window(pill: dict, settings: dict) -> tuple[datetime, datetime] | None:
    """[start, end) of the Pill buff that led to the current debuff, or None when not in a debuff.

    `pill` comes from `pill_state` and `settings` from `_pill_settings`.
    """
    if pill.get("phase") != "debuff" or not pill.get("pilled_at"):
        return None
    start = pill["pilled_at"]
    return start, start + settings["buff"]


def in_window(transactions, start: datetime, end: datetime) -> list[dict]:
    """The transactions created in [start, end)."""
    kept = []
    for transaction in transactions or []:
        created = parse_time(transaction.get("createdAt"))
        if created is not None and start <= created < end:
            kept.append(transaction)
    return kept


def group_dismantles(dismantles) -> list[dict]:
    """Dismantle transactions grouped by the dismantled item's code, most dismantled first.

    Each group: {"code", "count", "stats": {skill: sorted distinct values}, "scraps": {scrap code: quantity}}.
    The transaction's own `itemCode` is the scrap it produced; the dismantled item is `item.code`.
    """
    groups: dict[str, dict] = {}
    for transaction in dismantles:
        item = transaction.get("item") or {}
        code = item.get("code")
        if not code:
            continue
        group = groups.setdefault(code, {"code": code, "count": 0, "stats": {}, "scraps": {}})
        group["count"] += 1
        for skill, value in (item.get("skills") or {}).items():
            if isinstance(value, (int, float)):
                group["stats"].setdefault(skill, set()).add(value)
        scrap = transaction.get("itemCode")
        quantity = transaction.get("quantity")
        if scrap and isinstance(quantity, (int, float)):
            group["scraps"][scrap] = group["scraps"].get(scrap, 0) + quantity
    for group in groups.values():
        group["stats"] = {skill: sorted(values) for skill, values in group["stats"].items()}
    return sorted(groups.values(), key=lambda g: (-g["count"], g["code"]))


def unit_price(sales) -> float | None:
    """Average price per unit over `sales` (`money` / `quantity` each); None without a usable sale."""
    prices = [
        sale["money"] / sale["quantity"]
        for sale in sales or []
        if isinstance(sale.get("money"), (int, float)) and isinstance(sale.get("quantity"), (int, float))
        and sale["quantity"] > 0
    ]
    return sum(prices) / len(prices) if prices else None


def value_groups(groups, prices: dict) -> tuple[list[dict], dict]:
    """Add market values to `groups`; also returns the totals.

    Per group: `price` (item unit price), `spent` = count × price, `scrap_count`, `back` = scraps × their
    unit prices, `net` = back − spent. A value is None when a price it needs is unknown (never sold, such
    as tools and tool scraps). Money totals count only fully priced groups, so the total Net is the total
    Back − Spent; the counts (`count`, `scrap_count`) cover every group.
    """
    rows = []
    for group in groups:
        price = prices.get(group["code"])
        spent = group["count"] * price if price is not None else None
        scrap_prices = [prices.get(scrap) for scrap in group["scraps"]]
        back = (
            sum(qty * prices[scrap] for scrap, qty in group["scraps"].items())
            if group["scraps"] and None not in scrap_prices else None
        )
        net = back - spent if back is not None and spent is not None else None
        rows.append({**group, "price": price, "spent": spent, "scrap_count": sum(group["scraps"].values()),
                     "back": back, "net": net})
    priced = [row for row in rows if row["net"] is not None]
    totals = {
        "count": sum(row["count"] for row in rows),
        "spent": sum(row["spent"] for row in priced),
        "scrap_count": sum(row["scrap_count"] for row in rows),
        "back": sum(row["back"] for row in priced),
        "net": sum(row["net"] for row in priced),
        "unknown": len(priced) < len(rows),
    }
    return rows, totals


def item_label(code: str, tr: Translator) -> str:
    """A short translated item name: weapon names, equipment as slot + tier ("Helmet 5"), else the code."""
    if code in WEAPON_CODES:
        return tr(f"damage.weapons.{code}")
    for slot in EQUIPMENT_SLOTS:
        tier = code[len(slot):]
        if code.startswith(slot) and tier.isdigit():
            return f"{tr(f'damage.slots.{slot}')} {tier}"
    return code


def stats_text(stats: dict, tr: Translator) -> str:
    """"Attack 163 · Crit chance 31" with every distinct value of a stat joined by "/"."""
    parts = []
    for skill, values in stats.items():
        key = f"damage.skills.{skill}"
        label = tr(key)
        label = skill if label == key else label
        parts.append(f"{label} {'/'.join(f'{v:g}' for v in values)}")
    return " · ".join(parts)


def _money(value, signed=False) -> str:
    """A whole-number amount with thousands separators, or "—" when unknown."""
    if value is None:
        return "—"
    return f"{value:+,.0f}" if signed else f"{value:,.0f}"


def table_lines(rows, totals, tr: Translator) -> tuple[str, list[list[str]], str]:
    """The code-block table: (header line, one block of lines per item, total line)."""
    def line(label, qty, price, spent, scraps, back, net):
        return f"{label[:LABEL_WIDTH]:<{LABEL_WIDTH}}{qty:>4}{price:>7}{spent:>8}{scraps:>8}{back:>7}{net:>8}"

    header = line(*(tr(f"pill_dismantles.col.{c}") for c in ("item", "qty", "price", "spent", "scraps", "back", "net")))
    blocks = []
    for row in rows:
        block = [line(item_label(row["code"], tr), str(row["count"]), _money(row["price"]), _money(row["spent"]),
                      f"{row['scrap_count']:,.0f}", _money(row["back"]), _money(row["net"], signed=True))]
        stats = stats_text(row["stats"], tr)
        if stats:
            block.append(f"  {stats}")
        blocks.append(block)
    total = line(tr("pill_dismantles.col.total"), str(totals["count"]), "", _money(totals["spent"]),
                 f"{totals['scrap_count']:,.0f}", _money(totals["back"]), _money(totals["net"], signed=True))
    return header, blocks, total


def build_embeds(player: str, window: tuple[datetime, datetime], rows, totals, scrap_prices: dict,
                 tr: Translator) -> list[discord.Embed]:
    """The report as embeds of at most `EMBED_LIMIT` characters; items never split across two embeds."""
    start, end = (to_local(moment) for moment in window)
    intro = tr("pill_dismantles.window", start=start.strftime(TIME_FORMAT), end=end.strftime(TIME_FORMAT),
               tz=end.tzname(), count=totals["count"])
    scrap_lines = [tr("pill_dismantles.scrap_price", scrap=code, price=f"{price:.3f}")
                   for code, price in scrap_prices.items() if price is not None]
    footer = tr("pill_dismantles.footer", sample=SALES_SAMPLE)
    notes = "\n".join(scrap_lines + ([tr("pill_dismantles.unknown_price")] if totals["unknown"] else []))
    header, blocks, total = table_lines(rows, totals, tr)
    title = tr("pill_dismantles.title", player=player)  # titles don't render markdown, so no escaping

    # 40 covers the ``` fences, newlines and a "(i/N)" title suffix; each page repeats the column header
    pages: list[list[str]] = [[]]
    budget = EMBED_LIMIT - len(title) - len(footer) - len(intro) - len(notes) - len(header) - 40
    used = 0
    for block in blocks + [[total]]:
        size = sum(len(line) + 1 for line in block)
        if pages[-1] and used + size > budget:
            pages.append([])
            used = 0
        pages[-1].extend(block)
        used += size

    embeds = []
    for index, lines in enumerate(pages):
        table = "```\n" + "\n".join([header, *lines]) + "\n```"
        parts = ([intro] if index == 0 else []) + [table] + ([notes] if index == len(pages) - 1 and notes else [])
        page_title = title if len(pages) == 1 else f"{title} ({index + 1}/{len(pages)})"
        embed = discord.Embed(title=page_title, description="\n".join(parts), color=EMBED_COLOR)
        embed.set_footer(text=footer)
        embeds.append(embed)
    return embeds


class PillDismantles(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="pill_dismantles",
        description="Items a player dismantled in their last Pill buff, with market and scrap value (in their debuff).",
    )
    @app_commands.describe(player="WarEra username (default: you)")
    async def pill_dismantles_command(self, interaction: discord.Interaction, player: str | None = None):
        # the report is public; every other answer is private (`_reply_private`)
        await interaction.response.defer()
        tr = await get_translator(interaction.guild_id)

        player = (player or "").strip() or None  # a blank option means the caller
        player_id = await resolve_player_id(interaction, player)
        if not player_id:
            if player:
                text = tr("pill_dismantles.player_not_found", name=discord.utils.escape_markdown(player))
            else:
                text = tr("pill_dismantles.self_not_found")
            await _reply_private(interaction, text)
            return
        users, game_config = await asyncio.gather(warera.users.get_many([player_id]), warera.game.get_config())
        user = users.get(player_id)
        if not user:
            await _reply_private(interaction, tr("pill_dismantles.unavailable"))
            return
        name = discord.utils.escape_markdown(str(user.get("username") or player_id))

        settings = _pill_settings(game_config)
        now = datetime.now(timezone.utc)
        pill = pill_state(user, now, settings)
        window = buff_window(pill, settings)
        if window is None:
            if pill["phase"] == "buff":
                buff_end = to_local(pill["pilled_at"] + settings["buff"])
                text = tr("pill_dismantles.in_buff", player=name, at=buff_end.strftime(TIME_FORMAT),
                          tz=buff_end.tzname())
            else:
                text = tr("pill_dismantles.no_debuff", player=name)
            await _reply_private(interaction, text)
            return

        transactions = await warera.market.get_user_transactions_since(player_id, "dismantleItem", api_time(window[0]))
        if transactions is None:
            await _reply_private(interaction, tr("pill_dismantles.unavailable"))
            return
        groups = group_dismantles(in_window(transactions, *window))
        if not groups:
            start, end = (to_local(moment) for moment in window)
            await _reply_private(interaction, tr("pill_dismantles.none", player=name, start=start.strftime(TIME_FORMAT),
                                                 end=end.strftime(TIME_FORMAT), tz=end.tzname()))
            return

        scrap_codes = sorted({scrap for group in groups for scrap in group["scraps"]})
        codes = [group["code"] for group in groups] + scrap_codes
        sales = await warera.market.get_recent_sales_many(codes, limit=SALES_SAMPLE)
        if any(code not in sales for code in codes):
            await _reply_private(interaction, tr("pill_dismantles.unavailable"))
            return
        prices = {code: unit_price(sales[code]) for code in codes}
        rows, totals = value_groups(groups, prices)
        embeds = build_embeds(str(user.get("username") or player_id), window, rows, totals,
                              {code: prices[code] for code in scrap_codes}, tr)
        # one embed per message: Discord caps a message's embeds at 6000 characters together
        for embed in embeds:
            await interaction.followup.send(embed=embed)


async def _reply_private(interaction: discord.Interaction, text: str) -> None:
    """Answer only the caller after a public `defer()`.

    The first followup replaces the public "thinking" message and keeps its visibility, so an
    `ephemeral=True` followup would still be public; delete that message first.
    """
    try:
        await interaction.delete_original_response()
    except discord.HTTPException:
        logger.warning("Could not delete the deferred /pill_dismantles response")
    await interaction.followup.send(text, ephemeral=True)


async def setup(bot: commands.Bot):
    """Extension entry point for bot.load_extension."""
    await bot.add_cog(PillDismantles(bot))
