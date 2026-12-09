"""/channel_history: send the member a private message with a channel's messages from the last 3, 5 or 7 days as a file.

The DM also carries a ready-made prompt, so the member can have another AI assistant summarize the file.

Access follows Discord's own rules: a member can export only a channel they can view and whose history they can read
(private threads also need membership). The `channel` option is autocompleted with those channels, but Discord lets a
member type any id, so the command checks access again and answers "not found or no access" either way, never
revealing whether a channel they can't see exists. Exports in progress are tracked in memory, one per member.
"""
import io
import logging
import re
import unicodedata
import zipfile
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Union

import discord
from discord import app_commands
from discord.ext import commands

from utils.common import to_local
from utils.i18n import Translator, get_translator

logger = logging.getLogger(__name__)

# the newest messages kept per export; it bounds both the API calls (100 messages each) and the file size
MAX_MESSAGES = 10_000
# Discord's attachment limit for bots is 10 MiB; stay under it with room for the request overhead
MAX_FILE_BYTES = 8 * 1024 * 1024
AUTOCOMPLETE_LIMIT = 25
CHOICE_NAME_LIMIT = 100
THREAD_ICON = "🧵"

# channel types that hold messages; forums and categories have none of their own (a forum's posts are threads)
ExportableChannel = Union[discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.Thread]
EXPORTABLE_TYPES = (discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.Thread)

# sent as written by the user who requested the command (2026-12-09), in every server language
SUMMARY_PROMPT = """Analyze the attached Discord conversation spanning multiple days or weeks and produce a **short, concise summary** of only the most relevant information.

Highlight:
- **Main topics:** What was discussed.
- **Key takeaways:** Important facts, updates, and developments.
- **Decisions:** Agreements and conclusions reached.
- **Action items:** Important tasks, responsibilities, and deadlines.
- **Open issues:** Unresolved questions or problems.
- **Next steps:** Relevant future plans.

Connect related discussions across different days rather than summarizing messages individually.

Prioritize actionable and meaningful information. Ignore casual chatter, jokes, and repetitive messages.

**Keep the output brief and easy to scan. Include only essential details, avoid unnecessary explanations, and do not invent information.**"""

PERIOD_CHOICES = [
    app_commands.Choice(name="3d", value=3),
    app_commands.Choice(name="5d", value=5),
    app_commands.Choice(name="7d", value=7),
]

_MENTION = re.compile(r"^<#(\d+)>$")


def _fold(text: str) -> str:
    """Lowercase ``text`` and drop diacritics, so typing "stiri" finds "știri" in autocomplete."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def channel_label(channel: ExportableChannel) -> str:
    """The autocomplete and reply label: ``#name`` for a channel, ``🧵 name · #parent`` for a thread."""
    if isinstance(channel, discord.Thread):
        parent = f" · #{channel.parent.name}" if channel.parent else ""
        return f"{THREAD_ICON} {channel.name}{parent}"
    return f"#{channel.name}"


def can_read(channel: ExportableChannel, member: discord.Member) -> bool:
    """Whether ``member`` can view ``channel`` and read its message history, judged from cached data only.

    A private thread also needs membership, which the cache may not know: here it counts only for the thread's owner,
    a cached thread member or someone with Manage Threads. `member_can_read` confirms membership with the API.
    """
    try:
        permissions = channel.permissions_for(member)
    except discord.ClientException:  # a thread whose parent is not cached
        return False
    if not (permissions.view_channel and permissions.read_message_history):
        return False
    if isinstance(channel, discord.Thread) and channel.is_private() and not permissions.manage_threads:
        return channel.owner_id == member.id or channel.get_member(member.id) is not None
    return True


async def member_can_read(channel: ExportableChannel, member: discord.Member) -> bool:
    """`can_read`, except that private-thread membership is always confirmed through the API.

    The cached thread member list can be stale (a member removed from the thread), so outside its owner and members
    with Manage Threads, a private thread counts only when the API still lists the member.
    """
    if not isinstance(channel, discord.Thread) or not channel.is_private():
        return can_read(channel, member)
    try:
        permissions = channel.permissions_for(member)
    except discord.ClientException:
        return False
    if not (permissions.view_channel and permissions.read_message_history):
        return False
    if permissions.manage_threads or channel.owner_id == member.id:
        return True
    try:
        await channel.fetch_member(member.id)
    except discord.HTTPException:
        return False
    return True


def exportable_channels(guild: discord.Guild) -> List[ExportableChannel]:
    """The guild's message channels in sidebar order, followed by its cached (active) threads by parent position."""
    channels: List[ExportableChannel] = [
        channel
        for _, members in guild.by_category()
        for channel in members
        if isinstance(channel, EXPORTABLE_TYPES)
    ]
    threads = sorted(
        guild.threads,
        key=lambda thread: (thread.parent.position if thread.parent else -1, thread.parent_id, thread.name.casefold()),
    )
    return channels + threads


def parse_channel_id(value: str) -> Optional[int]:
    """The channel id in an autocomplete value, a typed id or a ``<#id>`` mention; None for anything else."""
    value = value.strip()
    match = _MENTION.match(value)
    if match:
        return int(match.group(1))
    return int(value) if value.isdigit() else None


async def resolve_channel(guild: discord.Guild, value: str, member: discord.Member) -> Optional[ExportableChannel]:
    """The message channel or thread of ``guild`` that ``value`` names, if ``member`` may read its history.

    ``value`` is an id (what autocomplete sends), a ``<#id>`` mention, or a channel name typed without picking a
    suggestion, which must match exactly one channel the member can read. A channel of another server, one the member
    can't read and one that doesn't exist all return None, so the reply can't tell them apart. An id that is not
    cached (an archived thread) is fetched from the API.
    """
    channel_id = parse_channel_id(value)
    if channel_id is None:
        name = _fold(value.strip().lstrip("#"))
        matches = [
            channel for channel in exportable_channels(guild) if _fold(channel.name) == name and can_read(channel, member)
        ]
        return matches[0] if len(matches) == 1 else None

    channel = guild.get_channel_or_thread(channel_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(channel_id)
        except (discord.HTTPException, discord.InvalidData):
            return None
    if not isinstance(channel, EXPORTABLE_TYPES) or channel.guild.id != guild.id:
        return None
    return channel if await member_can_read(channel, member) else None


def _indent(text: str, prefix: str = "    ") -> str:
    """Every line of ``text`` after the first indented by ``prefix``, so multi-line messages stay under their header."""
    return text.replace("\n", "\n" + prefix)


def _embed_lines(embed: discord.Embed, tr: Translator) -> List[str]:
    """The readable parts of one embed (author, title, description, fields, footer) as indented lines."""
    parts: List[str] = []
    for text in (embed.author.name, embed.title, embed.description):
        if text:
            parts.append(text)
    for field in embed.fields:
        parts.append(f"{field.name}: {field.value}")
    if embed.footer.text:
        parts.append(embed.footer.text)
    if not parts:
        return []
    return [f"    [{tr('channel_history.file.embed')}] " + _indent("\n".join(parts), "        ")]


def _attachment_lines(attachments: List[discord.Attachment], embeds: List[discord.Embed], tr: Translator) -> List[str]:
    """The indented lines for the attachments (file names) and embeds of a message or of a forwarded message."""
    lines: List[str] = []
    for attachment in attachments:
        lines.append(f"    [{tr('channel_history.file.attachment')}] {attachment.filename}")
    for embed in embeds:
        lines.extend(_embed_lines(embed, tr))
    return lines


def format_message(message: discord.Message, tr: Translator) -> List[str]:
    """One message as text lines, or none when it has nothing readable.

    A normal message is ``[HH:MM] Author: text``, preceded by the message it replies to and followed by indented
    forwards, attachments, embeds, stickers and polls. A system message (join, pin, boost) is ``[HH:MM] * text``.
    """
    time = to_local(message.created_at).strftime("%H:%M")
    if message.is_system():
        try:
            text = message.system_content
        except Exception:  # discord.py's English rendering can fail on partial data (e.g. a missing mention)
            text = ""
        return [f"[{time}] * {_indent(text)}"] if text else []

    author = message.author.display_name
    if message.author.bot:
        author += f" [{tr('channel_history.file.bot')}]"
    header = f"[{time}] {author}:"
    if message.content:
        header += " " + _indent(message.clean_content)
    if message.edited_at:
        header += f" ({tr('channel_history.file.edited')})"

    lines = [header]
    reference = message.reference.resolved if message.reference else None
    if isinstance(reference, discord.Message) and message.type is discord.MessageType.reply:
        snippet = reference.clean_content.replace("\n", " ")
        if len(snippet) > 80:
            snippet = snippet[:79] + "…"
        lines.insert(0, f"    ↪ {tr('channel_history.file.reply_to', author=reference.author.display_name)}: {snippet}")
    lines.extend(_attachment_lines(message.attachments, message.embeds, tr))
    for snapshot in message.message_snapshots:
        lines.append(f"    [{tr('channel_history.file.forwarded')}] " + _indent(snapshot.content or "", "        "))
        lines.extend(_attachment_lines(snapshot.attachments, snapshot.embeds, tr))
    for sticker in message.stickers:
        lines.append(f"    [{tr('channel_history.file.sticker')}] {sticker.name}")
    if message.poll is not None:
        answers = " | ".join(answer.text or "" for answer in message.poll.answers)
        lines.append(f"    [{tr('channel_history.file.poll')}] {message.poll.question}: {answers}")

    has_body = bool(message.content or message.attachments or message.embeds or message.message_snapshots
                    or message.stickers or message.poll)
    return lines if has_body else []


def build_export(
    messages: List[discord.Message],
    channel: ExportableChannel,
    days: int,
    start: datetime,
    end: datetime,
    requested_by: discord.abc.User,
    truncated: bool,
    tr: Translator,
) -> str:
    """The export file's text: a header, then the messages grouped by day.

    The header names the server, channel, period and message count. Messages follow oldest first, under one
    ``===== YYYY-MM-DD =====`` heading per local day. Dates and times are numeric and in the configured timezone.
    """
    local_start, local_end = to_local(start), to_local(end)
    lines = [
        tr("channel_history.file.title"),
        f"{tr('channel_history.file.server')}: {channel.guild.name}",
        f"{tr('channel_history.file.channel')}: {channel_label(channel)} ({channel.id})",
        f"{tr('channel_history.file.period')}: "
        + tr(
            "channel_history.file.period_value",
            days=days,
            start=local_start.strftime("%Y-%m-%d %H:%M"),
            end=local_end.strftime("%Y-%m-%d %H:%M"),
            timezone=local_end.strftime("%Z"),
        ),
        f"{tr('channel_history.file.messages')}: {len(messages)}",
        f"{tr('channel_history.file.exported_by')}: {requested_by.display_name}",
    ]
    if truncated:
        lines.append(tr("channel_history.file.truncated", max=MAX_MESSAGES))

    current_day = None
    for message in messages:
        message_lines = format_message(message, tr)
        if not message_lines:
            continue
        day = to_local(message.created_at).strftime("%Y-%m-%d")
        if day != current_day:
            current_day = day
            lines.extend(["", f"===== {day} ====="])
        lines.extend(message_lines)
    return "\n".join(lines) + "\n"


def export_filename(channel: ExportableChannel, days: int, end: datetime) -> str:
    """A safe file name such as ``general_7d_2026-12-09``, without extension; emoji and other symbols are dropped."""
    name = re.sub(r"[^\w-]+", "-", channel.name).strip("-_") or str(channel.id)
    return f"{name}_{days}d_{to_local(end).strftime('%Y-%m-%d')}"


def export_file(text: str, filename: str) -> Optional[discord.File]:
    """The export as a ``.txt`` file, zipped when over the attachment limit.

    Returns None when even the zip is too large to send.
    """
    data = text.encode("utf-8")
    if len(data) <= MAX_FILE_BYTES:
        return discord.File(io.BytesIO(data), filename=f"{filename}.txt")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{filename}.txt", data)
    if buffer.tell() > MAX_FILE_BYTES:
        return None
    buffer.seek(0)
    return discord.File(buffer, filename=f"{filename}.zip")


def dm_text(channel: ExportableChannel, days: int, count: int, tr: Translator) -> str:
    """The text sent with the file: what it holds, then `SUMMARY_PROMPT` in a code block so it copies in one tap."""
    intro = tr(
        "channel_history.dm_intro",
        channel=discord.utils.escape_markdown(channel_label(channel)),
        server=discord.utils.escape_markdown(channel.guild.name),
        days=days,
        count=count,
    )
    return f"{intro}\n```\n{SUMMARY_PROMPT}\n```"


class ChannelHistory(commands.Cog):
    """The /channel_history command and the in-memory set of members whose export is still running."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._exporting: set[int] = set()

    async def channel_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        """Up to 25 channels and active threads that both the member and the bot can read.

        They are filtered by the typed text: part of the name (ignoring case and diacritics) or of the id.
        """
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            return []
        needle = _fold(current.strip().lstrip("#"))
        choices: List[app_commands.Choice[str]] = []
        for channel in exportable_channels(guild):
            label = channel_label(channel)
            if needle and needle not in _fold(label) and needle not in str(channel.id):
                continue
            if not can_read(channel, member) or not can_read(channel, guild.me):
                continue
            choices.append(app_commands.Choice(name=label[:CHOICE_NAME_LIMIT], value=str(channel.id)))
            if len(choices) >= AUTOCOMPLETE_LIMIT:
                break
        return choices

    @app_commands.command(
        name="channel_history",
        description="Get a private message with a channel's messages from the last 3, 5 or 7 days, as a file.",
    )
    @app_commands.describe(
        channel="The channel to export (only channels you can read)",
        period="How many days back to include",
    )
    @app_commands.choices(period=PERIOD_CHOICES)
    @app_commands.autocomplete(channel=channel_autocomplete)
    @app_commands.guild_only()
    async def channel_history(
        self,
        interaction: discord.Interaction,
        channel: str,
        period: app_commands.Choice[int],
    ):
        """DM the member a file of the channel's messages for the chosen period, with the summary prompt.

        Access is checked first. Every reply is ephemeral; when the member's DMs are closed, the file comes in the
        ephemeral reply instead.
        """
        await interaction.response.defer(ephemeral=True, thinking=True)
        tr = await get_translator(interaction.guild_id)
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.followup.send(tr("common.guild_not_found"), ephemeral=True)
            return

        target = await resolve_channel(guild, channel, member)
        if target is None:
            await interaction.followup.send(tr("channel_history.not_found"), ephemeral=True)
            return
        label = discord.utils.escape_markdown(channel_label(target))
        if not can_read(target, guild.me):
            await interaction.followup.send(tr("channel_history.bot_no_access", channel=label), ephemeral=True)
            return
        if member.id in self._exporting:
            await interaction.followup.send(tr("channel_history.busy"), ephemeral=True)
            return

        days = period.value
        self._exporting.add(member.id)
        try:
            end = datetime.now(timezone.utc)
            start = end - timedelta(days=days)
            try:
                # newest first, so the cap keeps the most recent messages; reversed below to read oldest first.
                # One message over the cap tells whether anything was left out.
                messages = [
                    message
                    async for message in target.history(limit=MAX_MESSAGES + 1, after=start, oldest_first=False)
                ]
            except discord.HTTPException as error:
                logger.warning("channel_history: reading %s (%s) failed: %s", target, target.id, error)
                await interaction.followup.send(tr("channel_history.failed"), ephemeral=True)
                return
            truncated = len(messages) > MAX_MESSAGES
            messages = messages[:MAX_MESSAGES]
            messages.reverse()
            if not messages:
                await interaction.followup.send(tr("channel_history.empty", channel=label, days=days), ephemeral=True)
                return

            text = build_export(messages, target, days, start, end, member, truncated, tr)
            file = export_file(text, export_filename(target, days, end))
            if file is None:
                await interaction.followup.send(tr("channel_history.too_large"), ephemeral=True)
                return

            content = dm_text(target, days, len(messages), tr)
            note = tr("channel_history.truncated", max=MAX_MESSAGES) if truncated else ""
            try:
                await member.send(content=content, file=file)
            except discord.HTTPException:
                # DMs closed (Forbidden) or any other DM failure: hand the file over privately here instead
                file.reset()
                try:
                    await interaction.followup.send(
                        f"{tr('channel_history.dm_closed')}\n{note}".strip(), ephemeral=True
                    )
                    await interaction.followup.send(content=content, file=file, ephemeral=True)
                except discord.HTTPException as error:
                    logger.warning("channel_history: sending the export to %s failed: %s", member.id, error)
                    await interaction.followup.send(tr("channel_history.send_failed"), ephemeral=True)
                    return
            else:
                reply = tr("channel_history.sent", channel=label, days=days, count=len(messages))
                await interaction.followup.send(f"{reply}\n{note}".strip(), ephemeral=True)
            logger.info(
                "channel_history: %s (%s) exported %d messages of %s (%s), last %d days",
                member, member.id, len(messages), target, target.id, days,
            )
        finally:
            self._exporting.discard(member.id)


async def setup(bot: commands.Bot):
    """Extension entry point: register the ChannelHistory cog (called by `bot.load_extension`)."""
    await bot.add_cog(ChannelHistory(bot))
