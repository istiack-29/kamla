"""tab_participant_cog.py — /t: everything a person does with Tabbycat from inside Discord once an organiser
has chosen the "Tabbycat integration" /st management style (see setup_cog.py). This is the participant- and
tab-director-facing counterpart to tabbycat_cog.py's /tab (which is admin-only: connect/disconnect/status).

  /whoami     Anyone, top-level (not under /t). Shows what they're currently linked as, if anything.
  /t relink   Anyone. The normal way to link happens inside Get Role itself (roles_cog.py's PasswordModal, when
              the server's style is "tabbycat") — role, password and Tabbycat key are all given together in one
              step. This is only the FALLBACK: fixing a mistyped key/passcode, or re-linking after a tournament
              moves someone to a different key, without having to go through Get Role again.

More actions (draw/motion for tab directors, availability, adjudicator allocation, ballot status, export — "all
of a tab director's work, from here") land here incrementally. Round-specific ballot/feedback buttons live in
their own channels (tab_panel_channels.py), posted once Tabbycat connects.

Credentials (url_key, passcode) are never reposted into a channel, logged, or shown to anyone but the member who
gave them — every reply here is ephemeral.
"""

import logging

import discord
from discord import app_commands
from discord.ext import commands

import nickname_cog
import tabbycat_links
from tabbycat_client import TabbycatError, TabbycatParticipantClient

log = logging.getLogger("kamla.tabparticipant")

ROLE_LABELS = {"speaker": "debater", "adjudicator": "adjudicator"}


class TabParticipantCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="whoami", description="Show what you're currently linked as on Tabbycat, if anything.")
    @app_commands.guild_only()
    async def whoami(self, interaction: discord.Interaction):
        link = await tabbycat_links.get_link(interaction.guild, interaction.user.id)
        if not link:
            await interaction.response.send_message(
                "You haven't linked a Tabbycat account yet — pick your role from Get Role to do that.",
                ephemeral=True)
            return
        role_label = ROLE_LABELS.get(link.get("kind"), link.get("kind"))
        team_bit = f" (team **{link['team_name']}**)" if link.get("team_name") else ""
        await interaction.response.send_message(
            f"You're linked as **{link.get('name', '?')}**{team_bit} — {role_label}.", ephemeral=True)

    @app_commands.command(name="t", description="Tabbycat tools — fix your account link, and (for tab directors) run the round.")
    @app_commands.describe(action="What to do", key="Your private URL key (from your Tabbycat private URL)",
                           passcode="Your passcode, only if your tournament uses one")
    @app_commands.choices(action=[app_commands.Choice(name="relink", value="relink")])
    @app_commands.guild_only()
    async def t(self, interaction: discord.Interaction, action: app_commands.Choice[str],
               key: str | None = None, passcode: str | None = None):
        await self._relink(interaction, key, passcode)

    async def _relink(self, interaction: discord.Interaction, key: str | None, passcode: str | None) -> None:
        if not key:
            await interaction.response.send_message(
                "❌ Give your private URL key: `/t action:relink key:<your key>` "
                "(and `passcode:` too, if your tournament uses one).", ephemeral=True)
            return
        guild = interaction.guild
        conn = await tabbycat_links.get_tab_connection(guild)
        if not conn:
            await interaction.response.send_message(
                "❌ This server isn't connected to Tabbycat yet — ask an organiser to run `/tab` first.",
                ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        client = TabbycatParticipantClient(conn["url"], conn["slug"], key.strip(), (passcode or "").strip())
        try:
            identity = await client.identify()
        except TabbycatError as exc:
            await interaction.followup.send(f"❌ Could not verify that key: {exc.message}", ephemeral=True)
            return
        except Exception as e:  # noqa: BLE001
            log.exception("Unexpected error relinking a Tabbycat account")
            await interaction.followup.send(f"❌ Could not verify that key ({type(e).__name__}).", ephemeral=True)
            return
        finally:
            await client.close()

        await tabbycat_links.set_link(guild, interaction.user.id, key.strip(), (passcode or "").strip(), identity)

        nick_note = ""
        if identity.kind == "speaker":
            base = f"{identity.team_emoji} {identity.name}".strip()
            member = guild.get_member(interaction.user.id)
            if member is not None:
                outcome = await nickname_cog.apply_tabbycat_name(member, base)
                if outcome in ("skipped", "failed"):
                    nick_note = "\n(Your nickname could not be updated automatically — an organiser may need to fix KAMLA's role position.)"

        role_label = ROLE_LABELS.get(identity.kind, identity.kind)
        team_bit = f" (team **{identity.team_name}**)" if identity.team_name else ""
        await interaction.followup.send(
            f"✅ Re-linked as **{identity.name}**{team_bit} — {role_label}.{nick_note}", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(TabParticipantCog(bot))
