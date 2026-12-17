import asyncio
from typing import Dict, Optional, cast

import discord
from red_commons.logging import getLogger
from redbot.core import Config, commands
from redbot.core.utils.chat_formatting import humanize_list
from redbot.core.utils.views import ConfirmView

from .api import Client, HueAuthError, Light
from .components import EditButton, LightLayout

log = getLogger("red.trusty-cogs.hue")


class HueLightConverter(discord.app_commands.Transformer):
    async def convert(self, ctx: commands.Context, argument: str) -> Optional[Light]:
        cog: Hue = ctx.bot.get_cog("Hue")
        if not await cog.check_bridges(ctx, True):
            return
        primary = await cog.config.user(ctx.author).primary_bridge()
        bridges = sorted(list(cog.bridges.values()), key=lambda x: x.ip == primary)
        for bridge in bridges:
            for light in bridge.lights:
                if argument.lower() == light.name.lower():
                    return light
        raise commands.BadArgument(f"No light named `{argument}` could be found.")

    async def transform(self, interaction: discord.Interaction, argument: str) -> Optional[Light]:
        ctx = await interaction.client.get_context(interaction)
        return await self.convert(ctx, argument)

    async def autocomplete(self, interaction: discord.Interaction, current: str):
        ret = []
        cog: Hue = cast(Hue, interaction.client.get_cog("Hue"))
        primary = await cog.config.user(interaction.user).primary_bridge()
        bridges = sorted(list(cog.bridges.values()), key=lambda x: x.ip == primary)
        for bridge in bridges:
            for light in bridge.lights:
                if current.lower() in light.name.lower():
                    ret.append(discord.app_commands.Choice(name=light.name, value=light.name))
        return ret[:25]


class HueBridgeConverter(discord.app_commands.Transformer):
    async def convert(self, ctx: commands.Context, argument: str) -> Optional[Client]:
        cog: Hue = ctx.bot.get_cog("Hue")
        if not await cog.check_bridges(ctx, True):
            return
        primary = await cog.config.user(ctx.author).primary_bridge()
        bridges = sorted(list(cog.bridges.values()), key=lambda x: x.ip == primary)
        for bridge in bridges:
            if argument.lower() == bridge.bridge_name.lower() or argument == bridge.ip:
                return bridge
        raise commands.BadArgument(f"No light named `{argument}` could be found.")

    async def transform(self, interaction: discord.Interaction, argument: str) -> Optional[Client]:
        ctx = await interaction.client.get_context(interaction)
        return await self.convert(ctx, argument)

    async def autocomplete(self, interaction: discord.Interaction, current: str):
        ret = []
        cog: Hue = cast(Hue, interaction.client.get_cog("Hue"))
        primary = await cog.config.user(interaction.user).primary_bridge()
        bridges = sorted(list(cog.bridges.values()), key=lambda x: x.ip == primary)
        for bridge in bridges:
            if current.lower() in bridge.bridge_name.lower() or current in bridge.ip:
                ret.append(
                    discord.app_commands.Choice(
                        name=f"{bridge.bridge_name} ({bridge.ip})", value=bridge.ip
                    )
                )
        return ret[:25]


class Hue(commands.Cog):
    """
    Control philips hue light on the same network as the bot
    """

    __author__ = ["TrustyJAID"]
    __version__ = "1.4.0"

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, 1384534876565)
        self.config.register_global(
            ip=None, external=False, username=None, clientkey=None, bridges={}, version="0.0.0"
        )
        self.config.register_user(primary_bridge=None, access=False)
        self.bridges: Dict[str, Client] = {}

    def format_help_for_context(self, ctx: commands.Context) -> str:
        """
        Thanks Sinbad!
        """
        pre_processed = super().format_help_for_context(ctx)
        return f"{pre_processed}\n\nCog Version: {self.__version__}"

    async def red_delete_data_for_user(self, **kwargs):
        """
        Nothing to delete
        """
        return

    async def cog_load(self):
        if await self.config.version() < "1.4.0":
            await self.migrate_version_0_1()
        if await self.config.bridges():
            await self.set_bridge()
        asyncio.create_task(self.add_cog_to_dev_env())

    async def migrate_version_0_1(self):
        data = await self.config.all()
        async with self.config.bridges() as bridges:
            if data["ip"] is not None:
                bridges[data["ip"]] = {
                    "ip": data["ip"],
                    "username": data["username"],
                    "clientkey": data["clientkey"],
                }
        await self.config.ip.clear()
        await self.config.username.clear()
        await self.config.clientkey.clear()
        await self.config.version.set("1.4.0")

    async def add_cog_to_dev_env(self):
        await self.bot.wait_until_red_ready()
        try:
            self.bot.add_dev_env_value("hue", lambda x: self)
        except Exception:
            log.exception("Error adding hue to bot dev env")

    async def cog_unload(self):
        if self.bridges:
            for bridge in self.bridges.values():
                await bridge.close()
        try:
            self.bot.remove_dev_env_value("hue")
        except Exception:
            log.exception("Error removing hue from bot dev env")

    async def set_bridge(self):
        bridges = await self.config.bridges()
        for ip, bridge_info in bridges.items():
            bridge = Client(
                ip=bridge_info["ip"],
                username=bridge_info["username"],
                clientkey=bridge_info["clientkey"],
            )
            await bridge.get_lights()
            self.bridges[ip] = bridge

    @commands.hybrid_group(name="hue", allowed_installs=discord.AppInstallationType.user)
    async def _hue(self, ctx: commands.Context) -> None:
        """Commands for interacting with Hue lights"""

    @_hue.group(name="set")
    @commands.is_owner()
    async def hue_set(self, ctx: commands.Context) -> None:
        """Commands for setting hue settings"""

    async def check_bridges(self, ctx: commands.Context, silent: bool = False) -> bool:
        if len(self.bridges.values()) < 1:
            if silent:
                command = f"{ctx.clean_prefix}{self.hue_connect.qualified_name}"
                await ctx.send(f"No bridges have been setup. Use `{command}` to set one up.")
            return False
        return True

    async def granted_access(self, ctx: commands.Context) -> bool:
        if await ctx.bot.is_owner(ctx.author):
            return True
        if not await self.config.user(ctx.author).access():
            await ctx.send("You are not authorized to use this.", ephemeral=True)
            return False
        return True

    @_hue.command(name="test")
    async def hue_test(self, ctx: commands.Context, show_errors: bool = False) -> None:
        """Testing"""
        if not await self.granted_access(ctx):
            return
        if not await self.check_bridges(ctx):
            return
        primary = await self.config.user(ctx.author).primary_bridge()
        errors = ""
        if primary:
            bridge = self.bridges[primary]
            for light in bridge.lights:
                resp = await light.alert()
                for error in resp.get("errors", []):
                    desc = error["description"]
                    errors += f"{light.name} encountered an error: {desc}.\n"
        else:
            for bridge in self.bridges.values():
                for light in bridge.lights:
                    resp = await light.alert()
                    for error in resp.get("errors", []):
                        desc = error["description"]
                        errors += f"{light.name} encountered an error: {desc}.\n"
        if show_errors:
            await ctx.send(errors)
        else:
            await ctx.tick(message="All lights have been alerted.")

    @_hue.command(name="list")
    async def hue_list(
        self,
        ctx: commands.Context,
        bridge: discord.app_commands.Transform[Optional[Client], HueBridgeConverter] = None,
    ):
        """
        List hue lights
        """
        if not await self.granted_access(ctx):
            return
        if not await self.check_bridges(ctx):
            return
        layout = LightLayout()
        primary = await self.config.user(ctx.author).primary_bridge()
        if bridge is None and primary and primary in self.bridges:
            all_lights = sorted(
                [light for light in self.bridges[primary].lights], key=lambda x: x.name
            )
        elif bridge is not None:
            all_lights = sorted([light for light in bridge.lights], key=lambda x: x.name)
        else:
            all_lights = sorted(
                [light for b in self.bridges.values() for light in b.lights], key=lambda x: x.name
            )
        for light in all_lights:
            valid_colour = light.colour.valid_rgb

            red, green, blue = valid_colour.clamped
            colour = discord.Colour.from_rgb(red, green, blue)
            container = discord.ui.Container(accent_colour=colour)
            text = str(light)
            if not valid_colour.valid:
                text += "-# - Colour not representable in RGB."
            td = discord.ui.TextDisplay(text)
            section = discord.ui.Section(td, accessory=EditButton(light, td))
            container.add_item(section)
            layout.add_item(container)
        layout.message = await ctx.send(view=layout)

    @_hue.before_invoke
    async def before_hue_commands(self, ctx: commands.Context):
        for bridge in self.bridges.values():
            if not bridge.lights and bridge.authed:
                await bridge.get_lights()

    @hue_set.command(name="connect", with_app_command=False)
    @commands.is_owner()
    async def hue_connect(self, ctx: commands.Context, ip: str) -> None:
        """Setup command if bridge cannot connect"""
        if ip in self.bridges:
            msg = f"A bridge with IP `{ip}` is already saved. Do you want to remove it?"
            view = ConfirmView(ctx.author)
            view.message = await ctx.send(msg, view=view)
            await view.wait()
            if view.result:
                async with self.config.bridges() as bridges:
                    del bridges[ip]
                bridge = self.bridges[ip]
                await bridge.close()
                del self.bridges[ip]
                await ctx.send(f"I have removed the bridge at `{ip}`.")
            else:
                await ctx.send("I will not remove any bridges saved.")

        try:
            bridge = Client(ip)
            resp = await bridge.auth()
            async with self.config.bridges() as bridges:
                bridges[ip] = {
                    "ip": ip,
                    "username": resp["success"]["username"],
                    "clientkey": resp["success"]["clientkey"],
                }
            self.bridges[ip] = bridge
            await bridge.get_lights()
        except HueAuthError as e:
            await ctx.send(e.description)
        else:
            await ctx.send(f"Connected to {ip}.")

    @hue_set.command(name="grant")
    @commands.is_owner()
    async def grant_access(self, ctx: commands.Context, user: discord.User):
        """
        Provide access to the setup bridges selectively.
        """
        cur = await self.config.user(user).access()
        await self.config.user(user).access.set(not cur)
        if cur:
            await ctx.send(f"I have revoked access to hue from {user.mention}.")
        else:
            await ctx.send(f"I have granted access to hue for {user.mention}.")

    @hue_set.command(name="primary")
    async def set_primary_bridge(self, ctx: commands.Context, ip: Optional[str] = None):
        """
        Set your primary bridge to use for simple access.

        This is only useful if you have multiple bridges you want to access through the cog.

        - `<ip>` The IP of the bridge you want to set as your primary bridge.
        """
        if ip is None:
            await self.config.user(ctx.author).primary_bridge.clear()
            await ctx.send("I have cleared your primary bridge.")
            return
        if ip in self.bridges:
            await self.config.user(ctx.author).primary_bridge.set(ip)
            await ctx.send(f"I have set your primary bridge to `{ip}`.")
        else:
            await ctx.send("I do not have that bridge saved.")

    @_hue.command(name="brightness")
    async def brightness_set(
        self,
        ctx: commands.Context,
        brightness: int = 254,
        *,
        light: discord.app_commands.Transform[Optional[Light], HueLightConverter] = None,
    ) -> None:
        """
        Sets the brightness for lights

        `brightness` the level of brightness to set
        `name` the name of the light to adjust
        """
        if not await self.granted_access(ctx):
            return
        if not await self.check_bridges(ctx):
            return
        light_changed = []
        if light is None:
            primary = await self.config.user(ctx.author).primary_bridge()
            if primary and primary in self.bridges:
                all_lights = [light for light in self.bridges[primary].lights]
            else:
                all_lights = [light for b in self.bridges.values() for light in b.lights]
            for light in all_lights:
                resp = await light.edit_brightness(brightness)
                if resp.get("errors", []):
                    continue
                light_changed.append(light.name)
        else:
            resp = await light.edit_brightness(brightness)
            if not resp.get("errors", []):
                light_changed.append(light.name)
        if light_changed:
            msg = f"I have set the brightness to {brightness} for the following lights: {humanize_list(light_changed)}"
            if ctx.interaction:
                await ctx.send(msg, ephemeral=True)
            else:
                await ctx.tick(message=msg)
        else:
            await ctx.send(
                "I could not find a light to change or it could not be reached.", ephemeral=True
            )

    @_hue.command(name="temp", aliases=["ct", "colourtemp", "colortemp", "temperature"])
    async def colourtemp_set(
        self,
        ctx: commands.Context,
        ct: int = 500,
        *,
        light: discord.app_commands.Transform[Optional[Light], HueLightConverter] = None,
    ) -> None:
        """
        Sets the colour temperature for lights

        `ct` must be a number the colour temperature to set
        `name` the name of the light to adjust
        """
        if not await self.granted_access(ctx):
            return
        if not await self.check_bridges(ctx):
            return
        light_changed = []
        if light is None:
            primary = await self.config.user(ctx.author).primary_bridge()
            if primary and primary in self.bridges:
                all_lights = [light for light in self.bridges[primary].lights]
            else:
                all_lights = [light for b in self.bridges.values() for light in b.lights]
            for light in all_lights:
                resp = await light.edit_temperature(ct)
                if resp.get("errors", []):
                    continue
                light_changed.append(light.name)
        else:
            resp = await light.edit_temperature(ct)
            if not resp.get("errors", []):
                light_changed.append(light.name)
        if light_changed:
            await ctx.tick(
                message=f"I have set the temperature to {ct} for the following lights: {humanize_list(light_changed)}"
            )
        else:
            await ctx.send("I could not find a light to change or it could not be reached.")

    @_hue.group(name="colour", aliases=["color", "c"])
    async def _colour(self, ctx: commands.Context) -> None:
        """Sets the colour for lights"""
        if not await self.check_bridges(ctx):
            return

    @_colour.command(name="random")
    async def hue_random_colour(
        self,
        ctx: commands.Context,
        *,
        light: discord.app_commands.Transform[Optional[Light], HueLightConverter] = None,
    ) -> None:
        """
        Sets the light to a random colour

        `name` the name of the light to adjust
        """
        if not await self.granted_access(ctx):
            return
        if not await self.check_bridges(ctx):
            return
        light_changed = []
        if light is None:
            primary = await self.config.user(ctx.author).primary_bridge()
            if primary and primary in self.bridges:
                all_lights = [light for light in self.bridges[primary].lights]
            else:
                all_lights = [light for b in self.bridges.values() for light in b.lights]
            for light in all_lights:
                light.set_random_colour()
                resp = await light.edit()
                if resp.get("errors", []):
                    continue
                light_changed.append(light.name)
        else:
            light.set_random_colour()
            resp = await light.edit()
            if not resp.get("errors", []):
                light_changed.append(light.name)
        if light_changed:
            await ctx.tick(
                message=f"I have set the colour randomly for the following lights: {humanize_list(light_changed)}"
            )
        else:
            await ctx.send("I could not find a light to change or it could not be reached.")

    @_colour.command(name="rgb")
    async def hue_colour_rgb(
        self,
        ctx: commands.Context,
        red: commands.Range[int, 0, 255],
        green: commands.Range[int, 0, 255],
        blue: commands.Range[int, 0, 255],
        *,
        light: discord.app_commands.Transform[Optional[Light], HueLightConverter] = None,
    ) -> None:
        """
        Sets the colour using RGB colour coordinates

        `red` must be a number the red value to set
        `green` must be a number the green value to set
        `blue` must be a number the blue value to set
        `name` the name of the light to adjust
        """
        if not await self.granted_access(ctx):
            return
        if not await self.check_bridges(ctx):
            return
        light_changed = []
        if light is None:
            primary = await self.config.user(ctx.author).primary_bridge()
            if primary and primary in self.bridges:
                all_lights = [light for light in self.bridges[primary].lights]
            else:
                all_lights = [light for b in self.bridges.values() for light in b.lights]
            for light in all_lights:
                resp = await light.edit_colour_rgb(red, green, blue)
                if resp.get("errors", []):
                    continue
                light_changed.append(light.name)
        else:
            resp = await light.edit_colour_rgb(red, green, blue)
            if not resp.get("errors", []):
                light_changed.append(light.name)
        if light_changed:
            await ctx.tick(
                message=f"I have set the colour to {(red, green, blue)!s} for the following lights: {humanize_list(light_changed)}"
            )
        else:
            await ctx.send("I could not find a light to change or it could not be reached.")

    @_colour.command(name="xy", aliases=["xyz"])
    async def hue_colour_xy(
        self,
        ctx: commands.Context,
        x: commands.Range[float, 0.0, 1.0],
        y: commands.Range[float, 0.0, 1.0],
        *,
        light: discord.app_commands.Transform[Optional[Light], HueLightConverter] = None,
    ) -> None:
        """
        Sets the colour using xyz colour values

        `x` must be a number the x value to set
        `y` must be a number the y value to set
        `name` the name of the light to adjust
        Note: The z value is determined from two other values
        """
        if not await self.granted_access(ctx):
            return
        if not await self.check_bridges(ctx):
            return
        light_changed = []
        if light is None:
            primary = await self.config.user(ctx.author).primary_bridge()
            if primary and primary in self.bridges:
                all_lights = [light for light in self.bridges[primary].lights]
            else:
                all_lights = [light for b in self.bridges.values() for light in b.lights]
            for light in all_lights:
                resp = await light.edit_xy(x, y)
                if resp.get("errors", []):
                    continue
                light_changed.append(light.name)
        else:
            resp = await light.edit_xy(x, y)
            if not resp.get("errors", []):
                light_changed.append(light.name)
        if light_changed:
            await ctx.tick(
                message=f"I have set the colour to {(x, y)!s} for the following lights: {humanize_list(light_changed)}"
            )
        else:
            await ctx.send("I could not find a light to change or it could not be reached.")

    @_colour.command(name="hex")
    async def hue_colour_hex(
        self,
        ctx: commands.Context,
        colour: discord.Colour,
        *,
        light: discord.app_commands.Transform[Optional[Light], HueLightConverter] = None,
    ) -> None:
        """
        Attempt to set the colour based on hex values
        Not 100% accurate

        `hex` the hex code colour to try to change to
        `name` the name of the light to adjust
        """
        if not await self.granted_access(ctx):
            return
        if not await self.check_bridges(ctx):
            return
        light_changed = []
        if light is None:
            primary = await self.config.user(ctx.author).primary_bridge()
            if primary and primary in self.bridges:
                all_lights = [light for light in self.bridges[primary].lights]
            else:
                all_lights = [light for b in self.bridges.values() for light in b.lights]
            for light in all_lights:
                resp = await light.edit_colour_rgb(colour.r, colour.g, colour.b)
                if resp.get("errors", []):
                    continue
                light_changed.append(light.name)
        else:
            resp = await light.edit_colour_rgb(colour.r, colour.g, colour.b)
            if not resp.get("errors", []):
                light_changed.append(light.name)
        if light_changed:
            msg = f"I have set the colour to {colour!s} for the following lights: {humanize_list(light_changed)}"
            if await ctx.embed_requested():
                await ctx.send(embed=discord.Embed(colour=colour, description=msg))
            else:
                await ctx.tick(message=msg)
        else:
            await ctx.send("I could not find a light to change or it could not be reached.")

    @_hue.command(name="switch")
    async def hue_switch(
        self,
        ctx: commands.Context,
        *,
        light: discord.app_commands.Transform[Optional[Light], HueLightConverter] = None,
    ) -> None:
        """
        Toggles lights on or off

        `name` the name of the light to adjust
        """
        if not await self.granted_access(ctx):
            return
        if not await self.check_bridges(ctx):
            return
        light_changed = []
        if light is None:
            primary = await self.config.user(ctx.author).primary_bridge()
            if primary and primary in self.bridges:
                all_lights = [light for light in self.bridges[primary].lights]
            else:
                all_lights = [light for b in self.bridges.values() for light in b.lights]
            for light in all_lights:
                resp = await light.switch()
                if resp.get("errors", []):
                    continue
                light_changed.append(light.name)
        else:
            resp = await light.switch()
            if not resp.get("errors", []):
                light_changed.append(light.name)
        if light_changed:
            await ctx.tick(
                message=f"I have switched on/off for the following lights: {humanize_list(light_changed)}"
            )
        else:
            await ctx.send("I could not find a light to change or it could not be reached.")

    @_hue.command(name="off")
    async def turn_off(
        self,
        ctx: commands.Context,
        *,
        light: discord.app_commands.Transform[Optional[Light], HueLightConverter] = None,
    ) -> None:
        """
        Turns off light

        `name` the name of the light to adjust
        """
        if not await self.granted_access(ctx):
            return
        if not await self.check_bridges(ctx):
            return
        light_changed = []
        if light is None:
            primary = await self.config.user(ctx.author).primary_bridge()
            if primary and primary in self.bridges:
                all_lights = [light for light in self.bridges[primary].lights]
            else:
                all_lights = [light for b in self.bridges.values() for light in b.lights]
            for light in all_lights:
                resp = await light.turn_off()
                if resp.get("errors", []):
                    continue
                light_changed.append(light.name)
        else:
            resp = await light.turn_off()
            if not resp.get("errors", []):
                light_changed.append(light.name)
        if light_changed:
            await ctx.tick(
                message=f"I have switched off for the following lights: {humanize_list(light_changed)}"
            )
        else:
            await ctx.send("I could not find a light to change or it could not be reached.")

    @_hue.command(name="on")
    async def turn_on(
        self,
        ctx: commands.Context,
        *,
        light: discord.app_commands.Transform[Optional[Light], HueLightConverter] = None,
    ) -> None:
        """
        Turns on Light

        `name` the name of the light to adjust
        """
        if not await self.granted_access(ctx):
            return
        if not await self.check_bridges(ctx):
            return
        light_changed = []
        if light is None:
            primary = await self.config.user(ctx.author).primary_bridge()
            if primary and primary in self.bridges:
                all_lights = [light for light in self.bridges[primary].lights]
            else:
                all_lights = [light for b in self.bridges.values() for light in b.lights]
            for light in all_lights:
                resp = await light.turn_on()
                if resp.get("errors", []):
                    continue
                light_changed.append(light.name)
        else:
            resp = await light.turn_on()
            if not resp.get("errors", []):
                light_changed.append(light.name)
        if light_changed:
            await ctx.tick(
                message=f"I have switched on for the following lights: {humanize_list(light_changed)}"
            )
        else:
            await ctx.send("I could not find a light to change or it could not be reached.")
