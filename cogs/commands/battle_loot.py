"""/battle_loot [player]: what a player got from battles in the last 24 hours, and what they would get now.

The player is any WarEra username, or the caller (linked account, then nickname). The user wants the item
list detailed and everything else short, so there are no fields or footer. Two parts:

- Received in the last LOOT_WINDOW: the round and battle pool items, one line each (`battleLoot` transactions,
  which are dated but don't say which battle), completed with the rank and pool each was won in from the
  battles' loot records (battleLootSummary `poolLoot`, matched on the item id). Also the damage, hits, cases,
  toolboxes, bounty and contract money of the battles they hit. A loot record has no dates per hit, so a
  battle whose first hit is older than the window is counted whole and flagged.
- Ongoing battles they hit: their damage and hits so far, and the item their rank would get now in the current
  round's pool and in the battle's pool. /loot_targets shows what a better one needs.

Values are estimates. Equipment has no live market price in the API and its stats move its price a lot (a
helmet6 sold for 365 with 130 crit damage and 645 with 150 [observed 2026-12-25]), so an item is worth the
median of the SIMILAR_SALES sales with the closest stats among its code's last SALES_READ sales. Cases use the
live market price (itemTrading.getPrices). Toolboxes aren't tradable and have no value.

Known limit: when a later page of the active-battle listing fails, `get_active` returns the battles read so
far, so a battle can be missing with no warning.
"""
import asyncio
import logging
import statistics
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands

from cogs.commands.fight_wealth import _messages
from cogs.commands.loot_targets import (
    MAX_RANKING_PAGES,
    RARITY_EMOJI,
    battle_title,
    pool_scopes,
)
from cogs.commands.mu_readiness import RARITY_ORDER
from cogs.commands.pill_dismantles import _reply_private, api_time, item_label, parse_time, stats_text
from cogs.commands.pill_summary import BATTLE_LOOKBACK, CASE_CODES, battle_totals, candidate_battles
from cogs.commands.progression import resolve_player_id
from cogs.tasks.military_unit_daily_report import _fmt_short
from utils.api import warera
from utils.common import to_local
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

LOOT_WINDOW = timedelta(hours=24)
SALES_READ = 100  # latest sales read per item code (the API's page maximum)
SIMILAR_SALES = 5  # of those, the ones with the closest stats that set the price
EMBED_LIMIT = 4000  # the user's cap per report embed
EMBED_COLOR = discord.Color.purple()
TIME_FORMAT = "%d.%m %H:%M"


def _condition(item: dict) -> float:
    """The item's durability as a share of its maximum; 1 when unknown."""
    state, maximum = item.get("state"), item.get("maxState")
    return state / maximum if isinstance(state, (int, float)) and maximum else 1.0


def estimate_price(code: str, item: dict, sales: dict, market_prices: dict, game_items: dict) -> float | None:
    """What one `item` (`skills`, `state`, `maxState`) of `code` sells for, or None without a usable sale.

    A code with a live market price (`market_prices`) uses it. Otherwise it is the median unit price of the
    SIMILAR_SALES transactions in `sales[code]` closest in stats, newest first on a tie. The distance adds up
    each stat's difference as a share of the range it can roll (`dynamicStats`), plus the durability's.
    """
    live = market_prices.get(code)
    if isinstance(live, (int, float)):
        return float(live)
    ranges = (game_items.get(code) or {}).get("dynamicStats") or {}
    skills = item.get("skills") or {}

    def distance(sold: dict) -> float:
        total = abs(_condition(item) - _condition(sold))
        for skill, value in skills.items():
            other = (sold.get("skills") or {}).get(skill)
            if not isinstance(value, (int, float)):
                continue
            bounds = ranges.get(skill)
            width = abs(bounds[1] - bounds[0]) if isinstance(bounds, list) and len(bounds) == 2 else 0
            # a sale without the stat counts as a full range away
            total += abs(value - other) / (width or abs(value) or 1) if isinstance(other, (int, float)) else 1
        return total

    usable = [
        sale for sale in sales.get(code) or []
        if isinstance(sale.get("money"), (int, float)) and isinstance(sale.get("quantity"), (int, float))
        and sale["quantity"] > 0
    ]
    # sales are newest first and the sort is stable
    closest = sorted(usable, key=lambda sale: distance(sale.get("item") or {}))[:SIMILAR_SALES]
    return statistics.median(sale["money"] / sale["quantity"] for sale in closest) if closest else None


def money_text(value: float) -> str:
    """An amount with thousands separators, and cents only under 100."""
    return f"{value:,.2f}" if abs(value) < 100 else f"{value:,.0f}"


def item_lines(transactions, summaries, price_of, game_items: dict, tr: Translator) -> tuple[list[str], float, int]:
    """(one line per item, best rarity then newest first; their estimated value; how many have no price).

    `transactions` are `battleLoot` transactions and `summaries` the player's battle loot records, which give
    the pool and rank an item was won at (left out when no record has it). `price_of(code, item)` estimates
    one item's price (None when unknown).
    """
    won = {
        str(item_id): loot
        for summary in summaries
        for loot in summary.get("poolLoot") or []
        if (item_id := (loot.get("item") or {}).get("_id"))
    }
    entries, worth, unpriced = [], 0.0, 0
    for transaction in transactions:
        item = transaction.get("item") or {}
        code = str(transaction.get("itemCode") or item.get("code") or "")
        if not code:
            continue
        quantity = transaction.get("quantity") or 1
        rarity = (game_items.get(code) or {}).get("rarity")
        parts = [f"{RARITY_EMOJI.get(rarity, '❔')} **{item_label(code, tr)}**" + (f" ×{quantity}" if quantity != 1 else "")]
        price = price_of(code, item)
        if price is None:
            unpriced += quantity
        else:
            worth += price * quantity
            parts.append(f"≈ {money_text(price * quantity)}")
        stats = {skill: [value] for skill, value in (item.get("skills") or {}).items() if isinstance(value, (int, float))}
        if stats:
            parts.append(stats_text(stats, tr))
        loot = won.get(str(item.get("_id"))) or {}
        if loot.get("pool") in ("round", "battle") and loot.get("rank"):
            parts.append(tr(f"battle_loot.won_{loot['pool']}", rank=loot["rank"]))
        received = parse_time(transaction.get("createdAt"))
        if received:
            parts.append(to_local(received).strftime(TIME_FORMAT))
        order = RARITY_ORDER.index(rarity) if rarity in RARITY_ORDER else -1
        entries.append((-order, -(received.timestamp() if received else 0), " · ".join(parts)))
    entries.sort(key=lambda entry: entry[:2])
    return [line for *_, line in entries], worth, unpriced


def case_value(totals: dict, market_prices: dict) -> tuple[float, int]:
    """(market value of the green and red cases in `totals`, how many cases have no price and are left out)."""
    value, unpriced = 0.0, 0
    for code in CASE_CODES:
        price = market_prices.get(code)
        if isinstance(price, (int, float)):
            value += totals[code] * price
        else:
            unpriced += totals[code]
    return value, unpriced


def summary_lines(transactions, summaries, totals: dict, market_prices: dict, price_of, unread: int,
                  game_items: dict, tr: Translator) -> list[str]:
    """The last 24 hours: estimated total, damage and hits, cases and money, warnings, then the pool items.

    `totals` comes from `battle_totals` and `unread` counts the ended battles whose loot record couldn't be read.
    Lines with nothing to show are left out.
    """
    items, items_worth, unpriced = item_lines(transactions, summaries, price_of, game_items, tr)
    cases_worth, unpriced_cases = case_value(totals, market_prices)
    money = totals["bounty"] + totals["contract"]
    lines = [tr("battle_loot.worth", total=money_text(items_worth + cases_worth + money)),
             tr("battle_loot.fights", damage=_fmt_short(totals["damage"]), hits=f"{totals['hits']:,}")]
    extras = []
    if totals["case1"] or totals["case2"]:
        counts = " ".join(f"{emoji}{totals[code]}" for code, emoji in zip(CASE_CODES, ("🟢", "🔴")) if totals[code])
        extras.append(tr("battle_loot.cases", counts=counts) + (f" **{money_text(cases_worth)}**" if cases_worth else ""))
    if totals["toolboxes"]:
        extras.append(f"🧰 {totals['toolboxes']}")
    if money:
        extras.append(f"💰 **{money_text(money)}**")
    if extras:
        lines.append(" · ".join(extras))
    for key, count in (("partial", totals["partial"]), ("unpriced", unpriced + unpriced_cases), ("unread", unread)):
        if count:
            lines.append(tr(f"battle_loot.{key}", count=count))
    lines.append("")
    lines += [tr("battle_loot.received", count=len(items)), *items] if items else [tr("battle_loot.no_items")]
    return lines


def pool_entry(pool: dict, player_id: str) -> int | None:
    """The player's position in the pool's `items`, or None when they aren't among them."""
    return next((i for i, entry in enumerate(pool["items"]) if str(entry.get("user")) == player_id), None)


def held_item(pool: dict, player_id: str) -> dict | None:
    """The pool item the player's rank would get now, or None."""
    index = pool_entry(pool, player_id)
    item = pool["items"][index].get("lootItem") if index is not None else None
    return item if isinstance(item, dict) and item.get("code") else None


def pool_line(pool: dict, player_id: str, price_of, game_items: dict, tr: Translator) -> str:
    """The item the player's rank would get now in one pool, its estimated price and the rank."""
    index = pool_entry(pool, player_id)
    if index is None:
        # with the whole ranking read they dealt no damage in this pool; otherwise they are further down
        return tr("loot_targets.pool_missing" if pool["complete"] else "loot_targets.pool_beyond", pool=pool["label"])
    rank = f"#{pool['items'][index].get('rank')}"
    item = held_item(pool, player_id)
    if item is None:
        return f"{pool['label']} · {tr('loot_targets.no_item')} · {rank}"
    code = str(item["code"])
    text = f"{pool['label']} · {RARITY_EMOJI.get((game_items.get(code) or {}).get('rarity'), '❔')} {item_label(code, tr)}"
    price = price_of(code, item)
    return text + (f" **{money_text(price)}**" if price is not None else "") + f" · {rank}"


def battle_block(battle: dict, summary: dict, pools: list[dict] | None, player_id: str, country_names: dict,
                 game_items: dict, price_of, tr: Translator) -> str:
    """An ongoing battle: its link, the player's damage and hits so far, and the item they hold now in each pool.

    `summary` is their loot record in the battle. `pools` is None when the rankings couldn't be read.
    `price_of(code, item)` estimates an item's price (None when unknown).
    """
    lines = [battle_title(battle, country_names, tr), tr(
        "battle_loot.so_far", damage=_fmt_short(summary.get("totalDmg") or 0), hits=f"{summary.get('hits') or 0:,}")]
    if pools is None:
        return "\n".join(lines + [tr("battle_loot.ranking_failed")])
    return "\n".join(lines + [pool_line(pool, player_id, price_of, game_items, tr) for pool in pools])


def build_embeds(player: str, summary: list[str], blocks: list[str], unread: int, tr: Translator) -> list[discord.Embed]:
    """The report as description-only embeds of at most `EMBED_LIMIT` characters, "(i/N)" when there are several.

    `summary` are the lines of the last 24 hours and `blocks` the ongoing battles' texts, never split.
    `unread` counts the ongoing battles that couldn't be read, so the player may be fighting in them.
    """
    title = tr("battle_loot.title", player=player)  # titles don't render markdown, so no escaping
    ongoing = list(blocks)
    if unread:
        ongoing.append(tr("battle_loot.unread", count=unread))
    heading = tr("battle_loot.ongoing" if ongoing else "battle_loot.no_ongoing")
    # the heading shares a part with the first battle, so a page break can't separate them
    parts = summary + ["", "\n".join([heading, *ongoing[:1]]), *ongoing[1:]]
    budget = EMBED_LIMIT - len(title) - len(" (10/10)")
    pages = [""]
    for part in parts:
        if pages[-1] and len(pages[-1]) + 1 + len(part) > budget:
            pages.append(part)
        else:
            pages[-1] = f"{pages[-1]}\n{part}" if pages[-1] else part
    return [
        discord.Embed(title=title if len(pages) == 1 else f"{title} ({index}/{len(pages)})", description=page,
                      color=EMBED_COLOR)
        for index, page in enumerate(pages, start=1)
    ]


async def read_pools(battle: dict, player_id: str, tr: Translator) -> list[dict] | None:
    """The current round's and the battle's pool ([{"label", "items", "complete"}]), or None when a read failed.

    Each ranking is read from the top until the player is found, at most MAX_RANKING_PAGES pages.
    """
    def found(items: list[dict]) -> bool:
        return any(str(item.get("user")) == player_id for item in items)

    scopes = pool_scopes(battle, tr)
    rankings = await asyncio.gather(*(
        warera.battles.get_ranking_pages(scope, "damage", "user", "merged", stop=found, max_pages=MAX_RANKING_PAGES)
        for _, _, scope in scopes
    ))
    if any(ranking is None for ranking in rankings):
        return None
    return [{"label": label, "items": items, "complete": complete}
            for (_, label, _), (items, complete) in zip(scopes, rankings)]


class BattleLoot(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="battle_loot",
        description="Battle loot a player got in the last 24h, and their loot position in ongoing battles.",
    )
    @app_commands.describe(player="WarEra username (default: you)")
    async def battle_loot_command(self, interaction: discord.Interaction, player: str | None = None):
        # the report is public; every other answer is private (`_reply_private`)
        await interaction.response.defer()
        tr = await get_translator(interaction.guild_id)
        player = (player or "").strip() or None  # a blank option means the caller
        try:
            embeds, problem = await self._report(interaction, player, tr)
        except Exception:
            # without this the public "thinking…" placeholder would stay forever
            logger.exception("/battle_loot failed")
            embeds, problem = [], tr("battle_loot.unavailable")
        if problem:
            await _reply_private(interaction, problem)
            return
        for message_embeds in _messages(embeds):
            await interaction.followup.send(embeds=message_embeds)

    async def _report(self, interaction: discord.Interaction, player: str | None,
                      tr: Translator) -> tuple[list[discord.Embed], str | None]:
        """(the report's embeds, None), or ([], the text explaining why there is no report)."""
        player_id = await resolve_player_id(interaction, player)
        if not player_id:
            if player:
                return [], tr("battle_loot.player_not_found", name=discord.utils.escape_markdown(player))
            return [], tr("battle_loot.self_not_found")

        now = datetime.now(timezone.utc)
        start = now - LOOT_WINDOW
        users, game_config, countries, live_prices, transactions, active, ended = await asyncio.gather(
            warera.users.get_many([player_id]),
            warera.game.get_config(),
            warera.countries.get_all(),
            warera.market.get_prices(),
            warera.market.get_user_transactions_since(player_id, "battleLoot", api_time(start)),
            warera.battles.get_active(),
            warera.battles.get_ended_since(api_time(start - BATTLE_LOOKBACK)),
        )
        user = users.get(player_id)
        if not user or not game_config or transactions is None or active is None or ended is None:
            return [], tr("battle_loot.unavailable")
        game_items = game_config.get("items") or {}
        country_names = {str(country.get("_id")): str(country.get("name") or "") for country in countries or []}

        pairs = [(battle_id, player_id) for battle_id in candidate_battles(active + ended, start, now)]
        records = await warera.battles.get_loot_summaries_many(pairs)
        # a pair maps to None when the player didn't hit the battle, and is missing when the read failed
        summaries = {battle_id: summary for (battle_id, _), summary in records.items() if summary}
        active_ids = {str(battle.get("_id")) for battle in active}
        failed = [battle_id for battle_id, _ in pairs if (battle_id, player_id) not in records]
        unread_active = sum(battle_id in active_ids for battle_id in failed)

        fighting = [battle for battle in active if str(battle.get("_id")) in summaries]
        # the battle hit last comes first
        fighting.sort(key=lambda battle: str(summaries[str(battle["_id"])].get("updatedAt") or ""), reverse=True)
        pools = await asyncio.gather(*(read_pools(battle, player_id, tr) for battle in fighting))

        market_prices = live_prices if isinstance(live_prices, dict) else {}
        held = [item for battle_pools in pools for pool in battle_pools or [] if (item := held_item(pool, player_id))]
        codes = {str(item.get("itemCode")) for item in transactions if item.get("itemCode")} | {str(item["code"]) for item in held}
        sales = await warera.market.get_recent_sales_many(sorted(codes - set(market_prices)), limit=SALES_READ)

        def price_of(code: str, item: dict) -> float | None:
            return estimate_price(code, item, sales, market_prices, game_items)

        blocks = [
            battle_block(battle, summaries[str(battle["_id"])], battle_pools, player_id, country_names, game_items,
                         price_of, tr)
            for battle, battle_pools in zip(fighting, pools)
        ]
        # hits can land while the report is read, so the window's end lies after every record; the hour covers
        # a clock behind the API's
        end = datetime.now(timezone.utc) + timedelta(hours=1)
        totals = battle_totals(summaries.values(), start, end)
        lines = summary_lines(transactions, summaries.values(), totals, market_prices, price_of, len(failed) - unread_active,
                              game_items, tr)
        return build_embeds(str(user.get("username") or player_id), lines, blocks, unread_active, tr), None


async def setup(bot: commands.Bot):
    """Extension entry point for bot.load_extension."""
    await bot.add_cog(BattleLoot(bot))
