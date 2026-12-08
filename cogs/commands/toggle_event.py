"""/toggle_event: lets a developer turn one of the bot's events off or back on.

Only events count (the cogs in ``cogs/events/``, listed in `utils.events.EVENT_EXTENSIONS`), never
background jobs or commands. Turning an event off unloads its extension, so its listeners stop at once;
turning it on loads it again. The choice is saved per guild and run.py applies it at startup, so an
event stays off after a restart.
"""
import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands

from config import config
from utils import db
from utils.common import is_developer
from utils.events import EVENTS
from utils.i18n import get_translator

logger = logging.getLogger(__name__)


class ToggleEvent(commands.Cog):
    """The developer-only /toggle_event command."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # one change at a time, so two developers can't interleave a load and the saved list
        self._lock = asyncio.Lock()

    def _is_on(self, name: str) -> bool:
        """Whether an event's extension is loaded right now, i.e. its listeners are running."""
        return EVENTS[name] in self.bot.extensions

    async def event_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        """Offer every event whose name contains the typed text, labeled with its current state."""
        if not is_developer(interaction.user):
            return []
        tr = await get_translator(interaction.guild_id)
        lower = (current or "").lower()
        return [
            app_commands.Choice(
                name=f"{name} ({tr('toggle_event.on' if self._is_on(name) else 'toggle_event.off')})", value=name
            )
            for name in sorted(EVENTS)
            if lower in name.lower()
        ][:25]

    @app_commands.command(name="toggle_event", description="Turn one of the bot's events off or back on (developers only).")
    @app_commands.describe(event="Event to change", enabled="True turns the event on, False turns it off")
    @app_commands.autocomplete(event=event_autocomplete)
    async def toggle_event(self, interaction: discord.Interaction, event: str, enabled: bool):
        """Turn an event on or off right away and save the choice so it survives a restart.

        The live change comes first: if the event's extension can't be loaded, nothing is saved and the
        error is reported. When the event is already in the requested state, the choice is still saved.
        If saving fails, the change applies only until the next restart, and the reply says so.

        Args:
            interaction: The slash-command interaction; refused unless the user is a developer.
            event: Event name from `utils.events.EVENTS`, such as ``empty_tag``.
            enabled: True to turn the event on, False to turn it off.
        """
        tr = await get_translator(interaction.guild_id)
        if not is_developer(interaction.user):
            await interaction.response.send_message(tr("common.not_authorized"), ephemeral=True)
            return

        name = event.strip()
        extension = EVENTS.get(name)
        if extension is None:
            available = ", ".join(f"`{known}`" for known in sorted(EVENTS))
            await interaction.response.send_message(tr("toggle_event.unknown", event=name, available=available), ephemeral=True)
            return

        # loading an extension and the database round trips can outlast the 3-second reply window
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self._lock:
            changed = self._is_on(name) != enabled
            if changed:
                try:
                    if enabled:
                        await self.bot.load_extension(extension)
                    else:
                        await self.bot.unload_extension(extension)
                except commands.ExtensionError as exc:
                    logger.exception("Could not turn event %s %s", name, "on" if enabled else "off")
                    await interaction.followup.send(
                        tr("toggle_event.failed", event=name, error=f"{type(exc).__name__}: {exc}")[:2000], ephemeral=True
                    )
                    return
                logger.info("Event %s turned %s by %s (%s)", name, "on" if enabled else "off", interaction.user, interaction.user.id)

            state = tr("toggle_event.on" if enabled else "toggle_event.off")
            key = "toggle_event.changed" if changed else "toggle_event.unchanged"
            try:
                disabled = set(await asyncio.to_thread(db.get_disabled_events, config["guild"]))
                if enabled:
                    disabled.discard(name)
                else:
                    disabled.add(name)
                await asyncio.to_thread(db.set_disabled_events, config["guild"], sorted(disabled))
            except Exception:
                logger.exception("Could not save the disabled events after changing %s", name)
                key = "toggle_event.not_saved"

        await interaction.followup.send(tr(key, event=name, state=state), ephemeral=True)


async def setup(bot: commands.Bot):
    """Extension entry point called by `bot.load_extension` (see run.py)."""
    await bot.add_cog(ToggleEvent(bot))
