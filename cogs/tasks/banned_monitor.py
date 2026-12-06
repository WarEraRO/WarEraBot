"""Banned player report: Citizen/Newbie members whose WarEra account is banned.

Every ``task_intervals.banned_monitor`` (config.json, 24 h) the job checks every member holding
``roles.citizen`` or ``roles.newbie`` and posts the ones whose player is banned in game
(``user.getUserLite`` -> ``infos.isBanned``; the key is absent for players who are not banned) to
``channels.reports``, so an admin can remove their roles. The bot never removes the roles itself.

Players are matched by their database link first and by server nickname otherwise. Members whose
player can't be found or loaded are only counted in the footer (the ``unidentified_members`` job
reports unmatched nicknames). Nothing is posted when nobody is banned, except on a ``/run_job`` run,
which always posts so the caller sees a result.
"""

import asyncio
import logging
from collections import Counter

import discord
from discord.ext import commands, tasks

from config import config, task_interval
from utils.api import warera
from utils.db import get_api_ids_by_discord_id
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

PROFILE_URL = "https://app.warera.io/user/{}"
EMBED_COLOR = discord.Color.red()
FIELD_LIMIT = 1024
EMBED_LIMIT = 4000   # the user's cap for report embeds (Discord's own is 6000)
MAX_FIELDS = 25


def is_banned(user: dict) -> bool:
    """Whether a WarEra player is banned.

    Args:
        user: A ``user.getUserLite`` or ``user.getUserById`` payload.

    Returns:
        True only when ``infos.isBanned`` is literally true. The API leaves the key out for players
        who aren't banned (observed 2026-12-06).
    """
    return (user.get("infos") or {}).get("isBanned") is True


def _link_text(name: str) -> str:
    """Escape a player name for use as masked-link text (markdown and the link brackets)."""
    return discord.utils.escape_markdown(name).replace("[", "\\[").replace("]", "\\]")


def report_line(member, user: dict, role_names: list[str]) -> str:
    """One report line: member mention, in-game profile link and the roles to remove.

    Args:
        member: The Discord member (only ``id`` is read).
        user: Their WarEra player.
        role_names: Names of the Citizen/Newbie roles the member holds.

    Returns:
        ``• <@id> — [username](<profile>) — Citizen, Newbie``. The mention sits inside an embed, so it
        notifies nobody.
    """
    name = _link_text(user.get("username") or user.get("_id") or "?")
    url = PROFILE_URL.format(user.get("_id"))
    return f"• <@{member.id}> — [{name}]({url}) — {', '.join(role_names)}"


def build_report_embeds(lines: list[str], footer: str, tr: Translator) -> list[discord.Embed]:
    """Pack report lines into embeds without dropping any.

    Whole lines go into fields of at most 1024 characters, at most 25 fields and about 4000
    characters per embed. Several embeds are numbered "(i/N)" in the title.

    Args:
        lines: Report lines from ``report_line``.
        footer: Footer text put on every embed.
        tr: Translator for the title, description and field names.

    Returns:
        The embeds to send, in order (one when ``lines`` is empty: the "nobody banned" report).
    """
    title = tr("banned_monitor.title")
    if not lines:
        embed = discord.Embed(title=title, description=tr("banned_monitor.none_found"),
                              color=discord.Color.green())
        embed.set_footer(text=footer)
        return [embed]

    description = tr("banned_monitor.description")
    field_name = tr("banned_monitor.field")
    fields: list[str] = []
    chunk = ""
    for line in lines:
        if chunk and len(chunk) + 1 + len(line) > FIELD_LIMIT:
            fields.append(chunk)
            chunk = ""
        chunk = f"{chunk}\n{line}" if chunk else line
    if chunk:
        fields.append(chunk)

    # room for the "(i/N)" suffix and the footer
    base = len(title) + 12 + len(description) + len(footer)
    pages: list[list[str]] = [[]]
    size = base
    for value in fields:
        name_len = len(field_name) if not pages[-1] else 1
        if pages[-1] and (size + name_len + len(value) > EMBED_LIMIT or len(pages[-1]) >= MAX_FIELDS):
            pages.append([])
            size = base
            name_len = len(field_name)
        pages[-1].append(value)
        size += name_len + len(value)

    embeds = []
    for index, page in enumerate(pages, start=1):
        page_title = f"{title} ({index}/{len(pages)})" if len(pages) > 1 else title
        embed = discord.Embed(title=page_title, description=description, color=EMBED_COLOR)
        for position, value in enumerate(page):
            embed.add_field(name=field_name if position == 0 else "​", value=value, inline=False)
        embed.set_footer(text=footer)
        embeds.append(embed)
    return embeds


class BannedMonitorJob(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.banned_monitor.start()

    def cog_unload(self):
        """Stop the loop when the extension is unloaded."""
        self.banned_monitor.cancel()

    async def _load_players(self, members) -> dict:
        """Map each member to their loaded WarEra player; members whose player didn't load are left out.

        Linked members (database Discord id -> API id) are fetched by id. Unlinked members, or every
        member when the link table can't be read, are resolved by their server nickname, except
        members whose nickname another unlinked member also uses (they would share one player).

        Args:
            members: Discord members to resolve.

        Returns:
            ``{member: user}`` (``user.getUserLite`` payloads) for the members whose player was found
            and loaded.
        """
        try:
            linked_ids = await asyncio.to_thread(get_api_ids_by_discord_id)
        except Exception:
            logger.warning("banned_monitor: could not read player links, matching by nickname only", exc_info=True)
            linked_ids = {}
        api_ids = {m: linked_ids[str(m.id)] for m in members if linked_ids.get(str(m.id))}

        unlinked = [m for m in members if m not in api_ids]
        # a nickname shared by two unlinked members can't tell them apart: report neither by name
        name_counts = Counter(m.display_name for m in unlinked)
        unlinked = [m for m in unlinked if name_counts[m.display_name] == 1]
        if unlinked:
            by_name = await warera.users.ids_by_name([m.display_name for m in unlinked])
            for member in unlinked:
                if by_name.get(member.display_name):
                    api_ids[member] = by_name[member.display_name]

        users = await warera.users.get_many(set(api_ids.values())) if api_ids else {}
        return {m: users[api_id] for m, api_id in api_ids.items() if api_id in users}

    @tasks.loop(**task_interval("banned_monitor"))
    async def banned_monitor(self):
        """Report Citizen/Newbie members whose WarEra account is banned to the reports channel.

        Posts only when someone is banned, except on a forced ``/run_job`` run, which always posts
        and raises whenever it can't (guild, roles or channel missing, no player loaded, send
        failed), so the caller doesn't see a false "finished". A scheduled run logs those cases
        instead and never raises, because an exception would stop the loop until a restart.
        """
        forced = asyncio.current_task() is not self.banned_monitor.get_task()
        try:
            await self._run(forced)
        except Exception:
            if forced:
                raise
            logger.exception("banned_monitor: run failed")

    async def _run(self, forced: bool):
        """One check: load the members' players and post the banned ones.

        Args:
            forced: True for a ``/run_job`` run (always posts; raises ``RuntimeError`` when it
                can't), False for a scheduled run (posts only banned members; logs and returns).
        """
        def give_up(reason: str):
            logger.warning("banned_monitor: %s", reason)
            if forced:
                raise RuntimeError(reason)

        guild = self.bot.get_guild(config["guild"])
        if guild is None:
            return give_up("guild not found")
        roles = config.get("roles", {})
        watched = [role for role in (guild.get_role(roles.get("citizen") or 0),
                                     guild.get_role(roles.get("newbie") or 0)) if role is not None]
        if not watched:
            return give_up("roles.citizen and roles.newbie not found in the guild")

        members = {m for role in watched for m in role.members if not m.bot}
        players = await self._load_players(members)
        unmatched = len(members) - len(players)
        if members and not players:
            return give_up(f"none of {len(members)} members could be loaded, nothing checked")

        banned = sorted(((m, u) for m, u in players.items() if is_banned(u)),
                        key=lambda pair: (pair[0].display_name.lower(), pair[0].id))
        logger.info("banned_monitor: %d banned of %d checked, %d not matched", len(banned), len(players), unmatched)
        if not banned and not forced:
            return

        channel = guild.get_channel(config.get("channels", {}).get("reports") or 0)
        if not isinstance(channel, discord.abc.Messageable):
            return give_up(f"channels.reports missing or not a text channel, {len(banned)} banned members not reported")

        tr = await get_translator(guild)
        lines = [report_line(m, u, [r.name for r in watched if r in m.roles]) for m, u in banned]
        footer = tr("banned_monitor.footer", banned=len(banned), checked=len(players), unmatched=unmatched)
        for embed in build_report_embeds(lines, footer, tr):
            try:
                await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException as exc:
                return give_up(f"could not post the report: {exc}")

    @banned_monitor.before_loop
    async def before_banned_monitor(self):
        """Wait for the gateway cache (guild members and roles) before the first run."""
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    """Extension entry point: register the banned player job (its loop starts in ``__init__``)."""
    await bot.add_cog(BannedMonitorJob(bot))
