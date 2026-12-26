"""/cost_per_hit [player]: what one hit costs a player in equipment, from the gear they used up in the last 24 hours.

The player is any WarEra username, or the caller (linked account, then nickname). The API has no wear history,
so usage is read from the `dismantleItem` transactions of the last USAGE_WINDOW: an item that breaks in battle is
dismantled automatically and appears there with `state` 0. Tools and unworn items (dismantled loot) are left out.

- Cost of an item = the durability it lost × (its price when new − the scrap a broken one gives back).
- Hits = the durability the weapons lost, because a weapon loses 1 per attempt, misses and dodged hits included
  [observed 2026-09-16]. The battles' own hit counts aren't used: they have no dates, so a battle that began
  before the window would count whole while its broken gear doesn't. Armour lasts longer when hits are dodged,
  which its own wear already reflects.

Known limits: gear still equipped isn't counted, and an item that broke in the window may have been worn partly
before it. The two roughly cancel out, but a sample under SMALL_SAMPLE hits is flagged. An item is assumed to
have been new when first used. Ammo, food and Pills are not included (the API doesn't tell which ammo was used).
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands

from cogs.commands.battle_loot import SALES_READ, estimate_price, money_text
from cogs.commands.loot_targets import RARITY_EMOJI
from cogs.commands.pill_dismantles import EQUIPMENT_SLOTS, WEAPON_CODES, _reply_private, api_time, item_label
from cogs.commands.progression import resolve_player_id
from utils.api import warera
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

USAGE_WINDOW = timedelta(hours=24)
SMALL_SAMPLE = 300  # hits (3 weapons) under which the result is flagged as rough
BROKEN_SCRAP_SHARE = 1 / 3  # of a new item's scrap, given back by a broken one
SLOTS = ("weapon", *EQUIPMENT_SLOTS)
EMBED_COLOR = discord.Color.dark_orange()


def item_slot(code: str) -> str | None:
    """The slot of an equipment code ("sniper" → weapon, "helmet4" → helmet); None for tools and other items."""
    if code in WEAPON_CODES:
        return "weapon"
    slot = code.rstrip("0123456789")
    return slot if slot in EQUIPMENT_SLOTS else None


def worn_items(dismantles) -> list[dict]:
    """The weapons and armour among `dismantleItem` transactions that lost durability.

    Each: {"code", "slot", "item", "durability": points lost, "worn": share lost (0-1), "scrap": scrap code,
    "scraps": scraps credited to the wear}. Dismantling gives 1/3 of a new item's scrap plus the remaining
    durability's share of the other 2/3 [observed 2026-12-25], so the wear is credited with its share of the 1/3
    and the rest belongs to the unused durability.
    """
    items = []
    for transaction in dismantles or []:
        item = transaction.get("item") or {}
        code = str(item.get("code") or "")
        slot = item_slot(code)
        state, maximum = item.get("state"), item.get("maxState")
        if slot is None or not isinstance(state, (int, float)) or not maximum or state >= maximum:
            continue
        left = max(state, 0) / maximum
        new_scraps = (transaction.get("quantity") or 0) / (BROKEN_SCRAP_SHARE + (1 - BROKEN_SCRAP_SHARE) * left)
        items.append({
            "code": code, "slot": slot, "item": item, "durability": maximum - max(state, 0), "worn": 1 - left,
            "scrap": transaction.get("itemCode"), "scraps": new_scraps * BROKEN_SCRAP_SHARE * (1 - left),
        })
    return items


def usage_cost(items: list[dict], price_of, scrap_prices: dict) -> dict:
    """Cost of the wear in `items` (from `worn_items`), by item code and in total.

    `price_of(code, item)` gives an item's price when new, None when unknown. Returns {"hits": durability lost by
    the weapons, "gross": value used up, "scrap": value of the scrap back, "net", "unpriced": items left out of
    the money for want of a price, "rows": [{"code", "slot", "used": items used up, "net"}]}, rows in slot order,
    then most expensive first.
    """
    rows: dict[str, dict] = {}
    totals = {"hits": 0.0, "gross": 0.0, "scrap": 0.0, "unpriced": 0}
    for entry in items:
        if entry["slot"] == "weapon":
            totals["hits"] += entry["durability"]
        price, scrap_price = price_of(entry["code"], entry["item"]), scrap_prices.get(entry["scrap"])
        if price is None or scrap_price is None:
            totals["unpriced"] += 1
            continue
        gross, scrap = entry["worn"] * price, entry["scraps"] * scrap_price
        totals["gross"] += gross
        totals["scrap"] += scrap
        row = rows.setdefault(entry["code"], {"code": entry["code"], "slot": entry["slot"], "used": 0.0, "net": 0.0})
        row["used"] += entry["worn"]
        row["net"] += gross - scrap
    ordered = sorted(rows.values(), key=lambda row: (SLOTS.index(row["slot"]), -row["net"]))
    return {**totals, "net": totals["gross"] - totals["scrap"], "rows": ordered}


def gear_label(code: str, game_items: dict, tr: Translator) -> str:
    """An item's name with its rarity as players see it in game: "boots5" → "🟠 Boots (Legendary)".

    The tier number exists only in the API's codes, so it is shown only when `game_items` (gameConfig `items`)
    has no known rarity for the code.
    """
    rarity = (game_items.get(code) or {}).get("rarity")
    if rarity not in RARITY_EMOJI:
        return item_label(code, tr)
    name = tr(f"damage.weapons.{code}") if code in WEAPON_CODES else tr(f"damage.slots.{item_slot(code)}")
    return f"{RARITY_EMOJI[rarity]} {name} ({tr(f'damage.rarities.{rarity}')})"


def build_embed(player: str, usage: dict, game_items: dict, tr: Translator) -> discord.Embed:
    """The report for `usage` (from `usage_cost`, with `hits` above 0); `game_items` is gameConfig `items`."""
    hits = usage["hits"]
    lines = [
        tr("cost_per_hit.result", cost=f"{usage['net'] / hits:,.3f}"),
        tr("cost_per_hit.totals", hits=f"{hits:,.0f}", net=money_text(usage["net"]),
           gross=money_text(usage["gross"]), scrap=money_text(usage["scrap"])),
        "",
        tr("cost_per_hit.breakdown"),
    ]
    lines += [
        tr("cost_per_hit.row", item=gear_label(row["code"], game_items, tr),
           used=f"{row['used']:.2f}".rstrip("0").rstrip("."), net=money_text(row["net"]), cost=f"{row['net'] / hits:,.3f}")
        for row in usage["rows"]
    ]
    lines.append("")
    if hits < SMALL_SAMPLE:
        lines.append(tr("cost_per_hit.small_sample"))
    if usage["unpriced"]:
        lines.append(tr("cost_per_hit.unpriced", count=usage["unpriced"]))
    lines.append(tr("cost_per_hit.note"))
    return discord.Embed(title=tr("cost_per_hit.title", player=player), description="\n".join(lines),
                         color=EMBED_COLOR)


class CostPerHit(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="cost_per_hit",
        description="Equipment cost of one hit, from the gear a player used up in the last 24h.",
    )
    @app_commands.describe(player="WarEra username (default: you)")
    async def cost_per_hit_command(self, interaction: discord.Interaction, player: str | None = None):
        # the report is public; every other answer is private (`_reply_private`)
        await interaction.response.defer()
        tr = await get_translator(interaction.guild_id)
        player = (player or "").strip() or None  # a blank option means the caller
        try:
            embed, problem = await self._report(interaction, player, tr)
        except Exception:
            # without this the public "thinking…" placeholder would stay forever
            logger.exception("/cost_per_hit failed")
            embed, problem = None, tr("cost_per_hit.unavailable")
        if embed is None:
            await _reply_private(interaction, problem)
            return
        await interaction.followup.send(embed=embed)

    async def _report(self, interaction: discord.Interaction, player: str | None,
                      tr: Translator) -> tuple[discord.Embed | None, str | None]:
        """(the report, None), or (None, the text explaining why there is no report)."""
        player_id = await resolve_player_id(interaction, player)
        if not player_id:
            if player:
                return None, tr("battle_loot.player_not_found", name=discord.utils.escape_markdown(player))
            return None, tr("battle_loot.self_not_found")

        start = datetime.now(timezone.utc) - USAGE_WINDOW
        users, game_config, market_prices, dismantles = await asyncio.gather(
            warera.users.get_many([player_id]),
            warera.game.get_config(),
            warera.market.get_prices(),
            warera.market.get_user_transactions_since(player_id, "dismantleItem", api_time(start)),
        )
        user = users.get(player_id)
        if not user or not game_config or not isinstance(market_prices, dict) or dismantles is None:
            return None, tr("cost_per_hit.unavailable")

        name = str(user.get("username") or player_id)
        items = worn_items(dismantles)
        if not any(entry["slot"] == "weapon" for entry in items):
            return None, tr("cost_per_hit.no_usage", player=discord.utils.escape_markdown(name))

        codes = {entry["code"] for entry in items}
        sales = await warera.market.get_recent_sales_many(sorted(codes), limit=SALES_READ)
        if codes - set(sales):  # a failed read; an item that never sold maps to []
            return None, tr("cost_per_hit.unavailable")
        game_items = game_config.get("items") or {}

        def price_of(code: str, item: dict) -> float | None:
            # priced as new: a worn item's own durability would match it with cheaper worn sales
            return estimate_price(code, {**item, "state": item["maxState"]}, sales, market_prices, game_items)

        usage = usage_cost(items, price_of, market_prices)
        weapons = {entry["code"] for entry in items if entry["slot"] == "weapon"}
        if weapons - {row["code"] for row in usage["rows"]}:
            # an unpriced weapon's hits would divide a cost it is missing from
            return None, tr("cost_per_hit.unavailable")
        return build_embed(name, usage, game_items, tr), None


async def setup(bot: commands.Bot):
    """Extension entry point for bot.load_extension."""
    await bot.add_cog(CostPerHit(bot))
