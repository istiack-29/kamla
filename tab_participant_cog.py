"""tab_participant_cog.py — /t: everything a person does with Tabbycat from inside Discord once an organiser
has chosen the "Tabbycat integration" /st management style (see setup_cog.py). This is the participant- and
tab-director-facing counterpart to tabbycat_cog.py's /tab (which is admin-only: connect/disconnect/status).

  /t link      Anyone. Links the caller's own Discord account to their Tabbycat private URL key (+ passcode, if
               their tournament uses one). Tabbycat's own /me endpoint says who that is — a debater's nickname
               is then set to "{team emoji} {Tabbycat name}" (nickname_cog.apply_tabbycat_name), which the
               normal [D]/[J]/... tag system keeps in sync from then on.
  /t unlink    Anyone. Removes their saved link.
  /t whoami    Anyone. Shows what they're currently linked as, if anything.

More actions (checkin, draw/motion for tab directors, round status, ballot counts — "all of a tab director's
work, from here") land here incrementally; this file starts with the identity-linking foundation everything
else depends on. Round-specific ballot/feedback buttons live in their own channels, posted when a round's draw
is released — see tabbycat_cog.py's ballot-channel refresh loop once that part is built.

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
from ratelimit import describe

log = logging.getLogger("kamla.tabparticipant")

ACTION_CHOICES = [
    app_commands.Choice(name="link", value="link"),
    app_commands.Choice(name="unlink", value="unlink"),
    app_commands.Choice(name="whoami", value="whoami"),
]


class TabParticipantCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="t", description="Tabbycat: link your account, check in, submit, and (for tab directors) run the round.")
    @app_commands.describe(action="What to do", key="Your private URL key (from your Tabbycat private URL)",
                           passcode="Your passcode, only if your tournament uses one")
    @app_commands.choices(action=ACTION_CHOICES)
    @app_commands.guild_only()
    async def t(self, interaction: discord.Interaction, action: app_commands.Choice[str],
               key: str | None = None, passcode: str | None = None):
        handler = {"link": self._link, "unlink": self._unlink, "whoami": self._whoami}[action.value]
        await handler(interaction, key, passcode)

    async def _link(self, interaction: discord.Interaction, key: str | None, passcode: str | None) -> None:
        if not key:
            await interaction.response.send_message(
                "❌ Give your private URL key: `/t action:link key:<your key>` "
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
            log.exception("Unexpected error linking a Tabbycat account")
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

        role_label = {"speaker": "debater", "adjudicator": "adjudicator"}.get(identity.kind, identity.kind)
        team_bit = f" (team **{identity.team_name}**)" if identity.team_name else ""
        await interaction.followup.send(
            f"✅ Linked as **{identity.name}**{team_bit} — {role_label}.{nick_note}", ephemeral=True)

    async def _unlink(self, interaction: discord.Interaction, key: str | None, passcode: str | None) -> None:
        removed = await tabbycat_links.remove_link(interaction.guild, interaction.user.id)
        if removed:
            await interaction.response.send_message("✅ Your Tabbycat link has been removed.", ephemeral=True)
        else:
            await interaction.response.send_message("You don't have a Tabbycat link saved.", ephemeral=True)

    async def _whoami(self, interaction: discord.Interaction, key: str | None, passcode: str | None) -> None:
        link = await tabbycat_links.get_link(interaction.guild, interaction.user.id)
        if not link:
            await interaction.response.send_message(
                "You haven't linked a Tabbycat account yet — `/t action:link key:<your key>`.", ephemeral=True)
            return
        role_label = {"speaker": "debater", "adjudicator": "adjudicator"}.get(link.get("kind"), link.get("kind"))
        team_bit = f" (team **{link['team_name']}**)" if link.get("team_name") else ""
        await interaction.response.send_message(
            f"You're linked as **{link.get('name', '?')}**{team_bit} — {role_label}.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(TabParticipantCog(bot))
