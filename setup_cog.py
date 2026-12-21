import logging

import discord
from discord import app_commands
from discord.ext import commands
from config import is_organiser, bot_is_in_guild, not_a_member_message  # noqa: F401 (re-exported for callers/tests)
from config import config_manager

log = logging.getLogger("kamla.setup")

# is_organiser / bot_is_in_guild / not_a_member_message live in config.py and are re-exported here so existing
# `setup_cog.is_organiser(...)` references keep working.
# The installation itself (checks, progress, Create Now) lives in installer.py. /st is one-time per server: on a
# genuinely fresh server it clears out whatever few leftover channels exist before building (installer.py /
# server_builder.wipe_pre_install_channels); once KAMLA has fully installed, /st refuses to run again — see
# check_compatibility's fully_installed check. It never touches an already-installed server's channels or roles.


async def authorize_installer_or_owner(interaction: discord.Interaction) -> str | None:
    """None when allowed; otherwise the message to show. Used by /repass: the person who installed KAMLA, OR
    the server owner (even if someone else installed it) — a bit wider than /st's installer-only authorize_installer."""
    if interaction.guild is None:
        return "This only works inside a server."
    import installer
    cfg = config_manager.get_cached(interaction.guild.id) or {}
    allowed = {installer.installer_of(interaction.guild, cfg), interaction.guild.owner_id}
    if interaction.user.id not in allowed:
        return "⛔ Only the person who installed KAMLA, or the server owner, can do this."
    return None


async def _assign_creator_role(guild: discord.Guild, user: discord.Member, role_name: str) -> None:
    """Give whoever ran /st the organiser role they chose (directly: there is no ASSIGN category any more)."""
    from config import get_kamla_role, assign_kamla_role
    role = get_kamla_role(guild, role_name.upper())
    if role is None:
        log.warning("Creator role %s was not found in guild %s.", role_name, guild.id)
        return
    if not await assign_kamla_role(user, role):
        log.warning("Could not give %s to the creator in guild %s (role hierarchy?).", role_name, guild.id)


FORMAT_CHOICES = [
    app_commands.Choice(name="AP (Asian Parliamentary)", value="ap"),
    app_commands.Choice(name="BP (British Parliamentary)", value="bp"),
]

ROLE_CHOICES = [
    app_commands.Choice(name="ORG",    value="ORG"),
    app_commands.Choice(name="CAP",    value="CAP"),
    app_commands.Choice(name="TABBY",  value="TABBY"),
    app_commands.Choice(name="EQUITY", value="EQUITY"),
]


def _repass_choices() -> list[app_commands.Choice[str]]:
    import role_passwords
    return [app_commands.Choice(name="ALL (regenerate every password)", value="ALL")] + [
        app_commands.Choice(name=name.title(), value=name) for name in role_passwords.PASSWORD_ROLE_NAMES
    ]


REPASS_CHOICES = _repass_choices()

STYLE_CHOICES = [
    app_commands.Choice(name="Role Password (Get Role + a password — the default)", value="password"),
    app_commands.Choice(name="Invite Links (one link per role, posted in server-status)", value="invite_links"),
    app_commands.Choice(name="Tabbycat Integration (role password + link your Tabbycat account)", value="tabbycat"),
]


class SetupCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="st", description="Set up the KAMLA tournament server (installer only, in server-status).")
    @app_commands.describe(
        format="Debate format",
        room="Number of debate rooms (1–1000)",
        tournamentname="Full name of the tournament",
        as_role="Your role in this tournament",
        style="How people get their tournament role — defaults to Role Password",
    )
    @app_commands.choices(format=FORMAT_CHOICES, as_role=ROLE_CHOICES, style=STYLE_CHOICES)
    @app_commands.rename(as_role="as")
    async def st(
        self,
        interaction: discord.Interaction,
        format: app_commands.Choice[str],
        room: app_commands.Range[int, 1, 1000],
        tournamentname: str,
        as_role: app_commands.Choice[str],
        style: app_commands.Choice[str] | None = None,
    ):
        """Works ONLY in 📊︱server-status and ONLY for the person who installed KAMLA."""
        import installer
        denied = await installer.authorize_installer(interaction)
        if denied:
            await interaction.response.send_message(denied, ephemeral=True)
            return
        if not bot_is_in_guild(interaction):
            await interaction.response.send_message(not_a_member_message(interaction), ephemeral=True,
                                                    suppress_embeds=True)      # contains a link: no preview
            return
        compat = installer.check_compatibility(interaction.guild)
        if not compat.ok:
            await interaction.response.send_message(embed=installer.compat_embed(compat, interaction.user), ephemeral=True)
            return
        await interaction.response.send_message("🚀 Starting the installation — follow it in this channel.", ephemeral=True)
        await installer.run_install(interaction.guild, interaction.channel, interaction.user, {
            "format": format.value, "rooms": room, "timezone": "+06:00",
            "tournament_name": tournamentname, "role_name": as_role.value,
            "management_style": (style.value if style else "password"),
        })

    @app_commands.command(name="repass", description="Regenerate a role's Get Role password (installer or server owner only).")
    @app_commands.describe(
        target="Which role's password to change, or ALL to regenerate every password",
        password="Custom password: letters and digits only, 6+ characters (omit for a random one)",
    )
    @app_commands.choices(target=REPASS_CHOICES)
    async def repass(
        self,
        interaction: discord.Interaction,
        target: app_commands.Choice[str],
        password: str | None = None,
    ):
        denied = await authorize_installer_or_owner(interaction)
        if denied:
            await interaction.response.send_message(denied, ephemeral=True)
            return
        import role_passwords
        if target.value == "ALL":
            if password:
                await interaction.response.send_message(
                    "❌ A custom password only applies to one specific role — pick a role, not **ALL**.",
                    ephemeral=True)
                return
            passwords = await role_passwords.regenerate_all(interaction.guild)
            lines = "\n".join(f"**{name}**: `{pw}`" for name, pw in passwords.items())
            await interaction.response.send_message(
                f"🔐 Every role password has been regenerated. Nobody's existing role changed — only the "
                f"password someone would now need to *newly* pick that role:\n{lines}",
                ephemeral=True,
            )
            return
        try:
            new_password = await role_passwords.set_password(interaction.guild, target.value, password)
        except ValueError as e:
            await interaction.response.send_message(f"❌ {e}", ephemeral=True)
            return
        await interaction.response.send_message(f"🔐 **{target.value}**'s password is now `{new_password}`.",
                                                 ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(SetupCog(bot))
