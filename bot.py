"""Community Timekeeper — opt-in, click-to-register Discord timezone directory."""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

from timekeeper import (
    ROOT, REGIONS, REGION_BY_ID, ZONES, Store, Panel,
    build_pages, clock_text, local_time,
)

LOG = logging.getLogger("timekeeper")
NO_PINGS = discord.AllowedMentions.none()
COLOUR = discord.Colour.from_rgb(58, 116, 175)


class ZoneSelect(discord.ui.Select):
    """The second dropdown only appears privately after choosing a region."""

    def __init__(self, bot: Timekeeper, region_id: str, member_id: int,
                 guild_id: int, panel_id: int):
        self.bot = bot
        self.member_id = member_id
        self.guild_id = guild_id
        self.panel_id = panel_id
        self.region = REGION_BY_ID[region_id]
        super().__init__(
            placeholder="Choose your time zone…",
            min_values=1, max_values=1,
            options=[
                discord.SelectOption(
                    label=z["label"], value=z["id"], description=z["description"]
                )
                for z in self.region["zones"]
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        zone = self.values[0]
        panel = self.bot.store.get_panel(self.guild_id)
        if (
            interaction.user.id != self.member_id
            or interaction.guild_id != self.guild_id
            or not panel or not panel.message_ids
            or panel.message_ids[0] != self.panel_id
        ):
            await interaction.response.send_message(
                "This selection is no longer valid. Please use the latest directory.",
                ephemeral=True,
            )
            return
        if zone not in {z["id"] for z in self.region["zones"]}:
            await interaction.response.send_message("Invalid time zone.", ephemeral=True)
            return
        self.bot.store.save(self.guild_id, interaction.user.id, zone)
        now = local_time(zone, datetime.now(timezone.utc))
        await interaction.response.edit_message(
            content=(
                f"✅ Saved **{ZONES[zone]['label']}**. Your current local time: "
                f"{clock_text(now)}.\n"
                "Your selection appears in the public directory. "
                "Use its region menu again to change it, or click Remove my time zone."
            ),
            view=None,
            allowed_mentions=NO_PINGS,
        )
        if self.view:
            self.view.stop()
        await self.bot.refresh_safely()


class DirectoryView(discord.ui.View):
    """Persistent components, restored when the bot restarts."""

    def __init__(self, bot: Timekeeper):
        super().__init__(timeout=None)
        self.bot = bot
        self.add_item(RegionSelect(bot))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        panel = self.bot.store.get_panel(self.bot.guild_id)
        if (
            interaction.guild_id == self.bot.guild_id
            and interaction.message is not None
            and panel and panel.message_ids
            and interaction.message.id == panel.message_ids[0]
        ):
            return True
        await interaction.response.send_message(
            "This directory is outdated. Please use the latest one.",
            ephemeral=True,
        )
        return False

    @discord.ui.button(
        label="Remove my time zone", emoji="🗑️", style=discord.ButtonStyle.secondary,
        custom_id="timekeeper:remove:v1", row=1,
    )
    async def remove(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        removed = self.bot.store.remove(self.bot.guild_id, interaction.user.id)
        await interaction.response.send_message(
            "✅ Removed your time zone from the directory." if removed
            else "You haven't registered a time zone yet.",
            ephemeral=True,
        )
        if removed:
            await self.bot.refresh_safely()

    async def on_error(self, interaction: discord.Interaction,
                       error: Exception, item: discord.ui.Item) -> None:
        LOG.error("Directory interaction failed", exc_info=error)
        if not interaction.response.is_done():
            await interaction.response.send_message(
                "Something went wrong. Please try again or ask a moderator.",
                ephemeral=True,
            )


class RegionSelect(discord.ui.Select):
    def __init__(self, bot: Timekeeper):
        self.bot = bot
        super().__init__(
            placeholder="🌍 Set / change my time zone – choose a region",
            min_values=1, max_values=1,
            custom_id="timekeeper:region:v1", row=0,
            options=[
                discord.SelectOption(
                    label=r["label"], value=r["id"], description=r["description"]
                ) for r in REGIONS
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        region_id = self.values[0]
        if region_id not in REGION_BY_ID or interaction.message is None:
            await interaction.response.send_message("Invalid region.", ephemeral=True)
            return
        view = discord.ui.View(timeout=180)
        view.add_item(ZoneSelect(
            self.bot, region_id, interaction.user.id,
            self.bot.guild_id, interaction.message.id
        ))
        await interaction.response.send_message(
            f"**{REGION_BY_ID[region_id]['label']}**\n"
            "Choose the location that follows your local clock. "
            "Only you can see this menu. Your time zone will be visible to members "
            "who can access the directory after you select it.",
            ephemeral=True,
            view=view,
        )


def make_embeds(store: Store, guild_id: int) -> list[discord.Embed]:
    now = datetime.now(timezone.utc)
    selections = store.selections(guild_id)
    pages = build_pages(selections, now)
    embeds = []
    for index, page in enumerate(pages):
        title = "🌍 Community Time Zone Directory"
        if len(pages) > 1:
            title += f" • {index+1}/{len(pages)}"
        if index == 0:
            page = (
                "**Select your region and then your local time zone.**\n"
                "Change or remove your own selection anytime. "
                "This directory is opt-in and visible to everyone in this channel.\n\n"
                + page
            )
        embed = discord.Embed(title=title, description=page, colour=COLOUR, timestamp=now)
        embed.set_footer(text=(
            f"{len(selections)} registered · Refreshes every minute · "
            "☀️ 6 AM–6 PM / 🌙 night (local clock, not online status)"
        ))
        embeds.append(embed)
    return embeds


class Timekeeper(discord.Client):
    def __init__(self, guild_id: int, store: Store):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.members = True
        super().__init__(intents=intents, allowed_mentions=NO_PINGS)
        self.guild_id = guild_id
        self.store = store
        self.tree = app_commands.CommandTree(self)
        self.panel_lock = asyncio.Lock()
        self.panel_view: DirectoryView | None = None
        self.tree.add_command(
            app_commands.Command(
                name="setup", description="Create or refresh the time zone directory here.",
                callback=self.setup_directory,
            ),
            guild=discord.Object(id=guild_id),
        )

    async def setup_hook(self) -> None:
        self.panel_view = DirectoryView(self)
        self.add_view(self.panel_view)
        commands = await self.tree.sync(guild=discord.Object(id=self.guild_id))
        LOG.info("Synced %d server command(s).", len(commands))
        self.refresh_loop.start()
        self.reconcile_loop.start()

    async def on_ready(self) -> None:
        LOG.info("Online as %s. Server ID: %s", self.user, self.guild_id)
        if self.get_guild(self.guild_id) is None:
            LOG.warning("Configured server not found. Check DISCORD_GUILD_ID and bot invite.")
        elif not self.store.get_panel(self.guild_id):
            LOG.info("Run /setup once in your chosen Discord text channel.")

    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def setup_directory(self, interaction: discord.Interaction) -> None:
        if (
            interaction.guild_id != self.guild_id
            or not isinstance(interaction.user, discord.Member)
            or not interaction.user.guild_permissions.manage_guild
        ):
            await interaction.response.send_message(
                "You need the Manage Server permission to run /setup.", ephemeral=True
            )
            return
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                "Run /setup inside a normal server text channel (not a thread or DM).",
                ephemeral=True,
            )
            return
        me = interaction.guild.me if interaction.guild else None
        if me is None:
            await interaction.response.send_message("Bot member not ready; try again.", ephemeral=True)
            return
        permissions = channel.permissions_for(me)
        missing = [
            name for attr, name in (
                ("view_channel", "View Channel"), ("send_messages", "Send Messages"),
                ("embed_links", "Embed Links"), ("read_message_history", "Read Message History"),
            ) if not getattr(permissions, attr)
        ]
        if missing:
            await interaction.response.send_message(
                "Please give the bot these channel permissions: " + ", ".join(missing),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with self.panel_lock:
                previous = self.store.get_panel(self.guild_id)
                if previous and previous.channel_id != channel.id:
                    old = self.get_channel(previous.channel_id)
                    if isinstance(old, discord.TextChannel):
                        for message_id in previous.message_ids:
                            try:
                                await old.get_partial_message(message_id).delete()
                            except discord.NotFound:
                                pass
                            except discord.HTTPException:
                                LOG.warning("Could not delete old directory message %s; remove manually.",
                                            message_id)
                    self.store.save_panel(self.guild_id, channel.id, [])
                elif previous is None:
                    self.store.save_panel(self.guild_id, channel.id, [])
                await self.refresh_locked()
            await interaction.followup.send(
                f"✅ Directory ready in {channel.mention}. "
                "Members can select their time zones using the menus. "
                "You can optionally pin the first directory message.",
                ephemeral=True, allowed_mentions=NO_PINGS,
            )
        except Exception:
            LOG.exception("Directory setup failed")
            await interaction.followup.send(
                "Setup couldn't finish. Check the bot's channel permissions and terminal log, "
                "then run /setup again.", ephemeral=True,
            )

    async def refresh_locked(self) -> None:
        """Caller holds panel_lock. Edit saved messages; add/delete pages only as needed."""
        panel = self.store.get_panel(self.guild_id)
        if panel is None:
            return
        guild = self.get_guild(self.guild_id)
        if guild is None or guild.unavailable:
            return
        channel = guild.get_channel(panel.channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise RuntimeError("Directory channel not found. Run /setup in a new text channel.")
        embeds = make_embeds(self.store, self.guild_id)
        ids = list(panel.message_ids)
        try:
            for i in range(min(len(ids), len(embeds))):
                await channel.get_partial_message(ids[i]).edit(
                    embed=embeds[i],
                    view=self.panel_view if i == 0 else None,
                    allowed_mentions=NO_PINGS,
                )
        except discord.NotFound:
            # A moderator may have deleted a page. Rebuild in the correct order.
            for mid in ids[:]:
                try:
                    await channel.get_partial_message(mid).delete()
                except discord.NotFound:
                    pass
                ids.remove(mid)
                self.store.save_panel(self.guild_id, channel.id, ids)
        for i in range(len(ids), len(embeds)):
            message = await channel.send(
                embed=embeds[i], view=self.panel_view if i == 0 else None,
                allowed_mentions=NO_PINGS,
            )
            ids.append(message.id)
            self.store.save_panel(self.guild_id, channel.id, ids)
        while len(ids) > len(embeds):
            mid = ids[-1]
            try:
                await channel.get_partial_message(mid).delete()
            except discord.NotFound:
                pass
            ids.pop()
            self.store.save_panel(self.guild_id, channel.id, ids)

    async def refresh_safely(self) -> None:
        try:
            async with self.panel_lock:
                await self.refresh_locked()
        except Exception:
            LOG.exception("Could not refresh directory; will retry at next scheduled update.")

    @tasks.loop(seconds=60)
    async def refresh_loop(self) -> None:
        await self.refresh_safely()

    @refresh_loop.before_loop
    async def before_refresh(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(minutes=15)
    async def reconcile_loop(self) -> None:
        """Catch departures missed while offline; only remove after a complete member fetch."""
        try:
            guild = self.get_guild(self.guild_id)
            if not guild or guild.unavailable:
                return
            snapshot = self.store.selections(self.guild_id)
            if not snapshot:
                return
            present = {member.id async for member in guild.fetch_members(limit=None)}
            removed = 0
            for selection in snapshot:
                if selection.user_id not in present:
                    # Revision check protects a selection changed while fetching.
                    removed += self.store.remove(
                        self.guild_id, selection.user_id, selection.revision
                    )
            if removed:
                LOG.info("Removed %s departed member selection(s) during reconciliation.", removed)
                await self.refresh_safely()
        except Exception:
            # Never purge an incomplete member list or retry aggressively.
            LOG.exception("Membership check failed; stored selections are kept until the next check.")

    @reconcile_loop.before_loop
    async def before_reconcile(self) -> None:
        await self.wait_until_ready()

    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        if payload.guild_id == self.guild_id:
            if self.store.remove(self.guild_id, payload.user.id):
                LOG.info("Removed the time zone of a departed member.")
                await self.refresh_safely()

    async def close(self) -> None:
        self.refresh_loop.cancel()
        self.reconcile_loop.cancel()
        await super().close()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
    )
    load_dotenv(ROOT / ".env")
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    guild = os.environ.get("DISCORD_GUILD_ID", "").strip()
    if not token or token == "PASTE_YOUR_BOT_TOKEN_HERE":
        raise SystemExit("Missing token. Edit .env privately and replace DISCORD_TOKEN.")
    if not guild.isdecimal() or not 15 <= len(guild) <= 20:
        raise SystemExit("Invalid server ID. Enable Developer Mode, copy Server ID into .env.")
    location = Path(os.environ.get("DATA_DIR") or (ROOT / "data")).expanduser()
    if not location.is_absolute():
        location = ROOT / location
    store = Store(location / "members.db")
    client = Timekeeper(int(guild), store)
    try:
        client.run(token, log_handler=None)
    except discord.LoginFailure:
        raise SystemExit("Discord rejected the token. Reset it in the Developer Portal, update .env.")
    except discord.PrivilegedIntentsRequired:
        raise SystemExit("Enable SERVER MEMBERS INTENT on the Bot tab of the Developer Portal.")
    except discord.Forbidden:
        raise SystemExit("Discord denied access. Check guild ID, bot invite and applications.commands scope.")
    finally:
        store.close()


if __name__ == "__main__":
    main()
