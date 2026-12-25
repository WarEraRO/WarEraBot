import asyncio
import discord
from discord.ext import commands
from config import config
from utils.api import warera
from utils import db
from datetime import datetime, timezone
from utils.i18n import CommandTranslator, get_translator
from utils.events import EVENT_EXTENSIONS, event_name

intents = discord.Intents.default()
intents.members = True
intents.message_content = True

class WarEraBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix='!', intents=intents)
        self._startup_embed_sent = False
        self._shutdown_embed_sent = False

    async def send_lifecycle_embed(self, key: str, color: discord.Color):
        """Post the lifecycle.<key>.title / .description embed in the guild's language."""
        guild = self.get_guild(config["guild"])
        channel = guild.get_channel(config["channels"]["reports"]) if guild else None
        if channel is None:
            return

        tr = await get_translator(guild)
        embed = discord.Embed(
            title=tr(f"lifecycle.{key}.title"),
            description=tr(f"lifecycle.{key}.description"),
            color=color,
            timestamp=datetime.now(timezone.utc),
        )
        if self.user:
            embed.set_footer(text=str(self.user))
        try:
            await channel.send(embed=embed)
        except discord.DiscordException:
            pass

    async def close(self):
        if not self._shutdown_embed_sent and not self.is_closed():
            self._shutdown_embed_sent = True
            await self.send_lifecycle_embed("stopped", discord.Color.red())
        try:
            await super().close()
        finally:
            await warera.close()

    async def setup_hook(self):
        """Create the database schema, load every task and command cog and the event cogs not turned off with /toggle_event, then sync the slash commands (with Romanian translations)."""
        # create the tables up front: the startup embed reads guild_settings even when
        # no cog that calls init_db() is loaded
        try:
            await asyncio.to_thread(db.init_db)
        except Exception as e:
            print(f"Database init failed: {e}")

        # await self.load_extension("cogs.tasks.military_unit_roles")
        # await self.load_extension("cogs.tasks.commander_roles")
        # await self.load_extension("cogs.tasks.skill_roles")
        # await self.load_extension("cogs.tasks.fight_ready")
        # await self.load_extension("cogs.tasks.takeover_countries")
        # await self.load_extension("cogs.tasks.bounty_monitor")
        # await self.load_extension("cogs.tasks.unidentified_members")
        # await self.load_extension("cogs.tasks.banned_monitor")
        # await self.load_extension("cogs.tasks.buff_monitor")
        # await self.load_extension("cogs.tasks.mercenary_contracts")
        # await self.load_extension("cogs.tasks.article_mention")
        # await self.load_extension("cogs.tasks.reddit_monitor")
        # await self.load_extension("cogs.tasks.monitor_nap")
        # await self.load_extension("cogs.tasks.battle-order_monitor")
        # await self.load_extension("cogs.tasks.military_unit_contract_monitor")
        # await self.load_extension("cogs.tasks.loot_alerts")
        # await self.load_extension("cogs.tasks.loot_deals")
        # await self.load_extension("cogs.tasks.bounty_alerts")
        # await self.load_extension("cogs.tasks.military_unit_weekly_report")
        # await self.load_extension("cogs.tasks.military_unit_daily_report")
        # await self.load_extension("cogs.tasks.contests")
        # await self.load_extension("cogs.tasks.gov_rankings")
        # await self.load_extension("cogs.tasks.mu_challenge")
        # await self.load_extension("cogs.tasks.party_roles")
        # await self.load_extension("cogs.tasks.war_priority")
        # await self.load_extension("cogs.tasks.mu_help_request")
        # await self.load_extension("cogs.tasks.welcome_gifts")
        # await self.load_extension("cogs.tasks.contract_requests")
        # await self.load_extension("cogs.tasks.mu_transfers")
        # await self.load_extension("cogs.tasks.pill_summary_notice")

        # await self.load_extension("cogs.commands.fight_status")
        # await self.load_extension("cogs.commands.diplomacy")
        # await self.load_extension("cogs.commands.naps")
        # await self.load_extension("cogs.commands.mu_stray")
        # await self.load_extension("cogs.commands.pills")
        # await self.load_extension("cogs.commands.mu_pill_plan")
        # await self.load_extension("cogs.commands.fight_wealth")
        # await self.load_extension("cogs.commands.progression")
        # await self.load_extension("cogs.commands.economy")
        # await self.load_extension("cogs.commands.mu_order_alignment")
        # await self.load_extension("cogs.commands.player_alignment")
        # await self.load_extension("cogs.commands.mu_positions")
        # await self.load_extension("cogs.commands.mu_readiness")
        await self.load_extension("cogs.commands.battle_loot")
        # await self.load_extension("cogs.commands.loot_targets")
        # await self.load_extension("cogs.commands.subscriptions")
        # await self.load_extension("cogs.commands.inactive_players")
        # await self.load_extension("cogs.commands.promotions")
        # await self.load_extension("cogs.commands.country_strays")
        # await self.load_extension("cogs.commands.discordless")
        # await self.load_extension("cogs.commands.help")
        # await self.load_extension("cogs.commands.top_user_weekly_damages")
        # await self.load_extension("cogs.commands.top_user_weekly_donations")
        # await self.load_extension("cogs.commands.get_region_upgrade_cost")
        # await self.load_extension("cogs.commands.run-job")
        # await self.load_extension("cogs.commands.language")
        # await self.load_extension("cogs.commands.server_ids")
        # await self.load_extension("cogs.commands.channel_history")
        # await self.load_extension("cogs.commands.damage")
        # await self.load_extension("cogs.commands.contests")
        # await self.load_extension("cogs.commands.mu_challenge")
        # await self.load_extension("cogs.commands.battle_spend")
        # await self.load_extension("cogs.commands.pill_dismantles")
        # await self.load_extension("cogs.commands.pill_summary")

        # await self.load_extension("cogs.commands.toggle_event")

        # events a developer turned off with /toggle_event stay off after a restart
        try:
            disabled_events = set(await asyncio.to_thread(db.get_disabled_events, config["guild"]))
        except Exception as e:
            print(f"Could not read the disabled events, loading them all: {e}")
            disabled_events = set()
        for extension in EVENT_EXTENSIONS:
            if event_name(extension) in disabled_events:
                print(f"Event {event_name(extension)} is turned off; not loaded")
                continue
            await self.load_extension(extension)

        guild = discord.Object(id=config["guild"])

        # localized slash-command descriptions for Romanian Discord clients
        await self.tree.set_translator(CommandTranslator())
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        await self.tree.sync()

bot = WarEraBot()

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")
    if not bot._startup_embed_sent:
        bot._startup_embed_sent = True
        await bot.send_lifecycle_embed("started", discord.Color.green())

token = config["token"]
if not token:
    raise RuntimeError("Missing DISCORD_TOKEN environment variable.")

api_key = config["api"]
if not api_key:
    raise RuntimeError("Missing WARERA_API_KEY environment variable.")

bot.run(token)
