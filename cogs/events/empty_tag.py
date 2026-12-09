"""Reply to player messages that hold nothing but tags, asking for a few words of context.

A message made only of user, role, ``@everyone`` or ``@here`` mentions rarely gets an answer: the
people tagged can't tell what it is about. The bot replies to such a message with a short hint, unless
the author sends another message in the same channel (usually the missing context) or edits the
message to add text within `FOLLOW_UP_WAIT` seconds.
"""
import asyncio
import logging
import re

import discord
from discord.ext import commands

from config import config
from utils.i18n import get_translator

logger = logging.getLogger(__name__)

# user (<@id>, <@!id>) and role (<@&id>) mentions, plus @everyone / @here
TAG_PATTERN = re.compile(r"<@[!&]?\d+>|@everyone|@here")
# custom emoji (<:name:id>, <a:name:id>) add no context, but their names would count as text
CUSTOM_EMOJI_PATTERN = re.compile(r"<a?:\w+:\d+>")
# seconds the author has to follow up with the context before the bot replies
FOLLOW_UP_WAIT = 0


def is_tags_only(content: str) -> bool:
    """Whether a message's text is one or more tags and nothing else.

    Spaces, punctuation, Unicode emoji and custom emoji around the tags don't count as context, so
    ``"@Role ?"`` or ``"@A @B 👀"`` are tags only. Any letter or digit outside a tag is context.
    Channel mentions (``<#id>``) are kept as context: they point to where the topic is.

    Args:
        content: The message's raw content, with mentions in Discord's ``<@id>`` / ``<@&id>`` form.

    Returns:
        True when the content has at least one tag and no letter or digit outside the tags.
    """
    if not TAG_PATTERN.search(content):
        return False
    rest = CUSTOM_EMOJI_PATTERN.sub("", TAG_PATTERN.sub("", content))
    return not any(char.isalnum() for char in rest)


def is_player_message(message: discord.Message) -> bool:
    """Whether a message is an ordinary message a player sent in the configured server.

    Bots (this one included), webhooks and system messages are skipped. So are replies, whose
    referenced message gives the tag its context, and messages with attachments, stickers or a poll,
    which carry their own context.

    Args:
        message: The message to check.

    Returns:
        True when the tag check should run on the message.
    """
    return (
        message.guild is not None
        and message.guild.id == config["guild"]
        and not message.author.bot
        and not message.author.system
        and message.webhook_id is None
        and message.type == discord.MessageType.default
        and message.reference is None
        and not message.attachments
        and not message.stickers
        and getattr(message, "poll", None) is None
    )


class EmptyTag(commands.Cog):
    """Reply to tag-only player messages with a hint to add context."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Reply to a player's message that holds only tags, once the author had time to follow up.

        The reply waits `FOLLOW_UP_WAIT` seconds and is skipped when, meanwhile, the author sends
        another message in the same channel or edits this one to add text. A message deleted during
        the wait gets no reply. The reply pings only the author; the tagged roles and members are
        not pinged again.
        """
        if not is_player_message(message) or not is_tags_only(message.content):
            return

        def follow_up(other: discord.Message) -> bool:
            return other.author.id == message.author.id and other.channel.id == message.channel.id

        try:
            await self.bot.wait_for("message", check=follow_up, timeout=FOLLOW_UP_WAIT)
            return
        except asyncio.TimeoutError:
            pass

        # an edit during the wait updates the cached message object in place
        if not is_tags_only(message.content):
            return

        tr = await get_translator(message.guild)
        try:
            await message.reply(
                tr("empty_tag.reply"),
                allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=False, replied_user=True),
            )
        except discord.HTTPException as error:
            # the message was deleted during the wait, or the bot can't write in the channel
            logger.debug("No empty-tag reply to message %s: %s", message.id, error)


async def setup(bot: commands.Bot):
    """Extension entry point called by `bot.load_extension` (see run.py)."""
    await bot.add_cog(EmptyTag(bot))
