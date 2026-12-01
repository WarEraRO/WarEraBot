import discord
from discord import app_commands
from discord.ext import commands
from typing import Optional, List
from config import config
from utils import db
from utils.api import warera
from utils.i18n import Translator, get_translator
import math
import time
import asyncio


STATUS_OPTIONS = [
    "Neutral",
    "Enemy",
    "Friend",
    "Proxy",
    "Neutral Proxy",
    "Enemy Proxy",
    "Proxy Friend",
    "Mercenary",
    "Mixed Proxy",
]

# priority for sorting (lower == higher priority)
STATUS_PRIORITY = {
    'Friend': 0,
    'Proxy Friend': 1,
    'Neutral': 2,
    'Neutral Proxy': 3,
    'Proxy': 4,
    'Mixed Proxy': 5,
    'Mercenary': 6,
    'Enemy Proxy': 7,
    'Enemy': 8,
}

EMBED_FIELD_VALUE_LIMIT = 1024


def _embed_field_value(value: object, fallback: str) -> str:
    text = str(value).strip() if value is not None else ""
    if not text:
        return fallback
    if len(text) <= EMBED_FIELD_VALUE_LIMIT:
        return text
    return text[:EMBED_FIELD_VALUE_LIMIT - 3] + "..."


def _diplomacy_entry_parts(entry: object, tr: Translator) -> tuple[str, str]:
    if isinstance(entry, dict):
        text = entry.get("text") or entry.get("info")
        entry_date = entry.get("date") or tr("diplomacy.date_unavailable")
        return str(text or "").strip(), str(entry_date).strip()
    return str(entry or "").strip(), tr("diplomacy.date_unavailable")


class Diplomacy(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # cached list of countries for autocomplete
        self._country_cache: dict = {'items': [], 'fetched_at': 0.0}
        self._country_ttl: float = 300.0
        self._country_refresh_task: asyncio.Task | None = None

    async def _get_guild(self, interaction: discord.Interaction) -> Optional[discord.Guild]:
        return interaction.guild or self.bot.get_guild(config.get('guild'))

    def _member_has_government(self, member: discord.Member) -> bool:
        gov_ids = config.get('roles', {}).get('government', [])
        if not gov_ids:
            return False
        return any(r.id in gov_ids for r in getattr(member, 'roles', []))

    def _normalize_status(self, s: str) -> str:
        # Normalize to Title Case so it matches entries in STATUS_OPTIONS
        return (s or '').strip().title()

    def _build_country_record(self, country: str, record: Optional[dict]) -> dict:
        if not record:
            return {'country_name': country, 'status': None, 'description': None, 'diplomacy': []}
        return {'country_name': country, 'status': record.get('status'), 'description': record.get('description'), 'diplomacy': record.get('diplomacy') or []}

    @app_commands.command(name="diplomacy", description="Show diplomacy info for countries (paginated).")
    @app_commands.describe(country_name="Optional country name to show details for")
    async def diplomacy(self, interaction: discord.Interaction, country_name: Optional[str] = None):
        await interaction.response.defer()
        tr = await get_translator(interaction.guild_id)
        guild = await self._get_guild(interaction)

        if country_name:
            # the list view below needs no country names, so only this branch fetches them
            active = await warera.countries.get_names()
            # show specific country details
            # find best match from config
            match = None
            for c in active:
                if c.lower() == country_name.strip().lower():
                    match = c
                    break
            if not match:
                # attempt substring match
                for c in active:
                    if country_name.strip().lower() in c.lower():
                        match = c
                        break

            if not match:
                await interaction.followup.send(tr("diplomacy.country_not_found", country=country_name))
                return

            # utils.db is synchronous (SQLite or DynamoDB over the network), so it runs off the event loop
            rec = await asyncio.to_thread(db.get_diplomacy, match) or {}
            has_gov = False
            try:
                has_gov = self._member_has_government(interaction.user)
            except Exception:
                has_gov = False

            embed = discord.Embed(title=tr("diplomacy.details_title", country=match), color=discord.Color.green())
            status = rec.get('status') or tr("common.unknown_title")
            desc = rec.get('description') or tr("common.no_description")
            embed.add_field(name=tr("diplomacy.status"), value=_embed_field_value(status, tr("common.unknown_title")), inline=False)
            embed.add_field(
                name=tr("diplomacy.description"),
                value=_embed_field_value(desc, tr("common.no_description")),
                inline=False,
            )
            if has_gov:
                entries = rec.get('diplomacy') or []
                view = self.DiplomacyDetailsView(match, entries, interaction.user, tr)
                await interaction.followup.send(embed=embed, view=view)
            else:
                await interaction.followup.send(embed=embed)
            return

        # show only countries that have diplomacies created (paginated, 3 per page)
        all_recs = await asyncio.to_thread(db.get_all_diplomacies)
        if not all_recs:
            await interaction.followup.send(tr("diplomacy.none_created"))
            return

        countries = [self._build_country_record(c, rec) for c, rec in all_recs.items()]

        # default sort: alphabetical
        countries.sort(key=lambda x: x['country_name'].lower())

        paginator = self.DiplomacyPaginator(countries, interaction.user, tr, per_page=3)
        await paginator.start(interaction)

    async def _generate_country_choices(self, current: str) -> List[app_commands.Choice[str]]:
        # Provide up-to-date autocomplete using a cached fetch of warera.countries.get_names().
        now = time.time()
        items = self._country_cache.get('items') or []
        fetched = self._country_cache.get('fetched_at') or 0.0

        # If cache expired and no refresh task running, start a background refresh
        if now - fetched > self._country_ttl:
            if not self._country_refresh_task or self._country_refresh_task.done():
                async def _refresh():
                    try:
                        new_items = await warera.countries.get_names()
                        if new_items:
                            self._country_cache['items'] = new_items
                            self._country_cache['fetched_at'] = time.time()
                    except Exception:
                        return

                try:
                    self._country_refresh_task = asyncio.create_task(_refresh())
                except RuntimeError:
                    self._country_refresh_task = None

        lower = (current or '').strip().lower()
        choices: List[app_commands.Choice[str]] = []
        for c in items:
            if not c:
                continue
            if not lower or lower in c.lower():
                choices.append(app_commands.Choice(name=c, value=c))
            if len(choices) >= 25:
                break
        return choices
    

    @app_commands.command(name="update_diplomacy", description="Update diplomacy status/description/entries for a country (government only).")
    @app_commands.describe(country_name="Country name", status="Diplomacy status (optional)", diplomacy="Diplomacy entry to append (optional)", description="Optional description")
    async def update_diplomacy(self, interaction: discord.Interaction, country_name: str, status: Optional[str] = None, diplomacy: Optional[str] = None, description: Optional[str] = None):
        tr = await get_translator(interaction.guild_id)
        # permission check
        if not self._member_has_government(interaction.user):
            await interaction.response.send_message(tr("common.not_authorized"), ephemeral=True)
            return

        # defer because we may do DB work
        await interaction.response.defer()

        # validate provided status (if any)
        status_n = None
        if status is not None:
            status_n = self._normalize_status(status)
            if status_n not in STATUS_OPTIONS:
                await interaction.followup.send(tr("diplomacy.invalid_status", allowed=", ".join(STATUS_OPTIONS)), ephemeral=True)
                return

        # ensure country exists
        active = await warera.countries.get_names()
        match = None
        for c in active:
            if c.lower() == country_name.strip().lower():
                match = c
                break
        if not match:
            await interaction.followup.send(tr("diplomacy.country_not_found", country=country_name), ephemeral=True)
            return

        # If nothing provided to update, inform the user
        if status_n is None and diplomacy is None and description is None:
            await interaction.followup.send(tr("diplomacy.no_updates"), ephemeral=True)
            return

        # Apply updates: append diplomacy entry if provided, update status/description if provided
        entry_date = None
        if diplomacy is not None:
            # create row if missing and then append
            existing = await asyncio.to_thread(db.get_diplomacy, match)
            if not existing:
                await asyncio.to_thread(db.update_diplomacy, match, status=None, description=None)
            entry_date = interaction.created_at.date().isoformat()
            await asyncio.to_thread(db.add_diplomacy_entry, match, diplomacy, entry_date)

        if status_n is not None or description is not None:
            await asyncio.to_thread(db.update_diplomacy, match, status=status_n, description=description)

        parts: list[str] = []
        if status_n is not None:
            parts.append(tr("diplomacy.updated_status", status=status_n))
        if diplomacy is not None:
            parts.append(tr("diplomacy.updated_entry", date=entry_date))
        if description is not None:
            parts.append(tr("diplomacy.updated_description"))

        await interaction.followup.send(tr("diplomacy.updated", country=match, changes=", ".join(parts)))

    @app_commands.command(name="add_diplomacy", description="Create a diplomacy record for a country (government only).")
    @app_commands.describe(country_name="Country name", status="Optional status", description="Optional description")
    async def add_diplomacy(self, interaction: discord.Interaction, country_name: str, status: Optional[str] = None, description: Optional[str] = None):
        tr = await get_translator(interaction.guild_id)
        # permission check
        if not self._member_has_government(interaction.user):
            await interaction.response.send_message(tr("common.not_authorized"), ephemeral=True)
            return

        # defer for DB/network operations
        await interaction.response.defer()

        # validate status if provided
        status_n = None
        if status is not None:
            status_n = self._normalize_status(status)
            if status_n not in STATUS_OPTIONS:
                await interaction.followup.send(tr("diplomacy.invalid_status", allowed=", ".join(STATUS_OPTIONS)), ephemeral=True)
                return

        # ensure country exists
        active = await warera.countries.get_names()
        match = None
        for c in active:
            if c.lower() == country_name.strip().lower():
                match = c
                break
        if not match:
            await interaction.followup.send(tr("diplomacy.country_not_found", country=country_name), ephemeral=True)
            return

        # if a diplomacy already exists for this country, ignore and instruct to use update_diplomacy
        existing = await asyncio.to_thread(db.get_diplomacy, match)
        if existing:
            await interaction.followup.send(tr("diplomacy.already_exists", country=match), ephemeral=True)
            return

        # create new diplomacy record (diplomacy list empty)
        await asyncio.to_thread(db.update_diplomacy, match, status=status_n, description=description)
        await interaction.followup.send(tr("diplomacy.created", country=match))

    @app_commands.command(name="remove_diplomacy", description="Remove an entry from a country's diplomacy list (government only).")
    @app_commands.describe(country_name="Country name", position="1-based position to remove")
    async def remove_diplomacy(self, interaction: discord.Interaction, country_name: str, position: int):
        tr = await get_translator(interaction.guild_id)
        if not self._member_has_government(interaction.user):
            await interaction.response.send_message(tr("common.not_authorized"), ephemeral=True)
            return

        active = await warera.countries.get_names()
        match = None
        for c in active:
            if c.lower() == country_name.strip().lower():
                match = c
                break
        if not match:
            await interaction.response.send_message(tr("diplomacy.country_not_found", country=country_name), ephemeral=True)
            return

        ok = await asyncio.to_thread(db.remove_diplomacy_entry, match, position)
        if not ok:
            await interaction.response.send_message(tr("diplomacy.remove_failed", position=position, country=match), ephemeral=True)
        else:
            await interaction.response.send_message(tr("diplomacy.removed", position=position, country=match))

    @app_commands.command(name="delete_diplomacy", description="Delete the diplomacy record for a country (government only).")
    @app_commands.describe(country_name="Country name")
    async def delete_diplomacy(self, interaction: discord.Interaction, country_name: str):
        tr = await get_translator(interaction.guild_id)
        if not self._member_has_government(interaction.user):
            await interaction.response.send_message(tr("common.not_authorized"), ephemeral=True)
            return
        # defer because fetching country list may take time
        await interaction.response.defer()

        active = await warera.countries.get_names()
        match = None
        for c in active:
            if c.lower() == country_name.strip().lower():
                match = c
                break
        if not match:
            await interaction.followup.send(tr("diplomacy.country_not_found", country=country_name), ephemeral=True)
            return

        ok = await asyncio.to_thread(db.delete_diplomacy, match)
        if not ok:
            await interaction.followup.send(tr("diplomacy.no_record", country=match), ephemeral=True)
        else:
            await interaction.followup.send(tr("diplomacy.deleted", country=match))

    @diplomacy.autocomplete('country_name')
    async def diplomacy_country_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        return await self._generate_country_choices(current)

    @update_diplomacy.autocomplete('country_name')
    async def update_country_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        return await self._generate_country_choices(current)

    @add_diplomacy.autocomplete('country_name')
    async def add_country_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        return await self._generate_country_choices(current)

    @add_diplomacy.autocomplete('status')
    async def add_status_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        lower = (current or '').strip().lower()
        choices: List[app_commands.Choice[str]] = []
        for s in STATUS_OPTIONS:
            if not lower or lower in s.lower():
                choices.append(app_commands.Choice(name=s, value=s))
            if len(choices) >= 25:
                break
        return choices


    @remove_diplomacy.autocomplete('country_name')
    async def remove_country_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        return await self._generate_country_choices(current)

    @update_diplomacy.autocomplete('status')
    async def update_status_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        lower = (current or '').strip().lower()
        choices: List[app_commands.Choice[str]] = []
        for s in STATUS_OPTIONS:
            if not lower or lower in s.lower():
                choices.append(app_commands.Choice(name=s, value=s))
            if len(choices) >= 25:
                break
        return choices

    class DiplomacyDetailsView(discord.ui.View):
        def __init__(self, country_name: str, entries: list, author, tr: Translator, timeout: float = 120.0):
            super().__init__(timeout=timeout)
            self.country_name = country_name
            self.entries = entries
            self.author = author
            self.tr = tr
            self.show_diplomacy.label = tr("diplomacy.show_list_button")

        async def interaction_check(self, interaction: discord.Interaction) -> bool:
            if interaction.user.id == self.author.id:
                return True
            await interaction.response.send_message(
                self.tr("diplomacy.only_author_open"),
                ephemeral=True,
            )
            return False

        @discord.ui.button(
            label="Show Diplomacy Information",
            style=discord.ButtonStyle.primary,
        )
        async def show_diplomacy(
            self,
            interaction: discord.Interaction,
            button: discord.ui.Button,
        ):
            paginator = Diplomacy.DiplomacyListPaginator(
                self.country_name,
                self.entries,
                self.author,
                self.tr,
                per_page=3,
            )
            paginator.message = interaction.message
            await interaction.response.edit_message(
                embed=paginator.embeds[0],
                view=paginator,
            )
            self.stop()

    class DiplomacyListPaginator(discord.ui.View):
        def __init__(
            self,
            country_name: str,
            entries: list,
            author,
            tr: Translator,
            per_page: int = 3,
            timeout: float = 120.0,
        ):
            super().__init__(timeout=timeout)
            self.country_name = country_name
            self.entries = entries
            self.author = author
            self.tr = tr
            self.first_button.label = tr("common.first")
            self.previous_button.label = tr("common.previous")
            self.next_button.label = tr("common.next_plain")
            self.last_button.label = tr("common.last")
            self.per_page = per_page
            self.index = 0
            self.message: discord.Message | None = None
            self.embeds = self._build_embeds()
            self._sync_buttons()

        def _build_embeds(self) -> List[discord.Embed]:
            tr = self.tr
            pages = max(1, math.ceil(len(self.entries) / self.per_page))
            embeds: List[discord.Embed] = []

            for page_index in range(pages):
                start = page_index * self.per_page
                chunk = self.entries[start:start + self.per_page]
                embed = discord.Embed(
                    title=tr("diplomacy.list_title", country=self.country_name),
                    color=discord.Color.green(),
                )
                if chunk:
                    for offset, entry in enumerate(chunk):
                        entry_text, entry_date = _diplomacy_entry_parts(entry, tr)
                        embed.add_field(
                            name=tr("diplomacy.entry_name", number=start + offset + 1, date=entry_date),
                            value=_embed_field_value(entry_text, tr("diplomacy.empty_entry")),
                            inline=False,
                        )
                else:
                    embed.description = tr("diplomacy.empty")
                embed.set_footer(
                    text=tr("diplomacy.list_footer", page=page_index + 1, pages=pages, entries=len(self.entries))
                )
                embeds.append(embed)

            return embeds

        def _sync_buttons(self):
            last_index = len(self.embeds) - 1
            self.first_button.disabled = self.index == 0
            self.previous_button.disabled = self.index == 0
            self.next_button.disabled = self.index == last_index
            self.last_button.disabled = self.index == last_index

        async def interaction_check(self, interaction: discord.Interaction) -> bool:
            if interaction.user.id == self.author.id:
                return True
            await interaction.response.send_message(
                self.tr("diplomacy.only_author_pages"),
                ephemeral=True,
            )
            return False

        async def _show_page(self, interaction: discord.Interaction):
            self._sync_buttons()
            await interaction.response.edit_message(
                embed=self.embeds[self.index],
                view=self,
            )

        async def on_timeout(self):
            for item in self.children:
                item.disabled = True
            if self.message:
                try:
                    await self.message.edit(view=self)
                except Exception:
                    pass

        @discord.ui.button(label="First", style=discord.ButtonStyle.secondary)
        async def first_button(
            self,
            interaction: discord.Interaction,
            button: discord.ui.Button,
        ):
            self.index = 0
            await self._show_page(interaction)

        @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
        async def previous_button(
            self,
            interaction: discord.Interaction,
            button: discord.ui.Button,
        ):
            self.index = max(0, self.index - 1)
            await self._show_page(interaction)

        @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
        async def next_button(
            self,
            interaction: discord.Interaction,
            button: discord.ui.Button,
        ):
            self.index = min(len(self.embeds) - 1, self.index + 1)
            await self._show_page(interaction)

        @discord.ui.button(label="Last", style=discord.ButtonStyle.secondary)
        async def last_button(
            self,
            interaction: discord.Interaction,
            button: discord.ui.Button,
        ):
            self.index = len(self.embeds) - 1
            await self._show_page(interaction)

    class DiplomacyPaginator(discord.ui.View):
        def __init__(self, countries: List[dict], author, tr: Translator, per_page: int = 3, timeout: float = 120.0):
            super().__init__(timeout=timeout)
            self.countries = countries
            self.author = author
            self.tr = tr
            self.toggle_sort.label = tr("diplomacy.sort_button")
            self.per_page = per_page
            self.index = 0
            self.embeds: List[discord.Embed] = []
            self.current_sort = 'alpha'  # or 'status'
            self.build_embeds()

        def build_embeds(self):
            items = list(self.countries)
            if self.current_sort == 'status':
                def key_fn(c):
                    pri = STATUS_PRIORITY.get(c.get('status') or '', 999)
                    return (pri, c.get('country_name').lower())
                items.sort(key=key_fn)
            else:
                items.sort(key=lambda x: x.get('country_name').lower())

            per = self.per_page
            pages = max(1, math.ceil(len(items) / per))
            embeds: List[discord.Embed] = []
            tr = self.tr
            for p in range(pages):
                chunk = items[p*per:(p+1)*per]
                embed = discord.Embed(title=tr("diplomacy.list_all_title"), color=discord.Color.blue())
                for c in chunk:
                    name = c.get('country_name')
                    status = c.get('status') or tr("common.unknown_title")
                    desc = c.get('description') or ''
                    short = desc if len(desc) < 200 else desc[:197] + '...'
                    embed.add_field(name=f"{name} — {status}", value=short or tr("diplomacy.no_description_short"), inline=False)
                embed.set_footer(text=tr("diplomacy.sorted_footer", page=p + 1, pages=pages, sort=tr(f"diplomacy.sort_{self.current_sort}")))
                embeds.append(embed)
            self.embeds = embeds

        async def start(self, interaction: discord.Interaction):
            try:
                self.message = await interaction.followup.send(embed=self.embeds[self.index], view=self)
            except Exception:
                channel = getattr(interaction, 'channel', None)
                if channel:
                    self.message = await channel.send(embed=self.embeds[self.index], view=self)
                else:
                    raise
            return self.message

        async def interaction_check(self, interaction: discord.Interaction) -> bool:
            return True

        @discord.ui.button(emoji="◀️", style=discord.ButtonStyle.secondary)
        async def prev(self, interaction: discord.Interaction, button: discord.ui.Button):
            self.index = (self.index - 1) % len(self.embeds)
            await interaction.response.edit_message(embed=self.embeds[self.index], view=self)

        @discord.ui.button(emoji="▶️", style=discord.ButtonStyle.secondary)
        async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
            self.index = (self.index + 1) % len(self.embeds)
            await interaction.response.edit_message(embed=self.embeds[self.index], view=self)

        @discord.ui.button(emoji="🔀", label="Sort by status", style=discord.ButtonStyle.primary)
        async def toggle_sort(self, interaction: discord.Interaction, button: discord.ui.Button):
            self.current_sort = 'status' if self.current_sort == 'alpha' else 'alpha'
            self.build_embeds()
            self.index = 0
            await interaction.response.edit_message(embed=self.embeds[self.index], view=self)

        @discord.ui.button(emoji="⏹️", style=discord.ButtonStyle.danger)
        async def stop(self, interaction: discord.Interaction, button: discord.ui.Button):
            try:
                self.stop()
            except Exception:
                pass
            await interaction.response.edit_message(view=None)


async def setup(bot: commands.Bot):
    await bot.add_cog(Diplomacy(bot))
