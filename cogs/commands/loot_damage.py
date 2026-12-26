"""/loot_damage [player]: the damage each item rarity needs in every active battle, and the player's own damage.

Pool items go by rank in the combined (both sides) damage ranking, and each ranking entry shows the item its rank
would get now (`lootItem`, see cogs/commands/loot_targets.py). So the damage a rarity needs is 1 more than the
last rank holding that rarity or better has. Every battle has two pools, shown on a line each: the current
round's (handed out when the round ends) and the battle's (when the battle ends). A rarity the pool doesn't hold
yet is left out: the pool gains items as damage is dealt.

The player is any WarEra username, or the caller (linked account, then nickname). Battles they hit come first,
with their damage, rank and the rarity they hold now in each pool. The report is public; errors are private.

The figures are a snapshot, because damage keeps growing and ranks move. Reading every ranking in full costs
about 36 requests for 22 battles [observed 2026-12-26], so a snapshot is shared by all callers for SNAPSHOT_TTL
(PARTIAL_SNAPSHOT_TTL when a ranking or the country names couldn't be read).

Known limit: when a later page of the active-battle listing fails, `get_active` returns the battles read so
far, so a battle can be missing with no warning.
"""
import asyncio
import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from cogs.commands.fight_wealth import _messages
from cogs.commands.loot_targets import RARITY_EMOJI, _rarity_index, battle_title, pool_scopes, rarity_thresholds
from cogs.commands.mu_readiness import RARITY_ORDER
from cogs.commands.pill_dismantles import _reply_private
from cogs.commands.progression import resolve_player_id
from utils.api import warera
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

SNAPSHOT_TTL = 60  # seconds
PARTIAL_SNAPSHOT_TTL = 10  # seconds, when something couldn't be read: short, but callers waiting together share it
EMBED_LIMIT = 4000  # the user's cap per report embed
EMBED_COLOR = discord.Color.gold()
POOL_EMOJI = {"round": "🔄", "battle": "🏟️"}


@dataclass
class Pool:
    """What the report needs from one pool's damage ranking."""

    thresholds: list[tuple[str, float]]  # (rarity, damage to beat), best rarity first
    players: dict[str, tuple[float, int | None, str | None]]  # user id -> (damage, rank, rarity held now)
    complete: bool  # False when a later page failed, so ranks and rarities further down are unknown


@dataclass
class Snapshot:
    """Every active battle with its pools, as read at `taken_at`."""

    battles: list[dict]
    pools: dict[str, dict[str, Pool | None]]  # battle id -> {"round" / "battle": pool, None when unread}
    country_names: dict[str, str]
    taken_at: datetime

    @property
    def complete(self) -> bool:
        """Whether every ranking was read to its end."""
        return all(pool and pool.complete for pools in self.pools.values() for pool in pools.values())


def short_damage(value: float, up: bool) -> str:
    """Damage in 3 significant digits ("4.84M", "50.3K", "94"), rounded up or down.

    Damage a player needs is rounded up, so dealing the figure shown is always enough.
    """
    value = math.ceil(value) if up else math.floor(value)
    if value >= 1000:
        step = 10 ** (len(str(value)) - 3)
        value = (-(-value // step) if up else value // step) * step
    for divisor, suffix in ((1_000_000, "M"), (1_000, "K")):
        if value >= divisor:
            return f"{value / divisor:g}{suffix}"
    return str(value)


def digest_pool(ranking: tuple[list[dict], bool] | None, game_items: dict) -> Pool | None:
    """The Pool of a merged damage ranking (`get_ranking_pages` result), or None when it couldn't be read."""
    if ranking is None:
        return None
    items, complete = ranking
    players = {}
    for entry in items:
        rarity_index = _rarity_index(entry, game_items)
        players[str(entry.get("user"))] = (
            entry.get("value") or 0, entry.get("rank"), RARITY_ORDER[rarity_index] if rarity_index >= 0 else None)
    return Pool(rarity_thresholds(items, complete, game_items), players, complete)


def pool_line(label: str, pool: Pool | None, tr: Translator) -> str:
    """One pool: the damage each rarity it holds needs, best first, with a warning when its ranking wasn't fully read."""
    parts = [label]
    if pool:
        parts += [f"{RARITY_EMOJI[rarity]} {short_damage(value + 1, up=True)}" for rarity, value in pool.thresholds]
    if pool is None or not pool.complete:
        parts.append(tr("loot_damage.unread"))
    elif not pool.thresholds:
        parts.append(tr("loot_damage.no_items"))
    return " · ".join(parts)


def player_line(player: str, player_id: str, pools: dict[str, Pool | None], tr: Translator) -> str | None:
    """The player's damage, rank and rarity held now in each pool they hit, or None when they hit neither."""
    parts = []
    for kind, pool in pools.items():
        entry = pool.players.get(player_id) if pool else None
        if entry is None:
            continue
        damage, rank, rarity = entry
        held = RARITY_EMOJI[rarity] if rarity else tr("loot_damage.no_item")
        parts.append(f"{POOL_EMOJI[kind]} **{short_damage(damage, up=False)}** (#{rank} · {held})")
    return f"👤 {discord.utils.escape_markdown(player)}: " + " · ".join(parts) if parts else None


def battle_blocks(snapshot: Snapshot, player: str | None, player_id: str | None, tr: Translator) -> list[str]:
    """One text per battle; those the player hit first, by their damage in the battle."""
    fought, others = [], []
    for battle in snapshot.battles:
        pools = snapshot.pools[str(battle.get("_id"))]
        lines = [battle_title(battle, snapshot.country_names, tr)]
        lines += [pool_line(label, pools.get(kind), tr) for kind, label, _ in pool_scopes(battle, tr)]
        own = player_line(player or player_id, player_id, pools, tr) if player_id else None
        if own:
            damage = max(pool.players[player_id][0] for pool in pools.values() if pool and player_id in pool.players)
            fought.append((damage, "\n".join([*lines, own])))
        else:
            others.append("\n".join(lines))
    fought.sort(key=lambda block: block[0], reverse=True)
    return [text for _, text in fought] + others


def build_embeds(snapshot: Snapshot, player: str | None, player_id: str | None, tr: Translator) -> list[discord.Embed]:
    """The report as embeds of at most EMBED_LIMIT characters, "(i/N)" when there are several; battles are never split.

    `player_id` is None when the caller has no known player: the report then says so and shows only the damage needed.
    """
    title = tr("loot_damage.title")
    intro = [tr("loot_damage.intro"), " · ".join(
        f"{RARITY_EMOJI[rarity]} {tr(f'damage.rarities.{rarity}')}" for rarity in reversed(RARITY_ORDER))]
    blocks = battle_blocks(snapshot, player, player_id, tr)
    if not blocks:
        intro = [tr("loot_damage.no_battles")]
    elif player_id is None:
        intro.append(tr("loot_damage.self_not_found"))
    budget = EMBED_LIMIT - len(title) - len(" (10/10)")
    pages = ["\n".join(intro)]
    for block in blocks:
        if len(pages[-1]) + 2 + len(block) > budget:
            pages.append(block)
        else:
            pages[-1] += "\n\n" + block
    return [
        discord.Embed(title=title if len(pages) == 1 else f"{title} ({index}/{len(pages)})", description=page,
                      color=EMBED_COLOR, timestamp=snapshot.taken_at)
        for index, page in enumerate(pages, start=1)
    ]


class LootDamage(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._snapshot: Snapshot | None = None
        self._snapshot_until = 0.0  # time.monotonic() when the snapshot expires
        self._snapshot_lock = asyncio.Lock()

    @app_commands.command(
        name="loot_damage",
        description="Damage needed for each item rarity in every active battle, and a player's damage there.",
    )
    @app_commands.describe(player="WarEra username (default: you)")
    async def loot_damage_command(self, interaction: discord.Interaction, player: str | None = None):
        # the report is public; every other answer is private (`_reply_private`)
        await interaction.response.defer()
        tr = await get_translator(interaction.guild_id)
        player = (player or "").strip() or None  # a blank option means the caller
        try:
            embeds, problem = await self._report(interaction, player, tr)
        except Exception:
            # without this the public "thinking…" placeholder would stay forever
            logger.exception("/loot_damage failed")
            embeds, problem = [], tr("loot_damage.unavailable")
        if problem:
            await _reply_private(interaction, problem)
            return
        for message_embeds in _messages(embeds):
            await interaction.followup.send(embeds=message_embeds)

    async def _report(self, interaction: discord.Interaction, player: str | None,
                      tr: Translator) -> tuple[list[discord.Embed], str | None]:
        """(the report's embeds, None), or ([], the text explaining why there is no report)."""
        player_id = await resolve_player_id(interaction, player)
        if player and not player_id:
            return [], tr("battle_loot.player_not_found", name=discord.utils.escape_markdown(player))
        snapshot, users = await asyncio.gather(
            self._load_snapshot(tr), warera.users.get_many([player_id] if player_id else []))
        if snapshot is None:
            return [], tr("loot_damage.unavailable")
        name = (users.get(player_id) or {}).get("username") or player or interaction.user.display_name
        return build_embeds(snapshot, name, player_id, tr), None

    async def _load_snapshot(self, tr: Translator) -> Snapshot | None:
        """The active battles' pools, at most SNAPSHOT_TTL old, or None when the battles or gameConfig can't be read.

        Callers waiting on the lock reuse the snapshot the first one read. One with something unread is kept only
        for PARTIAL_SNAPSHOT_TTL, and a None isn't kept.
        """
        async with self._snapshot_lock:
            if self._snapshot and time.monotonic() < self._snapshot_until:
                return self._snapshot
            battles, game_config, countries = await asyncio.gather(
                warera.battles.get_active(), warera.game.get_config(), warera.countries.get_all())
            if battles is None or not game_config:
                return None
            scopes = [(str(battle.get("_id")), kind, scope)
                      for battle in battles for kind, _, scope in pool_scopes(battle, tr)]
            rankings = await asyncio.gather(*(
                warera.battles.get_ranking_pages(scope, "damage", "user", "merged") for _, _, scope in scopes))
            game_items = game_config.get("items") or {}
            pools: dict[str, dict[str, Pool | None]] = {}
            for (battle_id, kind, _), ranking in zip(scopes, rankings):
                pools.setdefault(battle_id, {})[kind] = digest_pool(ranking, game_items)
            names = {str(country.get("_id")): str(country.get("name") or "") for country in countries or []}
            snapshot = Snapshot(battles, pools, names, datetime.now(timezone.utc))
            ttl = SNAPSHOT_TTL if snapshot.complete and names else PARTIAL_SNAPSHOT_TTL
            self._snapshot, self._snapshot_until = snapshot, time.monotonic() + ttl
            return snapshot


async def setup(bot: commands.Bot):
    """Extension entry point for bot.load_extension."""
    await bot.add_cog(LootDamage(bot))
